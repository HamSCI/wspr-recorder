"""Stateful resampler for Kiwi audio to exactly 12000 Hz.

A crystal-clocked KiwiSDR reports ~12001.1 Hz (or e.g. 11999.02 Hz); WSPR
needs exactly 12000 Hz.  The ratio is within ~1e-4 of unity, so a windowed-sinc
fractional-delay interpolator (output sample k = input at time (k - 15)*in/out, a fixed ~1.3 ms delay) is
enough: no decimation filter is needed and a 1500 Hz tone keeps its frequency
to well under 0.01 Hz.  State (input tail + fractional position) is carried
across process() calls, so any chunking gives the same output.

A Kiwi on an external clock reports exactly 12000 Hz and is passed through
untouched (no filtering, no delay).

The kernel depends only on the fractional position, so it is tabulated once
(_PHASES phases, linear between them) instead of rebuilt for every output
sample: on a Pi Zero 2 W the direct form cost 21-28% of a core per Kiwi channel,
the table about 7%, with the same output to within float32 (2026-12-19).
"""
import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

EXACT_RATE_TOL_HZ = 0.001

_HALF = 16            # taps = 2 * _HALF
_KAISER_BETA = 8.6
_PHASES = 1024        # kernel table resolution in the fractional position


def _kernel_table():
    """Kernel weights for fractional positions f = k/_PHASES, k = 0.._PHASES:
    row k holds the 2*_HALF taps at offsets -_HALF+1 .. _HALF from floor(p),
    each sinc(o - f) times the Kaiser window read linearly at o - f."""
    win = np.kaiser(2 * _HALF + 1, _KAISER_BETA)          # centre-indexed
    offsets = np.arange(-_HALF + 1, _HALF + 1)
    f = np.arange(_PHASES + 1) / _PHASES
    d = offsets[None, :] - f[:, None]
    tab = np.sinc(d) * np.interp(d, np.arange(-_HALF, _HALF + 1), win)
    return tab.astype(np.float32), np.diff(tab, axis=0).astype(np.float32)


_TABLE, _DTABLE = _kernel_table()


class StreamResampler:
    def __init__(self, in_rate: float, out_rate: int = 12000):
        self.out_rate = out_rate
        self.set_in_rate(in_rate)

    @property
    def passthrough(self) -> bool:
        return abs(self.in_rate - self.out_rate) <= EXACT_RATE_TOL_HZ

    def set_in_rate(self, in_rate: float) -> None:
        was = getattr(self, "in_rate", None) is not None and self.passthrough
        self.in_rate = float(in_rate)
        self._step = self.in_rate / self.out_rate
        if getattr(self, "_buf", None) is None or was != self.passthrough:
            self._reset()

    def _reset(self) -> None:
        # The kernel needs _HALF samples of look-ahead, which would leave the
        # output ~_HALF samples short of in*out/in_rate.  Start the output
        # clock _HALF-1 input samples early, over a zero pre-roll, so the
        # output count tracks the rate; the cost is a constant ~1.3 ms delay
        # of the audio (irrelevant to WSPR).  _base is the absolute index of
        # _buf[0].
        self._buf = np.zeros(2 * _HALF, dtype=np.float32)
        self._base = -2 * _HALF
        self._pos = float(-(_HALF - 1))  # absolute input position of next output

    def process(self, x: np.ndarray) -> np.ndarray:
        if self.passthrough:
            return x
        buf = np.concatenate([self._buf, np.asarray(x, dtype=np.float32)])
        last = self._base + len(buf) - 1
        # Need floor(p) + _HALF <= last  ->  p < last - _HALF + 1
        limit = last - _HALF + 1
        n = int(np.ceil((limit - self._pos) / self._step)) if limit > self._pos else 0
        if n:
            # Positions stay float64: they are absolute sample indices.
            p = self._pos + self._step * np.arange(n)
            # Rounding in the ceil() above can put the last position a hair
            # past the look-ahead limit; drop it, or the tap index runs off
            # the buffer and, since state is only saved on success, every
            # later frame fails the same way.
            if p[-1] >= limit:
                p = p[p < limit]
                n = len(p)
        if n:
            ip = np.floor(p).astype(np.int64)
            ph = (p - ip) * _PHASES
            k = np.minimum(ph.astype(np.int64), _PHASES - 1)
            w = _TABLE[k] + _DTABLE[k] * (ph - k).astype(np.float32)[:, None]
            # Window i of the view is buf[i : i + 2*_HALF], the taps from
            # floor(p) - _HALF + 1 to floor(p) + _HALF.
            taps = sliding_window_view(buf, 2 * _HALF)[ip - (_HALF - 1) - self._base]
            y = np.einsum("ij,ij->i", taps, w)
        else:
            y = np.empty(0, dtype=np.float32)
        self._pos += self._step * n
        keep_from = int(np.floor(self._pos)) - _HALF + 1
        drop = max(0, keep_from - self._base)
        self._buf = buf[drop:]
        self._base += drop
        return y.astype(np.float32)
