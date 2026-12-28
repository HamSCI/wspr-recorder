"""ring_fs without a mount: ring leases, copy-aside on overwrite, and the
virtual WAV's bytes against the real files WavWriter writes."""
import os
import wave
from pathlib import Path

import numpy as np
import pytest

from wspr_recorder.ring_buffer import RingBuffer
from wspr_recorder.ring_fs import RingFS, RingWav
from wspr_recorder.wav_writer import WavWriter

SR = 12000


def _fill(ring, x, step=240):
    for i in range(0, len(x), step):
        ring.write_samples(x[i:i + step])


def _writer():
    ww = WavWriter.__new__(WavWriter)
    ww.sample_rate = SR
    return ww


def _virtual_bytes(wav, chunk):
    out, off = [], 0
    while off < wav.size:
        b = wav.read(chunk, off)
        out.append(b)
        off += len(b)
    return b"".join(out)


@pytest.fixture
def pcm():
    rng = np.random.default_rng(7)
    return (rng.standard_normal(120 * SR) * 4000).astype(np.int16)


def test_lease_reads_window_in_place(pcm):
    ring = RingBuffer(180, SR, dtype=np.int16)
    _fill(ring, pcm)
    lease = ring.lease(0, len(pcm))
    assert lease is not None and lease.spill is None
    assert np.array_equal(lease.read(0, len(pcm)), pcm)
    assert np.array_equal(lease.read(1000, 1240), pcm[1000:1240])
    assert ring.to_dict()["leases"] == 1
    lease.release()
    assert ring.to_dict()["leases"] == 0


def test_overwrite_copies_held_samples_aside(pcm):
    ring = RingBuffer(180, SR, dtype=np.int16)       # 3 min ring
    _fill(ring, pcm)
    lease = ring.lease(0, len(pcm))
    # 90 s more: the oldest 30 s of the window get overwritten.
    _fill(ring, np.zeros(90 * SR, np.int16))
    assert lease.spilled == 30 * SR
    assert np.array_equal(lease.read(0, len(pcm)), pcm)
    # Past the whole window: all of it now comes from the copy.
    _fill(ring, np.zeros(180 * SR, np.int16))
    assert lease.spilled == len(pcm)
    assert np.array_equal(lease.read(0, len(pcm)), pcm)


def test_clear_copies_every_held_window(pcm):
    ring = RingBuffer(180, SR, dtype=np.int16)
    _fill(ring, pcm)
    lease = ring.lease(SR, 60 * SR)
    ring.clear()
    _fill(ring, np.ones(10 * SR, np.int16))
    assert np.array_equal(lease.read(0, 60 * SR), pcm[SR:61 * SR])


def test_lease_refuses_what_is_not_resident(pcm):
    ring = RingBuffer(120, SR, dtype=np.int16)
    _fill(ring, pcm[:60 * SR])
    assert ring.lease(0, 120 * SR) is None              # not written yet
    _fill(ring, pcm)                                    # 180 s into a 2 min ring
    assert ring.lease(0, 60 * SR) is None               # evicted
    # Within one second of the old end: refused (ingest may be mid-write).
    oldest = ring.absolute_sample_count - 120 * SR
    assert ring.lease(oldest + 10, SR) is None
    assert ring.lease(oldest + 2 * SR, SR) is not None


def test_margin_applies_at_the_first_wrap(pcm):
    """Half a second before the ring first wraps, the next unlocked write
    may already overwrite offset 0, so a lease there is refused."""
    ring = RingBuffer(120, SR, dtype=np.int16)
    _fill(ring, pcm[:120 * SR - SR // 2])
    assert ring.lease(0, 10 * SR) is None
    assert ring.lease(2 * SR, 10 * SR) is not None


def test_released_lease_raises(pcm):
    ring = RingBuffer(180, SR, dtype=np.int16)
    _fill(ring, pcm)
    lease = ring.lease(0, SR)
    lease.release()
    with pytest.raises(ValueError):
        lease.read(0, 10)


@pytest.mark.parametrize("chunk", [4096, 131072, 7, 46])
def test_float32_virtual_wav_matches_real_file(tmp_path, pcm, chunk):
    ring = RingBuffer(180, SR, dtype=np.int16)
    _fill(ring, pcm)
    real = tmp_path / "a.wav"
    _writer()._write_float32_wav(real, pcm, unit=32768.0)
    wav = RingWav(ring.lease(0, len(pcm)), SR, "float32", unit=32768.0)
    assert wav.size == real.stat().st_size
    assert _virtual_bytes(wav, chunk) == real.read_bytes()


def test_float32_ring_virtual_wav_matches_real_file(tmp_path):
    x = (np.random.default_rng(3).standard_normal(120 * SR) * 0.01).astype(np.float32)
    ring = RingBuffer(180, SR, dtype=np.float32)
    _fill(ring, x)
    real = tmp_path / "f.wav"
    _writer()._write_float32_wav(real, x)
    wav = RingWav(ring.lease(0, len(x)), SR, "float32", unit=1.0)
    assert _virtual_bytes(wav, 65536) == real.read_bytes()


def test_int16_virtual_wav_matches_wave_module(tmp_path, pcm):
    ring = RingBuffer(180, SR, dtype=np.int16)
    _fill(ring, pcm)
    peak = max(float(pcm.max()), -float(pcm.min())) / 32768.0
    scale = 32767.0 / peak
    s16 = np.clip(pcm.astype(np.float32) * np.float32(scale / 32768.0),
                  -32768, 32767).astype(np.int16)
    real = tmp_path / "i.wav"
    with wave.open(str(real), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(s16.tobytes())
    wav = RingWav(ring.lease(0, len(pcm)), SR, "int16", scale=scale / 32768.0)
    assert _virtual_bytes(wav, 10000) == real.read_bytes()


def test_random_offsets(tmp_path, pcm):
    ring = RingBuffer(180, SR, dtype=np.int16)
    _fill(ring, pcm)
    real = tmp_path / "r.wav"
    _writer()._write_float32_wav(real, pcm, unit=32768.0)
    data = real.read_bytes()
    wav = RingWav(ring.lease(0, len(pcm)), SR, "float32", unit=32768.0)
    rng = np.random.default_rng(11)
    for _ in range(200):
        off = int(rng.integers(0, len(data) + 10))
        size = int(rng.integers(0, 70000))
        assert wav.read(size, off) == data[off:off + size]


def test_ringfs_publish_and_remove_release_the_lease(pcm, tmp_path):
    ring = RingBuffer(180, SR, dtype=np.int16)
    _fill(ring, pcm)
    fs = RingFS(tmp_path / "mnt")                     # never mounted
    lease = ring.lease(0, len(pcm))
    p = fs.publish("20260101T000000Z_x.wav", RingWav(lease, SR, "float32", 32768.0))
    assert fs.owns(p)
    assert ring.to_dict()["leases"] == 1
    fs.remove("20260101T000000Z_x.wav")
    assert ring.to_dict()["leases"] == 0 and lease.released


def test_deferred_period_is_leased_when_it_completes(monkeypatch):
    """With ring_fs serving, a period is leased as it completes, so a decode
    that waits for its host-wide slot longer than the ring holds still reads
    the right audio (the ring copies aside what it overwrites)."""
    from wspr_recorder import band_recorder as br
    from wspr_recorder.decode_mode import DecodeMode
    from tests.test_band_recorder_ring import FakeSync, feed_minutes
    monkeypatch.setattr(br, "RING_FS_REQUESTED", True)
    monkeypatch.setattr(br, "RING_FS_LEASE_EARLY", True)
    results = []
    rate = 1200
    rec = br.BandRecorder(
        ssrc=1, frequency_hz=14095600, band_name="20", sample_rate=rate,
        decode_modes=[DecodeMode.W2], on_period_complete=results.append,
        sync_strategy=FakeSync(sample_rate=rate))
    feed_minutes(rec, 2, rate, value=0.25)
    req = [r for r in results if DecodeMode.W2 in r.modes][0]
    assert req.samples is None and req.lease is not None
    assert req.lease.n == req.ring_samples
    expected = req.lease.read(0, req.lease.n).copy()
    # The decode is late: the ring (12 min here) wraps over the whole window.
    feed_minutes(rec, 13, rate, value=-0.5, first_rtp=0,
                 total_delivered_start=2 * 60 * rate)
    assert req.lease.spilled == req.lease.n
    np.testing.assert_array_equal(req.lease.read(0, req.lease.n), expected)
    for r in results:
        if r.lease is not None:
            r.lease.release()


def test_without_ring_fs_serving_nothing_is_leased_early(monkeypatch):
    from wspr_recorder import band_recorder as br
    from wspr_recorder.decode_mode import DecodeMode
    from tests.test_band_recorder_ring import FakeSync, feed_minutes
    monkeypatch.setattr(br, "RING_FS_REQUESTED", True)
    monkeypatch.setattr(br, "RING_FS_LEASE_EARLY", False)
    results = []
    rec = br.BandRecorder(
        ssrc=1, frequency_hz=14095600, band_name="20", sample_rate=1200,
        decode_modes=[DecodeMode.W2], on_period_complete=results.append,
        sync_strategy=FakeSync(sample_rate=1200))
    feed_minutes(rec, 2, 1200)
    assert results and all(r.lease is None for r in results)


def test_a_mount_that_times_out_leaves_no_thread(tmp_path, monkeypatch):
    """B3-dev review: a mount slower than start()'s wait must not leave the
    FUSE thread (and a late mount) behind with nobody to stop it."""
    import time
    import types
    from wspr_recorder import ring_fs as rf
    fake = types.SimpleNamespace(Operations=object, FuseOSError=OSError,
                                 FUSE=lambda *a, **k: time.sleep(0.5))
    monkeypatch.setattr(rf, "_load_mfusepy", lambda: fake)
    fs = RingFS(tmp_path / "mnt")
    assert fs.start(timeout=0.1) is False
    assert not fs._thread.is_alive()


def test_inherited_fuse_fd_reads_systemd_fd_names(monkeypatch):
    from wspr_recorder.ring_fs import inherited_fuse_fd
    r, w = os.pipe()                     # a free fd stands in for /dev/fuse
    try:
        names = ["other"] * (r - 3) + ["ringfs"]
        monkeypatch.setenv("LISTEN_PID", str(os.getpid()))
        monkeypatch.setenv("LISTEN_FDS", str(len(names)))
        monkeypatch.setenv("LISTEN_FDNAMES", ":".join(names))
        os.set_inheritable(r, True)
        assert inherited_fuse_fd() == r
        assert not os.get_inheritable(r)
        monkeypatch.setenv("LISTEN_PID", str(os.getpid() + 1))   # not for us
        assert inherited_fuse_fd() is None
        monkeypatch.setenv("LISTEN_PID", str(os.getpid()))
        monkeypatch.setenv("LISTEN_FDNAMES", ":".join(["other"] * len(names)))
        assert inherited_fuse_fd() is None
    finally:
        os.close(r)
        os.close(w)


@pytest.mark.parametrize("answers_init", [True, False])
def test_inherited_fd_is_up_only_once_init_is_answered(tmp_path, monkeypatch,
                                                      answers_init):
    """With an fd from the unit the mount already exists, so start() waits for
    libfuse to answer INIT, serves "/dev/fd/N", and never tries to unmount."""
    import time
    import types
    from wspr_recorder import ring_fs as rf
    seen = {}

    def fake_fuse(ops, target, **kw):
        seen["target"] = target
        if answers_init:
            ops.init("/")
        time.sleep(0.3)

    fake = types.SimpleNamespace(Operations=object, FuseOSError=OSError,
                                 FUSE=fake_fuse)
    monkeypatch.setattr(rf, "_load_mfusepy", lambda: fake)
    monkeypatch.setattr(rf.subprocess, "run",
                        lambda *a, **k: pytest.fail("must not run fusermount3"))
    fs = RingFS(tmp_path / "mnt", fuse_fd=7)
    assert fs.start(timeout=0.2) is answers_init
    assert seen["target"] == "/dev/fd/7"
    assert not (tmp_path / "mnt").exists()     # the unit made the mount, not us
    fs.stop()


def test_without_fusermount3_the_no_fd_mode_fails_cleanly(tmp_path, monkeypatch):
    """A library-only station (libfuse3, no fuse3 package) has no fusermount3:
    mounting without the unit's fd fails, and nothing raises on the way out."""
    import types
    from wspr_recorder import ring_fs as rf

    def no_fusermount(*a, **k):
        raise FileNotFoundError("fusermount3")

    def fuse_that_cannot_mount(*a, **k):
        raise RuntimeError("fuse: failed to exec fusermount3")

    fake = types.SimpleNamespace(Operations=object, FuseOSError=OSError,
                                 FUSE=fuse_that_cannot_mount)
    monkeypatch.setattr(rf, "_load_mfusepy", lambda: fake)
    monkeypatch.setattr(rf.subprocess, "run", no_fusermount)
    monkeypatch.setattr(RingFS, "mounted", property(lambda self: True))
    fs = RingFS(tmp_path / "mnt")
    fs._fusermount_unmount()             # the helper swallows the missing binary
    fs.stop()                            # and so does stop(), mounted or not
