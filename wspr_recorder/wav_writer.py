"""
WAV Writer for wspr-recorder.

Writes WAV files in JT format with JSON sidecar for gap metadata.
"""

import json
import logging
import struct
import wave
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Optional

import numpy as np

from .band_recorder import GapEvent, DecodeRequest
from .config import freq_to_band_name

logger = logging.getLogger(__name__)


def _in_carrier_scratch(path: Path) -> bool:
    """True for anything inside a carrier-archive scratch dir
    (``<band>/.phase2/carrier.d/...``, carrier_archive.py)."""
    return "carrier.d" in path.parts[:-1] or path.name == "carrier.d"


def source_slug(rx_source: str) -> str:
    """Filesystem-safe path segment derived from a SourceConfig.key.

    Used to isolate WAV output and wsprd ``.phase2`` working dirs per
    source, so two radiods serving the same band don't clobber each
    other's files / hashtables (multi-RX888 plan, phase 3c).

    Strips the well-known type prefix (``radiod:``, ``kiwisdr:``,
    ``usb:``) for readability and replaces any non-portable character
    with ``-``.  An empty / falsy input returns the empty string —
    callers treat that as "legacy single-source layout, no source
    level in the path".

    Examples:
      ``radiod:bee1-status.local``      → ``bee1-status.local``
      ``kiwisdr:192.168.1.20:8073``     → ``192.168.1.20-8073``
      ``usb:0bda:2832:abc123``          → ``0bda-2832-abc123``
    """
    import re as _re
    if not rx_source:
        return ""
    s = rx_source
    for prefix in ("radiod:", "kiwisdr:", "usb:"):
        if s.startswith(prefix):
            s = s[len(prefix):]
            break
    # Keep alphanumeric, dot, hyphen, underscore.  Everything else
    # (colons in IP:port, slashes, whitespace) collapses to a hyphen
    # so the result is safe on every supported filesystem.
    return _re.sub(r"[^A-Za-z0-9._-]", "-", s)


def _safe_sorted_by_mtime(paths) -> List[Path]:
    """Sort ``paths`` by mtime ascending, tolerating concurrent unlinks.

    The naive ``sorted(paths, key=lambda p: p.stat().st_mtime)`` invokes
    ``stat()`` lazily during the sort.  A concurrent thread (cleanup
    loop, another make_room_for_file) can unlink an entry between the
    iterable yielding it and the key function consuming it; ``stat()``
    then raises FileNotFoundError that surfaces *out of* ``sorted()``
    with the dead path as the exception filename.

    On the wspr-recorder hot path that exception used to surface from
    write_period's catch-all as "Failed to write period WAV file:
    [Errno 2] No such file or directory: <some old wav>" — once per
    cycle, ~11×/day — even though the write itself never actually ran.
    See Task #31 for the diagnostic trail.

    Solution: snapshot ``(path, mtime)`` up front, skipping entries
    whose lstat fails.  The returned list contains only paths that
    existed at snapshot time; callers that later try to unlink a
    snapshotted path must still handle FileNotFoundError defensively
    (their try/except already does).
    """
    snapshot: List[tuple[Path, float]] = []
    for p in paths:
        try:
            snapshot.append((p, p.lstat().st_mtime))
        except FileNotFoundError:
            # Raced with concurrent unlink — entry is already gone,
            # nothing to sort.
            continue
    snapshot.sort(key=lambda t: t[1])
    return [p for p, _ in snapshot]


# Import timing service (optional - may not be available)
try:
    from .timing_service import TimingService, TimingMetadata
    TIMING_AVAILABLE = True
except ImportError:
    TIMING_AVAILABLE = False
    TimingService = None
    TimingMetadata = None


@dataclass
class WavMetadata:
    """Metadata for a WAV file (written to JSON sidecar)."""
    filename: str
    frequency_hz: int
    band_name: str
    sample_rate: int
    samples: int
    sample_format: str  # "int16" or "float32"
    start_rtp_timestamp: Optional[int]
    wallclock_start: str
    wallclock_end: str
    gaps: List[dict]
    total_gaps_filled: int
    completeness_pct: float
    
    # Timing metadata (optional, added when timing service available)
    timing: Optional[dict] = None
    
    def to_dict(self) -> dict:
        result = asdict(self)
        # Remove None timing if not set
        if result.get('timing') is None:
            del result['timing']
        return result


def generate_wav_filename(frequency_hz: int, timestamp: datetime) -> str:
    """
    Generate WAV filename in ISO 8601 format.
    
    Format: YYYYMMDDTHHMMSSz_freq_usb.wav
    Example: 20251210T025000Z_18104600_usb.wav
    
    Args:
        frequency_hz: Frequency in Hz
        timestamp: UTC timestamp for the recording start
        
    Returns:
        Filename string (without path)
    """
    # Format: YYYYMMDDTHHMMSSz_freq_usb.wav
    # Round seconds to 00 for minute boundary
    time_str = timestamp.strftime("%Y%m%dT%H%M00Z")
    
    return f"{time_str}_{frequency_hz}_usb.wav"


def generate_period_wav_filename(
    frequency_hz: int, timestamp: datetime, period_seconds: int
) -> str:
    """
    Generate WAV filename with period suffix.

    Format: YYYYMMDDTHHMMSSz_freq_usb_Ps.wav
    Example: 20260408T023000Z_14095600_usb_120.wav
    """
    time_str = timestamp.strftime("%Y%m%dT%H%M00Z")
    return f"{time_str}_{frequency_hz}_usb_{period_seconds}.wav"


def samples_to_int16(samples: np.ndarray) -> np.ndarray:
    """
    Convert float32 samples to int16.
    
    Args:
        samples: Float32 samples (assumed to be in range -1.0 to 1.0)
        
    Returns:
        Int16 samples
    """
    # Clip to valid range
    clipped = np.clip(samples, -1.0, 1.0)
    
    # Scale to int16 range
    scaled = clipped * 32767.0
    
    return scaled.astype(np.int16)


class WavWriter:
    """
    Writes WAV files with JT-format naming and JSON sidecar.
    
    Features:
    - Atomic writes (write to .tmp, rename on completion)
    - JSON sidecar with gap metadata and timing information
    - Support for int16 and float32 formats
    - Automatic directory creation
    - Integration with TimingService for precise timing metadata
    """
    
    def __init__(
        self,
        output_dir: Path,
        sample_rate: int = 12000,
        sample_format: str = "int16",
        timing_service: Optional['TimingService'] = None,
        float_capable: Optional[Callable[[], bool]] = None,
        host_clock_only: Optional[Callable[[str], bool]] = None,
    ):
        """
        Initialize WAV writer.
        
        Args:
            output_dir: Base output directory
            sample_rate: Sample rate in Hz
            sample_format: "int16" or "float32"
            timing_service: Optional TimingService for timing metadata
            float_capable: Asked before each period WAV: can the decoders
                read IEEE-float?  When it says no, a "float32" writer
                writes int16 instead (stock WSJT-X wsprd/jt9 read float
                WAVs as garbage and report nothing).  None = trust config.
            host_clock_only: Asked per period with the slot's rx_source:
                is that source timed by this host's clock (a KiwiSDR)?
                Its sidecar then never claims radiod's hf-timestd
                authority.  Decided by the caller from the source's kind,
                never from the key text.  None = no such sources.
        """
        self.output_dir = Path(output_dir)
        self.sample_rate = sample_rate
        self.sample_format = sample_format
        self.timing_service = timing_service
        self.float_capable = float_capable
        self.host_clock_only = host_clock_only
        self._float_refused = False
        # ring_fs.RingFS when period WAVs are served from the ring (set by
        # the recorder once the mount is up); None writes real files.
        self.ring_fs = None
        
        # Ensure output directory exists
        self.output_dir.mkdir(parents=True, exist_ok=True)
    
    def get_band_dir(self, frequency_hz: int, rx_source: str = "") -> Path:
        """Get output directory for a band, optionally namespaced per
        source.

        With multiple sources tuned to the same band, both would write
        identical filenames (timestamp + freq + period) into the same
        band_dir and stomp on each other's WAVs and ``.phase2``
        hashtables.  When ``rx_source`` is supplied, the path becomes
        ``output_dir/<source-slug>/<band>/`` so each source has its
        own ``.phase2`` namespace alongside its own WAVs.

        Empty ``rx_source`` keeps the legacy ``output_dir/<band>/``
        layout — used by tests that don't care about source isolation
        and by the wsprdaemon-client compat shim.
        """
        band_name = freq_to_band_name(frequency_hz)
        slug = source_slug(rx_source)
        if slug:
            band_dir = self.output_dir / slug / band_name
        else:
            band_dir = self.output_dir / band_name
        band_dir.mkdir(parents=True, exist_ok=True)
        return band_dir
    
    def write_minute(
        self,
        frequency_hz: int,
        samples: np.ndarray,
        gaps: List[GapEvent],
        start_time: datetime,
        max_files_per_band: int = 35,
        rtp_timestamp_start: Optional[int] = None,
        rtp_timestamp_end: Optional[int] = None,
    ) -> Optional[Path]:
        """
        Write a minute of samples to WAV file.
        
        Args:
            frequency_hz: Frequency in Hz
            samples: Float32 samples
            gaps: List of gap events
            start_time: UTC start time
            max_files_per_band: Max files to keep per band directory (default: 35)
            rtp_timestamp_start: RTP timestamp at start of recording
            rtp_timestamp_end: RTP timestamp at end of recording
            
        Returns:
            Path to written WAV file, or None on error
        """
        try:
            # Ensure we don't exceed max files (delete oldest if needed)
            self.make_room_for_file(frequency_hz, max_files_per_band)
            
            band_dir = self.get_band_dir(frequency_hz)
            band_name = freq_to_band_name(frequency_hz)
            
            # Generate filename
            filename = generate_wav_filename(frequency_hz, start_time)
            wav_path = band_dir / filename
            tmp_path = band_dir / f".{filename}.tmp"
            json_path = band_dir / f"{filename[:-4]}.json"  # Replace .wav with .json
            
            # Samples arrive as float32 from BandRecorder.
            # Write directly as float32 (default) or convert to int16 if configured.
            if self.sample_format == "int16":
                output_samples = samples_to_int16(samples)
                sample_width = 2
            else:
                output_samples = samples
                sample_width = 4
            
            # Write WAV file atomically
            self._write_wav(tmp_path, output_samples, sample_width)
            
            # Rename to final path
            tmp_path.rename(wav_path)
            
            # Calculate metadata
            total_gaps_filled = sum(g.duration_samples for g in gaps)
            actual_samples = len(samples) - total_gaps_filled
            completeness_pct = (actual_samples / len(samples)) * 100.0 if len(samples) > 0 else 0.0
            
            # Calculate end time (start + 60 seconds)
            from datetime import timedelta
            end_time = start_time + timedelta(seconds=60)
            
            # Get timing metadata if timing service available
            timing_dict: Optional[dict] = None
            if self.timing_service:
                try:
                    timing_metadata = self.timing_service.get_timing_metadata(
                        wallclock_start=start_time,
                        wallclock_end=end_time,
                        rtp_timestamp_start=rtp_timestamp_start,
                        rtp_timestamp_end=rtp_timestamp_end,
                        sample_rate=self.sample_rate,
                    )
                    timing_dict = timing_metadata.to_dict()
                except Exception as e:
                    logger.warning(f"Failed to get timing metadata: {e}")
            
            metadata = WavMetadata(
                filename=filename,
                frequency_hz=frequency_hz,
                band_name=band_name,
                sample_rate=self.sample_rate,
                samples=len(samples),
                sample_format=self.sample_format,
                start_rtp_timestamp=rtp_timestamp_start,
                wallclock_start=start_time.isoformat(),
                wallclock_end=end_time.isoformat(),
                gaps=[
                    {
                        "position": g.position_samples,
                        "duration": g.duration_samples,
                        "rtp_seq_before": g.rtp_sequence_before,
                        "rtp_seq_after": g.rtp_sequence_after,
                        "timestamp": g.timestamp_utc,
                    }
                    for g in gaps
                ],
                total_gaps_filled=total_gaps_filled,
                timing=timing_dict,
                completeness_pct=completeness_pct,
            )
            
            self._write_json(json_path, metadata)
            
            logger.info(f"Wrote {wav_path.name} ({len(samples)} samples, {completeness_pct:.1f}% complete)")
            
            return wav_path
            
        except Exception as e:
            logger.error(f"Failed to write WAV file: {e}")
            # Clean up temp file if it exists
            if 'tmp_path' in locals() and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except Exception:
                    pass
            return None
    
    def _period_sample_format(self) -> str:
        """The format this period's WAV is written in: the configured one,
        except that float32 drops to int16 while the decoders on PATH
        cannot read float (logged once per transition, WARNING)."""
        if self.sample_format != "float32" or self.float_capable is None:
            return self.sample_format
        try:
            ok = bool(self.float_capable())
        except Exception as e:                      # noqa: BLE001
            logger.warning("float_capable probe failed (%s); writing int16", e)
            ok = False
        if not ok and not self._float_refused:
            logger.warning(
                "sample_format is float32 but the selected wsprd/jt9 cannot "
                "read IEEE-float WAVs (not the ubersdr decoder set) — writing "
                "int16 WAVs so the decoders can read them")
        elif ok and self._float_refused:
            logger.info("decoders read IEEE-float again — writing float32 WAVs")
        self._float_refused = not ok
        return "float32" if ok else "int16"

    def write_period(
        self,
        request: DecodeRequest,
        max_files_per_band: int = 35,
    ) -> Optional[Path]:
        """
        Write a period-length WAV file from a DecodeRequest.

        Samples arrive as float32 from the ring buffer and, with
        ``sample_format == "float32"`` (the config default), are written
        UNCHANGED as an IEEE-float WAV: the UberSDR wsprd and jt9 builds
        sigmond installs read float32 WAVs directly (verified on KJ6MKI
        2026-10-28 against raw radiod captures: identical decodes to the
        int16 path, FST4W included), so nothing is quantised or rescaled
        between radiod and the decoder — rob's rule: all samples stay
        32-bit float.  ``sample_format == "int16"`` keeps the former
        behaviour (per-period peak-normalisation to the full int16 range,
        scale recorded in the sidecar) for decoders that need PCM16.

        Args:
            request: DecodeRequest with float32 samples and metadata
            max_files_per_band: Max files to keep per band directory

        Returns:
            Path to written WAV file, or None on error
        """
        try:
            self.make_room_for_file(
                request.frequency_hz, max_files_per_band,
                rx_source=request.rx_source,
            )

            band_dir = self.get_band_dir(
                request.frequency_hz, rx_source=request.rx_source,
            )
            filename = generate_period_wav_filename(
                request.frequency_hz, request.start_wallclock, request.period_seconds,
            )
            wav_path = band_dir / filename
            tmp_path = band_dir / f".{filename}.tmp"
            json_path = band_dir / f"{filename[:-4]}.json"

            if request.lease is not None and self.ring_fs is not None:
                return self._publish_ring_period(
                    request, band_dir, filename, json_path)

            samples = request.samples
            # int16 ring (KiwiSDR): report the peak in float units like before.
            unit = 32768.0 if samples.dtype == np.int16 else 1.0
            peak = (max(float(samples.max()), -float(samples.min())) / unit
                    if len(samples) else 0.0)
            sample_format = self._period_sample_format()
            if sample_format == "float32":
                # Pass the ring's float32 through untouched (IEEE float WAV,
                # format tag 3).  No normalisation: absolute level survives.
                scale = 1.0
                # Converted in 1-s chunks inside the writer: no full-length
                # float32 temp (an F5 int16 slice would otherwise grow
                # 7.2 MB -> 3 x 14.4 MB of transient copies at the boundary).
                self._write_float32_wav(tmp_path, samples, unit=unit)
            else:
                # Per-period peak-normalize float32 → int16. Uses the full
                # int16 range regardless of signal level, maximizing dynamic
                # range for weak WSPR signals.
                if peak > 0.0:
                    scale = 32767.0 / peak
                else:
                    scale = 1.0  # silent period — emit zeros
                # Normalize in 1-s chunks so no full-length float temp is
                # ever allocated.  An int16 slice is our private copy, so
                # it is rescaled in place.
                scale_native = scale / unit
                if samples.dtype == np.int16:
                    int16_samples = samples
                else:
                    int16_samples = np.empty(len(samples), dtype=np.int16)
                step = self.sample_rate
                for i in range(0, len(samples), step):
                    blk = samples[i:i + step].astype(np.float32) * scale_native
                    np.clip(blk, -32768.0, 32767.0, out=blk)
                    int16_samples[i:i + step] = blk.astype(np.int16)

                with wave.open(str(tmp_path), 'wb') as wav:
                    wav.setnchannels(1)
                    wav.setsampwidth(2)
                    wav.setframerate(self.sample_rate)
                    wav.writeframes(memoryview(int16_samples).cast('B'))

            tmp_path.rename(wav_path)
            self._write_period_sidecar(request, filename, json_path, wav_path,
                                       sample_format, peak, scale)
            return wav_path

        except Exception as e:
            logger.error(f"Failed to write period WAV file: {e}")
            if 'tmp_path' in locals() and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except Exception:
                    pass
            return None

    def _publish_ring_period(self, request: DecodeRequest, band_dir: Path,
                             filename: str, json_path: Path) -> Path:
        """ring_fs: publish the leased window as a virtual WAV (nothing is
        copied or written but the small JSON sidecar).  Same bytes as the
        real file would hold; see ring_fs.py."""
        from .ring_fs import RingWav
        lease = request.lease
        dtype = lease.ring._dtype
        unit = 32768.0 if dtype == np.int16 else 1.0
        # One pass in 1-s chunks for the peak (the sidecar reports it; the
        # int16 format scales by it).
        peak_native = 0.0
        step = self.sample_rate
        for i in range(0, lease.n, step):
            blk = lease.read(i, i + step)
            if len(blk):
                peak_native = max(peak_native, float(blk.max()), -float(blk.min()))
        peak = peak_native / unit
        sample_format = self._period_sample_format()
        if sample_format == "float32":
            scale = 1.0
            wav = RingWav(lease, self.sample_rate, "float32", unit=unit)
        else:
            scale = 32767.0 / peak if peak > 0.0 else 1.0
            wav = RingWav(lease, self.sample_rate, "int16", scale=scale / unit)
        # Flat namespace: the source's slug keeps two radios on the same
        # band apart; the name still starts with the timestamp the decoder
        # symlink parses.
        slug = source_slug(request.rx_source)
        name = f"{filename[:-4]}_{slug}.wav" if slug else filename
        wav_path = self.ring_fs.publish(name, wav)
        request.ring_name = name
        request.sidecar_path = json_path
        self._write_period_sidecar(request, filename, json_path, wav_path,
                                   sample_format, peak, scale, ring_fs=True)
        return wav_path

    def _write_period_sidecar(self, request: DecodeRequest, filename: str,
                              json_path: Path, wav_path: Path,
                              sample_format: str, peak: float, scale: float,
                              ring_fs: bool = False) -> None:
        if True:
            # Build metadata
            from datetime import timedelta
            total_gaps_filled = sum(g.duration_samples for g in request.gaps)
            n_samples = request.n_samples
            actual_samples = n_samples - total_gaps_filled
            completeness_pct = (actual_samples / n_samples * 100.0) if n_samples > 0 else 0.0
            end_time = request.start_wallclock + timedelta(seconds=request.period_seconds)

            # Get timing metadata if available
            timing_dict: Optional[dict] = None
            if self.timing_service:
                try:
                    timing_metadata = self.timing_service.get_timing_metadata(
                        wallclock_start=request.start_wallclock,
                        wallclock_end=end_time,
                        rtp_timestamp_start=request.start_rtp_timestamp,
                        rtp_timestamp_end=request.end_rtp_timestamp,
                        sample_rate=self.sample_rate,
                        # A Kiwi band is timed by the host clock, never by
                        # radiod's hf-timestd authority (spec §7b.4).
                        host_clock_only=bool(
                            self.host_clock_only is not None
                            and self.host_clock_only(request.rx_source or "")),
                    )
                    timing_dict = timing_metadata.to_dict()
                except Exception as e:
                    logger.warning(f"Failed to get timing metadata: {e}")

            sidecar = {
                "filename": filename,
                "frequency_hz": request.frequency_hz,
                "band_name": request.band_name,
                "sample_rate": self.sample_rate,
                "samples": n_samples,
                "sample_format": sample_format,
                "normalization": {
                    "float32_peak": peak,
                    "int16_scale": scale,
                },
                "period_seconds": request.period_seconds,
                "decode_modes": [m.value for m in request.modes],
                "start_rtp_timestamp": request.start_rtp_timestamp,
                "end_rtp_timestamp": request.end_rtp_timestamp,
                "wallclock_start": request.start_wallclock.isoformat(),
                "wallclock_end": end_time.isoformat(),
                "gaps": [
                    {
                        "position": g.position_samples,
                        "duration": g.duration_samples,
                        "rtp_seq_before": g.rtp_sequence_before,
                        "rtp_seq_after": g.rtp_sequence_after,
                        "timestamp": g.timestamp_utc,
                    }
                    for g in request.gaps
                ],
                "total_gaps_filled": total_gaps_filled,
                "completeness_pct": round(completeness_pct, 2),
            }

            if timing_dict:
                sidecar["timing"] = timing_dict
            if ring_fs:
                sidecar["ring_fs"] = True

            with open(json_path, 'w') as f:
                json.dump(sidecar, f, indent=2)

            logger.info(
                f"{'Published' if ring_fs else 'Wrote'} {wav_path.name} "
                f"({n_samples} samples, "
                f"{request.period_seconds}s, {completeness_pct:.1f}% complete)"
            )

    def _write_wav(self, path: Path, samples: np.ndarray, sample_width: int) -> None:
        """
        Write samples to WAV file.
        
        Args:
            path: Output path
            samples: Samples to write (int16 or float32)
            sample_width: Bytes per sample (2 for int16, 4 for float32)
        """
        if sample_width == 4:
            # Float32 WAV requires special handling
            self._write_float32_wav(path, samples)
        else:
            # Standard int16 WAV
            with wave.open(str(path), 'wb') as wav:
                wav.setnchannels(1)
                wav.setsampwidth(sample_width)
                wav.setframerate(self.sample_rate)
                wav.writeframes(samples.tobytes())
    
    def _write_float32_wav(self, path: Path, samples: np.ndarray,
                           unit: float = 1.0) -> None:
        """
        Write float32 WAV file.
        
        The standard wave module doesn't support float32, so we write manually.
        Uses IEEE float format (format code 3).
        """
        num_samples = len(samples)
        data_size = num_samples * 4  # 4 bytes per float32
        
        with open(path, 'wb') as f:
            # RIFF header
            f.write(b'RIFF')
            f.write(struct.pack('<I', 38 + data_size))  # File size - 8 (Header is now 46 bytes)
            f.write(b'WAVE')
            
            # fmt chunk
            f.write(b'fmt ')
            f.write(struct.pack('<I', 18))  # Chunk size: 18 for float32 (includes cbSize)
            f.write(struct.pack('<H', 3))   # Format: IEEE float
            f.write(struct.pack('<H', 1))   # Channels: mono
            f.write(struct.pack('<I', self.sample_rate))  # Sample rate
            f.write(struct.pack('<I', self.sample_rate * 4))  # Byte rate
            f.write(struct.pack('<H', 4))   # Block align
            f.write(struct.pack('<H', 32))  # Bits per sample
            f.write(struct.pack('<H', 0))   # cbSize: 0 (no extension data)
            
            # data chunk
            f.write(b'data')
            f.write(struct.pack('<I', data_size))
            # Chunked: astype + tobytes on the whole slice made two extra
            # full-length copies (29 MB for an F5 slice).  Byte-identical.
            step = self.sample_rate
            for i in range(0, num_samples, step):
                blk = samples[i:i + step].astype('<f4')
                if unit != 1.0:
                    blk /= np.float32(unit)
                f.write(memoryview(blk).cast('B'))
    
    def _write_json(self, path: Path, metadata: WavMetadata) -> None:
        """Write JSON sidecar file."""
        with open(path, 'w') as f:
            json.dump(metadata.to_dict(), f, indent=2)
    
    def cleanup_old_files(self, max_age_minutes: int = 35) -> int:
        """
        Remove WAV files older than max_age_minutes.

        Args:
            max_age_minutes: Maximum file age in minutes

        Returns:
            Number of files removed

        Handles broken symlinks specifically: ``.phase2/<YYMMDD_HHMM>.wav``
        is a symlink to the parent band-dir WAV.  When the parent WAV
        gets unlinked by ``enforce_max_files_per_band``, this symlink
        becomes broken — ``stat()`` then raises FileNotFoundError and
        the old code's blanket ``except`` left the symlink behind
        forever (observed B4-100 2026-05-18: 27K orphan symlinks
        consuming a directory of inodes).  Use ``lstat()`` so symlink
        metadata is inspected, not the (possibly missing) target.
        """
        import time

        removed_count = 0
        cutoff_time = time.time() - (max_age_minutes * 60)

        for wav_path in self.output_dir.rglob("*.wav"):
            # Carrier-archive scratch (.phase2/carrier.d/): a decoder may be
            # writing there right now, and CarrierArchive.sweep_scratch
            # owns its leftovers.
            if _in_carrier_scratch(wav_path):
                continue
            try:
                # lstat() does NOT follow symlinks, so broken symlinks
                # don't error out — they get unlinked just like regular
                # files.  For a live symlink, lstat reports the link's
                # own mtime (which is when wsprd created it pointing
                # at the parent WAV), so age-based cleanup still works.
                #
                # Also unconditionally remove broken symlinks regardless
                # of age — there's no scenario where keeping a broken
                # symlink helps (no consumer can read it).
                is_broken = wav_path.is_symlink() and not wav_path.exists()
                if is_broken or wav_path.lstat().st_mtime < cutoff_time:
                    # Use unlink(missing_ok=False) defensively; if the
                    # entry vanished between rglob() and now (another
                    # cleanup pass, manual rm), missing_ok=True swallows
                    # the race.
                    wav_path.unlink(missing_ok=True)
                    removed_count += 1

                    # Remove JSON sidecar if exists (only meaningful for
                    # real WAVs, not symlinks — but cheap to check)
                    json_path = wav_path.with_suffix('.json')
                    if json_path.exists():
                        json_path.unlink()

                    logger.debug(f"Removed old file: {wav_path.name}")

            except Exception as e:
                logger.warning(f"Failed to remove {wav_path}: {e}")

        if removed_count > 0:
            logger.info(f"Cleaned up {removed_count} old WAV files")

        return removed_count
    
    def enforce_max_files_per_band(self, max_files: int = 35) -> int:
        """
        Ensure no band directory has more than max_files WAV files.

        Deletes oldest files first to make room for new ones.
        This prevents filling up /dev/shm if wsprdaemon stops processing.

        Works with both layouts simultaneously: the legacy
        ``output_dir/<band>/`` and the per-source
        ``output_dir/<source-slug>/<band>/`` introduced in phase 3c.
        A "band directory" is identified as *any* directory that
        contains ``.wav`` files directly (no recursion into
        ``.phase2``-style subdirs), so the same cap applies regardless
        of how many sources are configured.

        Args:
            max_files: Maximum WAV files per band directory (default: 35)

        Returns:
            Number of files removed
        """
        removed_count = 0

        # Walk every directory under output_dir.  A band directory is
        # any directory whose direct children include a ``.wav`` file.
        # Hidden subdirs like ``.phase2`` aren't band dirs because
        # their ``*.wav`` entries are symlinks living under a band
        # dir's ``.phase2`` — not directly under the band dir itself.
        # We exclude dotted names to keep that contract.
        band_dirs: List[Path] = []
        for d in self.output_dir.rglob("*"):
            if not d.is_dir():
                continue
            if d.name.startswith("."):
                continue
            if _in_carrier_scratch(d):
                continue
            # Cheap test: any direct *.wav child?  Stop iteration as
            # soon as one is found.
            if any(True for _ in d.glob("*.wav")):
                band_dirs.append(d)

        for band_dir in band_dirs:
            # Snapshot (path, mtime) up front instead of letting the
            # ``key=`` callback stat lazily during sort.  A concurrent
            # ``make_room_for_file`` / ``cleanup_old_files`` running in
            # another thread can unlink between glob() and stat(); a
            # lazy key raises FileNotFoundError out of ``sorted()`` and
            # the caller's try/except catches it with the *deleted*
            # path in the error message (Task #31).  Skipping entries
            # whose lstat fails keeps the sort race-tolerant.
            wav_files = _safe_sorted_by_mtime(band_dir.glob("*.wav"))
            
            # Remove oldest files if over limit
            files_to_remove = len(wav_files) - max_files
            if files_to_remove > 0:
                try:
                    label = str(band_dir.relative_to(self.output_dir))
                except ValueError:
                    label = band_dir.name
                logger.warning(
                    f"{label}: {len(wav_files)} files exceeds limit of {max_files}, "
                    f"removing {files_to_remove} oldest"
                )
                
                for wav_path in wav_files[:files_to_remove]:
                    try:
                        wav_path.unlink()
                        removed_count += 1
                        
                        # Remove JSON sidecar if exists
                        json_path = wav_path.with_suffix('.json')
                        if json_path.exists():
                            json_path.unlink()
                        
                        logger.debug(f"Removed overflow file: {wav_path.name}")
                        
                    except Exception as e:
                        logger.warning(f"Failed to remove {wav_path}: {e}")
        
        if removed_count > 0:
            logger.info(f"Removed {removed_count} files to enforce max {max_files} per band")
        
        return removed_count
    
    def make_room_for_file(
        self,
        frequency_hz: int,
        max_files: int = 35,
        *,
        rx_source: str = "",
    ) -> None:
        """
        Ensure there's room for a new file in the band directory.

        Call this BEFORE writing a new file to guarantee we never exceed
        max_files.  When ``rx_source`` is set, scope to that source's
        ``<output_dir>/<slug>/<band>/`` so deletions don't span sources.

        Args:
            frequency_hz: Frequency of the band to check
            max_files: Maximum files allowed (default: 35)
            rx_source: Source identifier for per-source band-dir
        """
        band_dir = self.get_band_dir(frequency_hz, rx_source=rx_source)

        # Race-tolerant snapshot: see enforce_max_files_per_band for
        # the rationale (Task #31).
        wav_files = _safe_sorted_by_mtime(band_dir.glob("*.wav"))
        
        # Need to remove files to make room for the new one
        # We want max_files - 1 after removal so the new file brings it to max_files
        files_to_remove = len(wav_files) - (max_files - 1)
        
        if files_to_remove > 0:
            logger.warning(
                f"{band_dir.name}: Removing {files_to_remove} oldest file(s) to make room"
            )
            
            for wav_path in wav_files[:files_to_remove]:
                try:
                    wav_path.unlink()
                    
                    # Remove JSON sidecar if exists
                    json_path = wav_path.with_suffix('.json')
                    if json_path.exists():
                        json_path.unlink()
                    
                    logger.debug(f"Removed to make room: {wav_path.name}")
                    
                except Exception as e:
                    logger.warning(f"Failed to remove {wav_path}: {e}")
