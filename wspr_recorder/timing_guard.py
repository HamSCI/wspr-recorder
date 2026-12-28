"""Cycle-dt timing guard — external-truth re-anchor trigger.

WSPR transmitters are UTC-aligned, so the per-cycle average decoder dt
(already computed for the cycle log line) measures the recorder's
slot-anchor offset from true UTC — a reference no stale or self-consistent
radiod mapping can fool.

The internal guards can go blind in exactly the failure they exist to
catch: the abs-divergence check measures against the same
StatusListener-refreshed ChannelInfo that places the windows (a frozen or
drift-tracking feed reads as zero divergence), sub-threshold steps
accumulate without ever tripping the 0.75 s gate, and ka9q-python removed
the anchor_epoch step detection on 2026-06-28 (the field is vestigial, so
the epoch watcher can never fire).  Observed 2026-07-16 on B4-100: radiod
output steps walked wspr dt from +0.2 s to -1.9 s across 10 minutes with
zero faults raised, while FT8 (freshly re-anchored) stayed clean.

This module is the pure, unit-testable strike logic; WsprRecorder wires
it to CycleBatcher's on_cycle_dt hook and, on fire, re-anchors every band
recorder of the offending rx against its current ChannelState (the same
recovery as the stream-restored path).
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from statistics import median
from typing import Optional, Sequence, Tuple

# Env knobs (read once by from_env): WSPR_DT_GUARD_SEC (0 disables),
# WSPR_DT_GUARD_MIN_SPOTS, WSPR_DT_GUARD_CYCLES, WSPR_DT_GUARD_AGREE_SEC.


@dataclass
class DtGuardConfig:
    # |avg dt| beyond this = misplaced window.  wsprd tolerates roughly
    # +/-2 s, so 1.25 s recovers while decodes are still (partially)
    # landing, and sits above the benign 0.25-0.31 s output jitter of a
    # busy radiod plus normal decode scatter.
    threshold_sec: float = 1.25
    # Need a real population for the average — transmitters' own timing
    # errors cancel across many spots, but a lone rogue TX must not
    # trigger a fleet-wide re-anchor.
    min_spots: int = 5
    # Consecutive offending cycles before firing (a one-off decode
    # oddity passes; a real anchor fault persists every cycle).
    cycles: int = 2
    # A cycle's dt is the MEDIAN of its spots, and it counts only when a
    # strict majority of spots lie within this distance of that median.
    # ⛔ KPH3, 2026-12-28: WB6KAL on 630/2200 m began transmitting ~6.8 s
    # late; with 2-3 spots per cycle the AVERAGE followed it to +2..+3 s and
    # the guard re-anchored a healthy recorder three times (00:58, 01:54,
    # 03:08Z), and once broke a strike run on a real -1.3 s drift.  The
    # median ignores one rogue among three; the majority test makes a
    # two-spot cycle that disagrees (-0.06 and +6.55) carry no evidence
    # instead of reading as +3.25 s.
    agree_sec: float = 0.5

    @classmethod
    def from_env(cls) -> Optional["DtGuardConfig"]:
        """Build from env; returns None when disabled (WSPR_DT_GUARD_SEC=0)."""
        try:
            threshold = float(os.environ.get("WSPR_DT_GUARD_SEC", "1.25"))
        except ValueError:
            threshold = 1.25
        if threshold <= 0:
            return None
        try:
            min_spots = int(os.environ.get("WSPR_DT_GUARD_MIN_SPOTS", "5"))
        except ValueError:
            min_spots = 5
        try:
            cycles = int(os.environ.get("WSPR_DT_GUARD_CYCLES", "2"))
        except ValueError:
            cycles = 2
        try:
            agree = float(os.environ.get("WSPR_DT_GUARD_AGREE_SEC", "0.5"))
        except ValueError:
            agree = 0.5
        return cls(threshold_sec=threshold, min_spots=min_spots,
                   cycles=max(1, cycles), agree_sec=max(0.0, agree))


def cycle_dt_consensus(dts: Sequence[float],
                       agree_sec: float) -> Optional[float]:
    """The cycle's slot-anchor offset: the median spot dt, or None.

    None when there are no spots, or when no strict majority of them lies
    within ``agree_sec`` of the median: the spots disagree, so the cycle
    says nothing about the anchor (one late transmitter among two spots is
    not a timing fault).  A real anchor fault moves every spot together, so
    they still agree and the median reports the offset.
    """
    vals = [float(d) for d in dts if d is not None]
    if not vals:
        return None
    med = median(vals)
    support = sum(1 for d in vals if abs(d - med) <= agree_sec)
    if 2 * support <= len(vals):
        return None
    return med


def dt_guard_evidence(
    avg_dt: Optional[float],
    n_spots: int,
    cfg: "DtGuardConfig",
    *,
    fired: bool,
) -> Optional[bool]:
    """This cycle's evidence for a RecoveryLadder: True / False / None.

    ``True`` healthy, ``False`` faulted, ``None`` no evidence — the SAME
    three-way distinction ``dt_guard_step`` already makes, and the reason the
    ladder needs its own reading of the cycle rather than ``not fire``.

    ⛔ AC0G-ND, 2026-09-03.  During a persistent fault the guard fires on
    every SECOND cycle: it needs ``cfg.cycles`` consecutive offending cycles,
    then resets the count for a clean slate.  So the cycles in between are
    offending but silent.  Reading them as healthy would clear the ladder each
    time and escalation could never arrive — the recorder would re-anchor,
    fault, re-anchor, fault for as long as the fault lasted, which is exactly
    what it did that night.

    A strike that has not yet fired is therefore NOT healthy; it is simply not
    yet proof.  Only a cycle with a real population and |dt| inside the
    threshold clears the ladder, for the same reason the guard itself gives:
    "a genuine fault should not be forgiven by a quiet band-minute".
    """
    if fired:
        return False
    if avg_dt is None or n_spots < cfg.min_spots:
        return None
    if abs(avg_dt) <= cfg.threshold_sec:
        return True
    return None


def dt_guard_step(
    strikes: int,
    avg_dt: Optional[float],
    n_spots: int,
    cfg: DtGuardConfig,
) -> Tuple[int, bool]:
    """One guard step for one rx cycle -> (new_strikes, fire).

    Cycles with no dt or too few spots neither add strikes nor clear
    them — a low-activity cycle carries no evidence either way, and a
    genuine fault should not be forgiven by a quiet band-minute.
    A healthy cycle (|avg dt| within threshold, real population) clears
    the strikes.  Firing resets the count so recovery gets a clean slate.
    """
    if avg_dt is None or n_spots < cfg.min_spots:
        return strikes, False
    if abs(avg_dt) <= cfg.threshold_sec:
        return 0, False
    strikes += 1
    if strikes >= cfg.cycles:
        return 0, True
    return strikes, False


# ─── wall-clock slot guard ───────────────────────────────────────────────
#
# The dt guard above needs decoded spots to measure dt — in a GROSS anchor
# fault (minutes off) there are ZERO decodes, so it is blind exactly when
# the damage is worst.  Observed 2026-07-23 on B4: recorders anchored
# while radiod was still starting came up ~+10 min ahead; every WAV was
# labeled 10 min in the future, 0 spots for 20+ min, noise flowing, dt
# guard silent, and the fleet timing watchdog refused to act ("no peer
# decoding" — a single-instance host never has a peer).
#
# This guard needs no decodes.  Physics: a slot labeled T with period P
# can only FINISH filling at true wall time >= T+P — samples arrive in
# real time.  A complete slot harvested well BEFORE its nominal end is
# impossible unless the RTP→UTC anchor is ahead of true UTC.  (The
# behind-anchor direction closes slots late, which is indistinguishable
# from benign decode backlog at this hook — the dt guard owns that side
# once decodes trickle in.)  System clock is chrony-disciplined (the
# recorder refuses to start capture until chrony settles), so wall clock
# is the one ruler the radiod mapping cannot fool.


@dataclass
class WallClockGuardConfig:
    # A complete slot finishing more than this many seconds before its
    # nominal end time is physically impossible with a sane anchor.
    # Write/flush jitter is sub-second; 5 s is far above any of it and
    # far below any fault worth re-anchoring for.
    threshold_sec: float = 5.0
    # Consecutive impossible slots (across bands of one rx) before
    # firing.  All ~17 bands of a broken rx offend every cycle, so this
    # trips within one cycle while a lone glitch cannot.
    strikes: int = 3
    # Partial slots (shutdown flush, stream-gap harvest) may legitimately
    # close early — only near-complete slots carry evidence.
    min_completeness_pct: float = 90.0

    @classmethod
    def from_env(cls) -> Optional["WallClockGuardConfig"]:
        """Build from env; returns None when disabled
        (WSPR_WALLCLOCK_GUARD_SEC=0)."""
        try:
            threshold = float(
                os.environ.get("WSPR_WALLCLOCK_GUARD_SEC", "5.0"))
        except ValueError:
            threshold = 5.0
        if threshold <= 0:
            return None
        try:
            strikes = int(os.environ.get("WSPR_WALLCLOCK_GUARD_STRIKES", "3"))
        except ValueError:
            strikes = 3
        return cls(threshold_sec=threshold, strikes=max(1, strikes))


def wallclock_guard_evidence(
    early_by_sec: Optional[float],
    completeness_pct: float,
    cfg: "WallClockGuardConfig",
    *,
    fired: bool,
) -> Optional[bool]:
    """This slot's evidence for a RecoveryLadder: True / False / None.

    Same three-way split as ``wallclock_guard_step``: fired = fault, a
    physically plausible slot = healthy, and anything inert — unknown timing,
    or a partial slot that may legitimately close early — carries no evidence.
    An accumulated strike that has not yet fired is not healthy either; it is
    simply not yet proof.

    ⛔ AC0G-ND, 2026-09-03.  This guard is the one that works when the dt
    guard cannot.  A runaway anchor kills every decode, so `dt= ----` and the
    dt guard sees no samples at all — it goes blind exactly when it is needed.
    The wall-clock guard needs no decodes, and it fired every cycle for six
    hours while re-anchoring and never escalating, the slot labels running
    further ahead each time:

        slot 15:56:00 finished 21858.5s BEFORE its nominal end
        slot 15:58:00 finished 21915.9s BEFORE its nominal end
        slot 16:00:00 finished 21972.1s BEFORE its nominal end

    So this guard needs the ladder more than the dt guard does, and the first
    wiring of it reached only the dt guard.
    """
    if fired:
        return False
    if early_by_sec is None or completeness_pct < cfg.min_completeness_pct:
        return None
    if early_by_sec <= cfg.threshold_sec:
        return True
    return None


def wallclock_guard_step(
    strikes: int,
    early_by_sec: Optional[float],
    completeness_pct: float,
    cfg: WallClockGuardConfig,
) -> Tuple[int, bool]:
    """One guard step for one harvested slot -> (new_strikes, fire).

    ``early_by_sec`` is (slot_start + period) - now: positive means the
    slot completed before its nominal end — the impossible direction.
    Unknown timing or an incomplete slot is inert (no strike, no
    forgiveness).  A physically plausible slot clears the strikes.
    Firing resets the count so recovery gets a clean slate.
    """
    if early_by_sec is None or completeness_pct < cfg.min_completeness_pct:
        return strikes, False
    if early_by_sec <= cfg.threshold_sec:
        return 0, False
    strikes += 1
    if strikes >= cfg.strikes:
        return 0, True
    return strikes, False
