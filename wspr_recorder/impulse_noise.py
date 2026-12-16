"""Impulse-noise alert — would a noise blanker help this band?

Power-line and switching noise often arrives as short, strong pulses.  They
raise the noise wsprd sees in every bin, but between them the band is quiet,
so dropping the few per cent of samples they occupy wins that SNR back.

Measured on each 2-minute WAV, one second at a time, from the typical (median)
sample size, which short pulses barely move:

  ratio    RMS / median |x|.  Plain noise gives 1.48, a steady tone 1.0.
  gain_db  the noise power removed by zeroing every sample larger than 5 x the
           median, less the signal lost with them.

Both are medians over the cycle's seconds, so one static crash does not count.

Checked against wsprd with and without blanking: KJ6MKI 630 m 2026-12-16,
ratio 4.2, predicted 8.3 dB, measured 9.0 dB, 9 -> 15 spots in 10 cycles;
bands at 1.45-1.6 gained 0-0.3 dB.  A KiwiSDR whose own blanker was already on
still read 2.1 but had only 1.2 dB left to gain, so a band has to pass both
thresholds.

This is advice, not a fault: it never makes ``wspr-ctl health`` unhealthy, and
nothing is blanked.  A band alerts when 10 of its last 15 cycles pass and
clears when 3 or fewer do, so it does not flap.

Env: WSPR_IMPULSE_ALERT=0 disables; WSPR_IMPULSE_RATIO (2.0) and
WSPR_IMPULSE_GAIN_DB (2.0) set the thresholds.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Deque, Dict, List, Optional, Tuple

import numpy as np

logger = logging.getLogger(__name__)

BLANK_FACTOR = 5.0        # blank samples larger than this x the median
WINDOW_CYCLES = 15        # half an hour of WSPR-2 cycles
ON_CYCLES = 10
OFF_CYCLES = 3
MIN_SECONDS = 60          # usable seconds needed to judge a cycle
MAX_ZERO_FRACTION = 0.25  # a second with more exact zeros has a gap in it
_MAINS_SECONDS = 40


@dataclass(frozen=True)
class ImpulseReading:
    ratio: float
    gain_db: float
    blank_pct: float
    mains_hz: int = 0     # 100 or 120 when the pulses repeat at that rate


def measure_impulses(samples: Optional[np.ndarray],
                     sample_rate: int) -> Optional[ImpulseReading]:
    """One cycle's reading, or None when there is too little audio to judge."""
    if samples is None or sample_rate <= 0:
        return None
    n = len(samples) // sample_rate
    if n < MIN_SECONDS:
        return None
    x = np.abs(samples[: n * sample_rate]).reshape(n, sample_rate)
    med = np.median(x, axis=1)
    ok = (med > 0) & (np.mean(x == 0, axis=1) <= MAX_ZERO_FRACTION)
    if int(ok.sum()) < MIN_SECONDS:
        return None
    x, med = x[ok], med[ok]
    power = np.square(x, dtype=np.float64)
    total = power.sum(axis=1)
    blank = x > BLANK_FACTOR * med[:, None]
    duty = blank.mean(axis=1)
    kept = np.where(blank, 0.0, power).sum(axis=1)
    gain = 10 * np.log10(total / kept) + 20 * np.log10(1 - duty)
    ratio = float(np.median(np.sqrt(total / sample_rate) / med))
    return ImpulseReading(
        ratio=round(ratio, 2),
        gain_db=round(float(np.median(gain)), 1),
        blank_pct=round(100 * float(duty.mean()), 1),
        mains_hz=_mains_rate(x[:_MAINS_SECONDS], med, sample_rate)
        if ratio >= 2.0 else 0,
    )


def _mains_rate(x: np.ndarray, med: np.ndarray, sample_rate: int) -> int:
    """100 or 120 when the pulses repeat at twice a 50 or 60 Hz mains, else 0.
    Looks for the first three harmonics standing well clear in the spectrum of
    the pulse envelope, second by second (1 Hz bins)."""
    env = np.minimum(x / med[: len(x), None], 2 * BLANK_FACTOR)
    env = env - env.mean(axis=1, keepdims=True)
    spec = np.square(np.abs(np.fft.rfft(env, axis=1))).mean(axis=0)
    if sample_rate // 2 < 1000:
        return 0
    floor = float(np.median(spec[20:1000]))
    best, rate = 0.0, 0
    for hz in (100, 120):
        level = min(float(spec[hz * k - 1: hz * k + 2].max()) for k in (1, 2, 3))
        if level > 10 * floor and level > best:
            best, rate = level, hz
    return rate


class ImpulseMonitor:
    """Per-band alert state.  Fed from decode threads, read by IPC."""

    def __init__(self, *, ratio: Optional[float] = None,
                 gain_db: Optional[float] = None,
                 enabled: Optional[bool] = None) -> None:
        self.enabled = (os.environ.get("WSPR_IMPULSE_ALERT", "1") != "0"
                        if enabled is None else enabled)
        self.ratio = _env_float("WSPR_IMPULSE_RATIO", 2.0) if ratio is None else ratio
        self.gain_db = (_env_float("WSPR_IMPULSE_GAIN_DB", 2.0)
                        if gain_db is None else gain_db)
        self._lock = threading.Lock()
        self._history: Dict[Tuple[str, str], Deque[ImpulseReading]] = {}
        self._since: Dict[Tuple[str, str], float] = {}

    def _high(self, r: ImpulseReading) -> bool:
        return r.ratio >= self.ratio and r.gain_db >= self.gain_db

    def record(self, source: str, band: str,
               reading: Optional[ImpulseReading]) -> None:
        if not self.enabled or reading is None:
            return
        key = (source, band)
        message = None
        with self._lock:
            hist = self._history.setdefault(key, deque(maxlen=WINDOW_CYCLES))
            hist.append(reading)
            high = sum(1 for r in hist if self._high(r))
            if key not in self._since and high >= ON_CYCLES:
                self._since[key] = time.time()
                message = self._advice(key)
            elif (key in self._since and len(hist) == WINDOW_CYCLES
                  and high <= OFF_CYCLES):
                del self._since[key]
                logger.info("%s %s: impulse noise has cleared", source, band)
        if message:
            logger.warning("%s — see 'wspr-ctl impulse-noise'", message)

    def _typical(self, key: Tuple[str, str]) -> dict:
        hist = list(self._history[key])
        high = [r for r in hist if self._high(r)]
        use = high if key in self._since and high else hist
        mains = [r.mains_hz for r in use if r.mains_hz]
        rate = max(set(mains), key=mains.count) if mains else 0
        return {
            "source": key[0], "band": key[1],
            "ratio": round(float(np.median([r.ratio for r in use])), 2),
            "gain_db": round(float(np.median([r.gain_db for r in use])), 1),
            "blank_pct": round(float(np.median([r.blank_pct for r in use])), 1),
            "mains_hz": rate if 2 * mains.count(rate) > len(use) else 0,
            "high_cycles": len(high), "cycles": len(hist),
            "alert": key in self._since,
            "since_utc": (time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                        time.gmtime(self._since[key]))
                          if key in self._since else None),
        }

    def _advice(self, key: Tuple[str, str]) -> str:
        t = self._typical(key)
        text = (f"{t['source']} {t['band']}: impulse noise in {t['high_cycles']} of "
                f"the last {t['cycles']} cycles (ratio {t['ratio']:.1f}; plain noise "
                f"is 1.5) — noise blanking could gain about {t['gain_db']:.0f} dB")
        if t["mains_hz"]:
            text += (f"; pulses repeat at {t['mains_hz']} Hz, so suspect "
                     f"mains-powered equipment")
        return text

    def advisories(self) -> List[str]:
        """One line per band in alert."""
        with self._lock:
            return [self._advice(k) for k in sorted(self._since)]

    def summary(self) -> dict:
        with self._lock:
            bands = [self._typical(k) for k in sorted(self._history)]
        return {"enabled": self.enabled,
                "rule": {"ratio": self.ratio, "gain_db": self.gain_db,
                         "on_cycles": ON_CYCLES, "off_cycles": OFF_CYCLES,
                         "window_cycles": WINDOW_CYCLES},
                "bands": bands, "advisories": self.advisories()}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def render_impulse_noise(summary: dict) -> str:
    """The readable form, for `wspr-ctl impulse-noise`."""
    if not summary.get("enabled", True):
        return "The impulse-noise alert is turned off (WSPR_IMPULSE_ALERT=0)."
    rule, bands = summary.get("rule", {}), summary.get("bands", [])
    if not bands:
        return "No cycles measured yet."
    lines = [f"{'source':<24} {'band':>5} {'ratio':>6} {'gain dB':>8} {'high cycles':>12}"]
    for b in bands:
        lines.append(f"{b['source'][:24]:<24} {b['band']:>5} {b['ratio']:>6.2f} "
                     f"{b['gain_db']:>8.1f} {b['high_cycles']:>7}/{b['cycles']:<4}"
                     + (f" ALERT since {b['since_utc']}" if b["alert"] else ""))
    lines += ["", f"ratio: plain noise is 1.48.  A cycle is high at ratio >= "
                  f"{rule.get('ratio')} and gain >= {rule.get('gain_db')} dB;",
              f"{rule.get('on_cycles')} high cycles in the last "
              f"{rule.get('window_cycles')} raise an alert."]
    lines += [""] + (summary.get("advisories") or ["No band needs noise blanking."])
    return "\n".join(lines)


# Module-level singleton, like decode_health.HEALTH.
IMPULSES = ImpulseMonitor()
