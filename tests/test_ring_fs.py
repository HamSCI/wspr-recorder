"""ring_fs without a mount: ring leases, copy-aside on overwrite, and the
virtual WAV's bytes against the real files WavWriter writes."""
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
