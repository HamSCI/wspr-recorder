"""
ring_fs: period WAVs served straight out of the ring buffer.

The usual path copies each decode window out of the ring and writes it to
/dev/shm as a WAV, where it sits in tmpfs (page cache) until wsprd / jt9
have read it: on a 414 MB Pi Zero 2 W with 8 Kiwi channels that is up to
8 x 5.76 MB of float32 WAVs at every even minute, plus 14.4 MB per F5.

With ring_fs the recorder mounts a small FUSE file system and publishes
each window as a virtual WAV whose bytes are produced on demand from the
ring: the 46-byte header, then the samples, converted to float32 (or
normalised int16) one read at a time.  Nothing is materialised: the only
transient memory is the decoder's own read buffer.

The ring keeps a lease (``RingBuffer.lease``) on each published window.
If a decode runs so late that the ring is about to overwrite samples it
has not read, the ring copies just those samples aside first, so a slow
decode never sees overwritten audio.  Unlinking the file, or the
recorder's own cleanup, releases the lease.

Opt-in: ``WSPR_RING_FS=1`` (mount point ``WSPR_RING_FS_DIR``, default
``$RUNTIME_DIRECTORY/ringfs`` when the unit sets ``RuntimeDirectory=``, else
``<output_dir>/.ringfs``).  Needs libfuse3 and the ``mfusepy`` binding;
an unprivileged service then needs fusermount3 to work (setuid), which
``NoNewPrivileges=yes`` prevents.  Instead the unit can mount as root with
``ring_fs_mount`` and pass the /dev/fuse fd in (systemd's fd store); the
recorder serves it as "/dev/fd/N" and keeps its full sandbox.  When the mount cannot be made the
recorder logs why and keeps writing real WAVs.
"""

from __future__ import annotations

import errno
import logging
import os
import stat
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Dict, Optional

import numpy as np

from .ring_buffer import RingLease

logger = logging.getLogger(__name__)

FLOAT32_HEADER_BYTES = 46
INT16_HEADER_BYTES = 44


def float32_wav_header(sample_rate: int, n_samples: int) -> bytes:
    """The header WavWriter._write_float32_wav writes (IEEE float, cbSize 0)."""
    data_size = n_samples * 4
    return (b"RIFF" + struct.pack("<I", 38 + data_size) + b"WAVE"
            + b"fmt " + struct.pack("<IHHIIHHH", 18, 3, 1, sample_rate,
                                    sample_rate * 4, 4, 32, 0)
            + b"data" + struct.pack("<I", data_size))


def int16_wav_header(sample_rate: int, n_samples: int) -> bytes:
    """The header Python's ``wave`` module writes for mono PCM16."""
    data_size = n_samples * 2
    return (b"RIFF" + struct.pack("<I", 36 + data_size) + b"WAVE"
            + b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, sample_rate,
                                    sample_rate * 2, 2, 16)
            + b"data" + struct.pack("<I", data_size))


class RingWav:
    """One virtual WAV: a header plus a leased ring window.

    ``fmt`` is ``"float32"`` (samples divided by ``unit``: 32768 for an
    int16 ring, 1 for float32) or ``"int16"`` (samples times ``scale``,
    clipped, as WavWriter's peak-normalised int16 path does).
    """

    def __init__(self, lease: RingLease, sample_rate: int, fmt: str,
                 unit: float = 1.0, scale: float = 1.0):
        self.lease = lease
        self.fmt = fmt
        self.unit = unit
        self.scale = scale
        if fmt == "float32":
            self.header = float32_wav_header(sample_rate, lease.n)
            self.width = 4
        elif fmt == "int16":
            self.header = int16_wav_header(sample_rate, lease.n)
            self.width = 2
        else:
            raise ValueError(f"unknown WAV format {fmt!r}")
        self.size = len(self.header) + lease.n * self.width
        self.mtime = time.time()
        self.opens = 0

    def _samples_to_bytes(self, x: np.ndarray) -> bytes:
        if self.fmt == "float32":
            blk = x.astype("<f4")
            if self.unit != 1.0:
                blk /= np.float32(self.unit)
            return blk.tobytes()
        blk = x.astype(np.float32) * np.float32(self.scale)
        np.clip(blk, -32768.0, 32767.0, out=blk)
        return blk.astype("<i2").tobytes()

    def read(self, size: int, offset: int) -> bytes:
        if offset >= self.size or size <= 0:
            return b""
        end = min(self.size, offset + size)
        out = []
        hdr = len(self.header)
        if offset < hdr:
            out.append(self.header[offset:min(end, hdr)])
            offset = hdr
        if end > offset:
            d0, d1 = offset - hdr, end - hdr
            i0, i1 = d0 // self.width, -(-d1 // self.width)
            raw = self._samples_to_bytes(self.lease.read(i0, i1))
            skip = d0 - i0 * self.width
            out.append(raw[skip:skip + (d1 - d0)])
        return b"".join(out)


def _load_mfusepy():
    os.environ.setdefault("FUSE_LIBRARY_NAME", "fuse3")
    import mfusepy  # noqa: WPS433  (imported only when ring_fs is on)
    return mfusepy


def inherited_fuse_fd(name: str = "ringfs") -> Optional[int]:
    """The /dev/fuse fd systemd passed us (LISTEN_FDNAMES), already mounted
    by ring_fs_mount as root; None when there is none."""
    try:
        if int(os.environ.get("LISTEN_PID", "0")) != os.getpid():
            return None
        n = int(os.environ.get("LISTEN_FDS", "0"))
    except ValueError:
        return None
    names = os.environ.get("LISTEN_FDNAMES", "").split(":")
    for i in range(n):
        if i < len(names) and names[i] == name:
            fd = 3 + i
            os.set_inheritable(fd, False)       # never into wsprd/jt9
            return fd
    return None


class RingFS:
    """A flat, read-only FUSE directory of RingWav files.

    Runs libfuse's loop single-threaded in a daemon thread of the recorder,
    so reads come straight from the recorder's own ring buffers.
    """

    def __init__(self, mountpoint: Path, fuse_fd: Optional[int] = None):
        self.mountpoint = Path(mountpoint)
        # Set: serve this already-mounted /dev/fuse fd (ring_fs_mount made the
        # mount as root) instead of mounting through setuid fusermount3.
        self.fuse_fd = fuse_fd
        self._ready = threading.Event()
        self._files: Dict[str, RingWav] = {}
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._error: Optional[BaseException] = None
        self.stats = {"published": 0, "released": 0, "spilled_samples": 0,
                      "bytes_read": 0}

    # -- publishing (recorder side) ------------------------------------------

    def publish(self, name: str, wav: RingWav) -> Path:
        with self._lock:
            old = self._files.pop(name, None)
            self._files[name] = wav
            self.stats["published"] += 1
        if old is not None:
            self._retire(old)
        return self.mountpoint / name

    def remove(self, name: str) -> None:
        with self._lock:
            wav = self._files.pop(name, None)
        if wav is not None:
            self._retire(wav)

    def owns(self, path: Path) -> bool:
        return Path(path).parent == self.mountpoint

    def _retire(self, wav: RingWav) -> None:
        spilled = wav.lease.spilled
        if spilled:
            self.stats["spilled_samples"] += spilled
            logger.info("ring_fs: a decode outlived the ring: %d samples were "
                        "copied aside before being overwritten", spilled)
        wav.lease.release()
        self.stats["released"] += 1

    def to_dict(self) -> dict:
        with self._lock:
            live = len(self._files)
        return {"mountpoint": str(self.mountpoint), "live_files": live,
                "mounted": self.mounted, **self.stats}

    # -- mount ----------------------------------------------------------------

    @property
    def mounted(self) -> bool:
        return os.path.ismount(self.mountpoint)

    def start(self, timeout: float = 20.0) -> bool:
        """Mount and serve.  Must be called from the main thread: libfuse
        installs SIGINT/SIGTERM/SIGHUP handlers when it starts, and this
        puts Python's back afterwards.  Returns False (logged) on failure."""
        import signal as _signal
        try:
            mfusepy = _load_mfusepy()
        except Exception as e:                                # noqa: BLE001
            logger.warning("ring_fs: cannot load mfusepy/libfuse3 (%s); "
                           "writing real WAVs", e)
            return False
        if self.fuse_fd is None:
            self._unmount_stale()
            self.mountpoint.mkdir(parents=True, exist_ok=True)
        saved = {s: _signal.getsignal(s)
                 for s in (_signal.SIGINT, _signal.SIGTERM, _signal.SIGHUP)}
        ops = _make_operations(mfusepy, self)

        target = (f"/dev/fd/{self.fuse_fd}" if self.fuse_fd is not None
                  else str(self.mountpoint))

        def run():
            try:
                # direct_io: every read reaches us, so nothing is kept in
                # the page cache (that would be the copy we set out to
                # avoid).  Zero timeouts: names are reused across cycles,
                # and a cached size from a previous file would be wrong.
                mfusepy.FUSE(ops, target, foreground=True,
                             nothreads=True, ro=True, default_permissions=True,
                             direct_io=True, entry_timeout=0, attr_timeout=0,
                             negative_timeout=0,
                             fsname="wspr-ringfs", subtype="wspr-ringfs")
            except BaseException as e:                        # noqa: BLE001
                self._error = e
                logger.warning("ring_fs: FUSE loop ended: %s", e)

        self._thread = threading.Thread(target=run, name="ring-fs", daemon=True)
        self._thread.start()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self._is_up():
            if not self._thread.is_alive():
                break
            time.sleep(0.05)
        for s, h in saved.items():
            if h is not None:
                try:
                    _signal.signal(s, h)
                except (ValueError, OSError):
                    pass
        if not self._is_up():
            # A slow mount may still come up after we give up: take it down
            # and end the FUSE thread, or it would outlive this RingFS with
            # nobody to stop it (B3-dev review, 2026-12-24).
            self._abandon()
            logger.warning("ring_fs: mount at %s failed (%s); writing real WAVs",
                           self.mountpoint, self._error or "timed out")
            return False
        logger.info("ring_fs: serving period WAVs from the ring at %s",
                    self.mountpoint)
        return True

    def _is_up(self) -> bool:
        # With an inherited fd the mount exists before we serve it: up means
        # libfuse has answered the kernel's INIT.
        return self._ready.is_set() if self.fuse_fd is not None else self.mounted

    def _fusermount_unmount(self) -> None:
        """Lazy unmount of a mount we made ourselves (no-fd mode).  A station
        with only libfuse3 has no fusermount3; that is not an error here."""
        try:
            subprocess.run(["fusermount3", "-u", "-z", str(self.mountpoint)],
                           capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as e:
            logger.warning("ring_fs: could not unmount %s: %s", self.mountpoint, e)

    def _abandon(self) -> None:
        """Unmount (lazily) whatever the FUSE thread mounted and wait for it."""
        if self.fuse_fd is not None:
            # Not ours to unmount (no privilege); the unit's ExecStopPost does.
            # The loop never got INIT, so nothing will open a file here.
            return
        self._fusermount_unmount()
        if self._thread is not None:
            self._thread.join(timeout=10)

    def stop(self) -> None:
        if self.mounted and self.fuse_fd is None:
            self._fusermount_unmount()
        with self._lock:
            files, self._files = list(self._files.values()), {}
        for wav in files:
            self._retire(wav)

    def _unmount_stale(self) -> None:
        """A recorder killed without unmounting leaves a dead mount
        ("Transport endpoint is not connected"); clear it."""
        try:
            os.stat(self.mountpoint)
            stale = False
        except OSError as e:
            stale = e.errno == errno.ENOTCONN
        if stale or self.mounted:
            self._fusermount_unmount()


def _make_operations(mfusepy, fs: RingFS):
    FuseOSError = mfusepy.FuseOSError
    uid, gid = os.getuid(), os.getgid()
    start_time = time.time()

    class Ops(mfusepy.Operations):
        use_ns = False

        def init(self, path):
            fs._ready.set()             # the kernel's INIT is answered

        def _get(self, path: str) -> RingWav:
            with fs._lock:
                wav = fs._files.get(path.lstrip("/"))
            if wav is None:
                raise FuseOSError(errno.ENOENT)
            return wav

        def getattr(self, path, fh=None):
            if path == "/":
                return {"st_mode": stat.S_IFDIR | 0o755, "st_nlink": 2,
                        "st_uid": uid, "st_gid": gid, "st_size": 0,
                        "st_mtime": start_time, "st_ctime": start_time,
                        "st_atime": start_time}
            wav = self._get(path)
            return {"st_mode": stat.S_IFREG | 0o444, "st_nlink": 1,
                    "st_uid": uid, "st_gid": gid, "st_size": wav.size,
                    "st_mtime": wav.mtime, "st_ctime": wav.mtime,
                    "st_atime": wav.mtime}

        def readdir(self, path, fh):
            with fs._lock:
                names = list(fs._files)
            return [".", ".."] + names

        def open(self, path, flags):
            if flags & (os.O_WRONLY | os.O_RDWR):
                raise FuseOSError(errno.EROFS)
            self._get(path).opens += 1
            return 0

        def read(self, path, size, offset, fh):
            wav = self._get(path)
            try:
                data = wav.read(size, offset)
            except ValueError:                 # lease released mid-read
                raise FuseOSError(errno.EIO)
            fs.stats["bytes_read"] += len(data)
            return data

        def statfs(self, path):
            return {"f_bsize": 4096, "f_frsize": 4096, "f_blocks": 0,
                    "f_bfree": 0, "f_bavail": 0, "f_files": len(fs._files),
                    "f_ffree": 0, "f_namemax": 255}

    return Ops()
