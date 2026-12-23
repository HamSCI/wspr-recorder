"""Small-host memory changes: native int16 Kiwi ring, single-copy wrapped
extraction, and chunked WAV writes that never build a full-length temp."""

import struct
import types

import numpy as np

from wspr_recorder import decoder as decoder_mod
from wspr_recorder.ring_buffer import RingBuffer
from wspr_recorder.wav_writer import WavWriter

SR = 12000


def _f32_from_int16(n, seed=1):
    rng = np.random.default_rng(seed)
    pcm = rng.integers(-32768, 32768, n, dtype=np.int16)
    return pcm, pcm.astype(np.float32) / np.float32(32768.0)


def test_int16_ring_round_trips_kiwi_float_exactly():
    ring = RingBuffer(capacity_seconds=60, sample_rate=SR, dtype=np.int16)
    pcm, f = _f32_from_int16(SR * 10)
    ring.write_samples(f)
    out, _gaps = ring.extract_by_offset(0, len(pcm))
    assert out.dtype == np.int16
    np.testing.assert_array_equal(out, pcm)
    assert ring.to_dict()["memory_bytes"] == ring._capacity * 2


def test_int16_ring_clips_out_of_range_float():
    ring = RingBuffer(capacity_seconds=60, sample_rate=SR, dtype=np.int16)
    ring.write_samples(np.array([1.5, -1.5, 0.5], dtype=np.float32))
    out, _ = ring.extract_by_offset(0, 3)
    np.testing.assert_array_equal(out, [32767, -32768, 16384])


def test_wrapped_extract_matches_concatenation():
    for dtype in (np.float32, np.int16):
        ring = RingBuffer(capacity_seconds=60, sample_rate=SR, dtype=dtype)
        cap = ring._capacity
        pcm, f = _f32_from_int16(cap + cap // 2, seed=2)
        src = pcm if dtype == np.int16 else f
        ring.write_samples(src[: cap // 3])
        ring.write_samples(src[cap // 3:])
        start = len(src) - cap + 1000            # window crosses the wrap
        n = cap - 2000
        out, _ = ring.extract_by_offset(start, n)
        assert out.dtype == np.dtype(dtype)
        np.testing.assert_array_equal(out, src[start:start + n])


def _float_wav_payload(path):
    data = open(path, "rb").read()
    assert data[:4] == b"RIFF" and struct.unpack("<H", data[20:22])[0] == 3
    return data[46:]


def test_chunked_float32_wav_is_byte_identical(tmp_path):
    w = types.SimpleNamespace(sample_rate=SR)
    pcm, f = _f32_from_int16(SR * 7 + 123, seed=3)   # not a whole second
    # float32 ring: same bytes as the former astype('<f4').tobytes()
    WavWriter._write_float32_wav(w, tmp_path / "a.wav", f)
    assert _float_wav_payload(tmp_path / "a.wav") == f.astype("<f4").tobytes()
    # int16 ring: converted per chunk to the same floats as a full-length
    # astype(float32) / 32768
    WavWriter._write_float32_wav(w, tmp_path / "b.wav", pcm, unit=32768.0)
    want = (pcm.astype(np.float32) / np.float32(32768.0)).astype("<f4").tobytes()
    assert _float_wav_payload(tmp_path / "b.wav") == want


def test_jt9_limit_defaults_off():
    # No WSPR_JT9_MAX_CONCURRENT in the environment: jt9 runs unlimited.
    assert decoder_mod._JT9_LIMIT == 0 and decoder_mod._JT9_SLOTS is None
