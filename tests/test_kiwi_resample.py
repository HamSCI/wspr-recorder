import numpy as np
import pytest

from wspr_recorder.kiwi_resample import StreamResampler


def _run(r, x, nchunks):
    return np.concatenate([r.process(c) for c in np.array_split(x, nchunks)])


@pytest.mark.parametrize("rate", [12001.135, 11999.020338])
def test_1500hz_tone_stays_1500hz(rate):
    r = StreamResampler(rate)
    n = int(120 * rate)
    t = np.arange(n) / rate
    y = _run(r, np.sin(2 * np.pi * 1500 * t).astype(np.float32), 977)
    f = np.fft.rfftfreq(len(y), 1 / 12000)[np.argmax(np.abs(np.fft.rfft(y)))]
    assert abs(f - 1500.0) < 0.01


@pytest.mark.parametrize("rate", [12001.135, 11999.020338])
def test_output_count_tracks_rate(rate):
    r = StreamResampler(rate)
    n_in = int(rate) * 120
    n_out = sum(len(r.process(c)) for c in np.array_split(np.zeros(n_in, np.float32), 300))
    assert abs(n_out - round(n_in * 12000 / rate)) <= 2


def test_output_is_float32():
    assert StreamResampler(12001.135).process(np.zeros(512, np.float32)).dtype == np.float32


def test_chunking_invariant():
    rng = np.random.default_rng(1)
    t = np.arange(24000) / 12001.135
    x = (np.sin(2 * np.pi * 1500 * t) + 0.1 * rng.standard_normal(len(t))).astype(np.float32)
    a = StreamResampler(12001.135).process(x)
    b = _run(StreamResampler(12001.135), x, 1000)
    n = min(len(a), len(b))
    assert abs(len(a) - len(b)) <= 1
    assert np.max(np.abs(a[:n] - b[:n])) < 1e-4


def test_exact_12000_is_passthrough():
    r = StreamResampler(12000.0)
    x = np.random.randn(5000).astype(np.float32)
    assert r.passthrough and np.array_equal(r.process(x), x)


def test_rate_change_switches_mode():
    r = StreamResampler(12000.0)
    assert r.passthrough
    r.set_in_rate(12001.135)
    assert not r.passthrough
    n_in = 12001 * 60
    n_out = sum(len(r.process(c)) for c in np.array_split(np.zeros(n_in, np.float32), 100))
    assert abs(n_out - round(n_in * 12000 / 12001.135)) <= 2
    r.set_in_rate(12000.0)
    assert r.passthrough


# The direct windowed-sinc kernel the table replaced (wspr-recorder f47af91):
# rebuilt per output sample, float64.  The table version must match it.
def _reference(in_rate, chunks, out_rate=12000, half=16, beta=8.6):
    win = np.kaiser(2 * half + 1, beta)
    offs = np.arange(-half + 1, half + 1)
    step = in_rate / out_rate
    buf = np.zeros(2 * half)
    base, pos, out = -2 * half, float(-(half - 1)), []
    for x in chunks:
        buf = np.concatenate([buf, np.asarray(x, np.float64)])
        limit = base + len(buf) - 1 - half + 1
        n = int(np.ceil((limit - pos) / step)) if limit > pos else 0
        p = pos + step * np.arange(n)
        ip = np.floor(p).astype(np.int64)
        d = offs[None, :] - (p - ip)[:, None]
        w = np.sinc(d) * np.interp(d, np.arange(-half, half + 1), win)
        if n:
            out.append(np.einsum("ij,ij->i", buf[(ip[:, None] + offs[None, :]) - base], w))
        pos += step * n
        drop = max(0, int(np.floor(pos)) - half + 1 - base)
        buf, base = buf[drop:], base + drop
    return np.concatenate(out) if out else np.empty(0)


@pytest.mark.parametrize("rate", [12001.135, 11999.020338, 12003.7])
def test_matches_the_direct_kernel(rate):
    # Pi Zero 2 W, 2026-12-19: the direct kernel cost 21-28% of a core per Kiwi
    # channel; the table must give the same audio (within float32) and count.
    rng = np.random.default_rng(7)
    t = np.arange(int(rate * 20)) / rate
    x = (0.3 * np.sin(2 * np.pi * 1500 * t) + 0.05 * rng.standard_normal(len(t))).astype(np.float32)
    sizes = rng.integers(1, 2000, size=400)
    chunks = np.split(x, np.cumsum(sizes)[np.cumsum(sizes) < len(x)])
    want = _reference(rate, chunks)
    r = StreamResampler(rate)
    got = np.concatenate([r.process(c) for c in chunks])
    assert len(got) == len(want)
    assert np.max(np.abs(got - want)) < 1e-6


def test_rounding_at_the_lookahead_limit_does_not_wedge_the_channel():
    # Found live on KPH3 (2026-12-25 and -26): with absolute positions near
    # 1e9, the ceil() that counts this call's outputs can round so the last
    # position lands exactly on the look-ahead limit.  Its taps then index one
    # past the window view ("index 512 is out of bounds for axis 0 with size
    # 512"), and because state is saved only on success every later frame
    # failed the same way, wedging the band until a restart.  This is one such
    # state, found by search.
    r = StreamResampler(12000.5)
    r._buf = np.zeros(31, np.float32)
    r._base = 10**9
    r._pos = 1000000125.9832916
    produced = [len(r.process(np.zeros(512, np.float32))) for _ in range(5)]
    # The state sits 401 output positions short of the limit, the 402nd
    # rounding onto it: that one waits for the next frame.
    assert produced[0] == 401
    # After that the output clock tracks the input: 512 in at 12000.5 Hz.
    assert abs(sum(produced[1:]) - 4 * 512 * 12000 / 12000.5) <= 2
