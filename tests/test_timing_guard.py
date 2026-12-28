"""Tests for the cycle-dt external-truth timing guard (timing_guard.py)."""

from wspr_recorder.timing_guard import DtGuardConfig, dt_guard_step


CFG = DtGuardConfig(threshold_sec=1.25, min_spots=5, cycles=2)


def test_healthy_cycle_no_strike():
    assert dt_guard_step(0, 0.2, 40, CFG) == (0, False)


def test_healthy_cycle_clears_existing_strikes():
    assert dt_guard_step(1, -0.3, 40, CFG) == (0, False)


def test_offending_cycle_accumulates_then_fires():
    strikes, fire = dt_guard_step(0, -1.9, 40, CFG)
    assert (strikes, fire) == (1, False)
    strikes, fire = dt_guard_step(strikes, -1.8, 35, CFG)
    assert fire
    assert strikes == 0  # clean slate for post-recovery evaluation


def test_positive_offsets_count_too():
    strikes, fire = dt_guard_step(1, 1.6, 20, CFG)
    assert fire


def test_low_population_is_inert_both_ways():
    # Too few spots: neither adds a strike...
    assert dt_guard_step(0, -1.9, 3, CFG) == (0, False)
    # ...nor forgives one (a quiet band-minute is not evidence of health).
    assert dt_guard_step(1, -0.1, 2, CFG) == (1, False)


def test_missing_dt_is_inert():
    assert dt_guard_step(1, None, 50, CFG) == (1, False)


def test_boundary_value_is_healthy():
    # Exactly at the threshold does not strike (<= is healthy).
    assert dt_guard_step(1, 1.25, 40, CFG) == (0, False)


def test_single_cycle_config_fires_immediately():
    cfg = DtGuardConfig(threshold_sec=1.0, min_spots=1, cycles=1)
    strikes, fire = dt_guard_step(0, 1.5, 1, cfg)
    assert fire


def test_from_env_disable(monkeypatch):
    monkeypatch.setenv("WSPR_DT_GUARD_SEC", "0")
    assert DtGuardConfig.from_env() is None


def test_from_env_defaults(monkeypatch):
    monkeypatch.delenv("WSPR_DT_GUARD_SEC", raising=False)
    monkeypatch.delenv("WSPR_DT_GUARD_MIN_SPOTS", raising=False)
    monkeypatch.delenv("WSPR_DT_GUARD_CYCLES", raising=False)
    cfg = DtGuardConfig.from_env()
    assert cfg is not None
    assert cfg.threshold_sec == 1.25
    assert cfg.min_spots == 5
    assert cfg.cycles == 2


# ─── wall-clock slot guard ───────────────────────────────────────────────

from wspr_recorder.timing_guard import (
    WallClockGuardConfig, wallclock_guard_step,
)

WCFG = WallClockGuardConfig(threshold_sec=5.0, strikes=3,
                            min_completeness_pct=90.0)


def test_wallclock_plausible_slot_no_strike():
    # Finished right at its nominal end (small negative = finished after).
    assert wallclock_guard_step(0, -1.2, 100.0, WCFG) == (0, False)


def test_wallclock_late_slot_clears_strikes():
    # Decode backlog: finished well after nominal end — plausible, clears.
    assert wallclock_guard_step(2, -240.0, 100.0, WCFG) == (0, False)


def test_wallclock_impossible_slots_accumulate_then_fire():
    # The 2026-07-23 B4 incident: anchor +10 min ahead, slots complete
    # ~600 s before their nominal end, every band, every cycle.
    strikes, fire = wallclock_guard_step(0, 598.0, 100.0, WCFG)
    assert (strikes, fire) == (1, False)
    strikes, fire = wallclock_guard_step(strikes, 601.0, 100.0, WCFG)
    assert (strikes, fire) == (2, False)
    strikes, fire = wallclock_guard_step(strikes, 597.0, 100.0, WCFG)
    assert fire
    assert strikes == 0  # clean slate for post-recovery evaluation


def test_wallclock_partial_slot_is_inert_both_ways():
    # Shutdown flush / stream-gap harvest close early with gaps: neither
    # a strike...
    assert wallclock_guard_step(0, 90.0, 40.0, WCFG) == (0, False)
    # ...nor forgiveness (an incomplete slot is not evidence of health).
    assert wallclock_guard_step(2, -1.0, 40.0, WCFG) == (2, False)


def test_wallclock_unknown_timing_is_inert():
    assert wallclock_guard_step(1, None, 100.0, WCFG) == (1, False)


def test_wallclock_jitter_within_threshold_clears():
    assert wallclock_guard_step(2, 3.9, 100.0, WCFG) == (0, False)


def test_wallclock_env_disable():
    import os
    os.environ["WSPR_WALLCLOCK_GUARD_SEC"] = "0"
    try:
        assert WallClockGuardConfig.from_env() is None
    finally:
        del os.environ["WSPR_WALLCLOCK_GUARD_SEC"]


# --- evidence for the RecoveryLadder ------------------------------------
#
# ⛔ AC0G-ND, 2026-09-03.  The dt-guard caught a slot anchor eight minutes off
# true UTC, re-anchored all 17 bands, faulted again two cycles later,
# re-anchored, faulted — and would have continued all night.  It counts
# STRIKES toward firing and never counts FIRES, so nothing could conclude that
# re-anchoring was not working.  Every liveness check stayed green throughout:
# the recorder completed 120 s slots at "100% complete" and decoded nothing.
#
# Escalating needs a per-cycle verdict, and `not fire` is the wrong one:
# during a persistent fault the guard fires on every SECOND cycle (it needs
# `cycles` consecutive offenders, then resets for a clean slate), so the
# in-between cycles are offending but silent.  Reading those as healthy would
# clear the ladder every time and the escalation could never arrive.

from wspr_recorder.timing_guard import dt_guard_evidence  # noqa: E402


def _cfg(threshold=1.0, cycles=2, min_spots=3):
    return DtGuardConfig(threshold_sec=threshold, cycles=cycles,
                         min_spots=min_spots)


def test_a_fired_cycle_is_a_fault():
    assert dt_guard_evidence(+8.0, 10, _cfg(), fired=True) is False


def test_a_clean_cycle_with_a_real_population_is_healthy():
    assert dt_guard_evidence(+0.2, 10, _cfg(), fired=False) is True


def test_a_quiet_band_minute_carries_no_evidence():
    # The guard's own rule: "a genuine fault should not be forgiven by a
    # quiet band-minute."  The ladder must not be cleared by one either.
    assert dt_guard_evidence(+0.2, 1, _cfg(), fired=False) is None
    assert dt_guard_evidence(None, 10, _cfg(), fired=False) is None


def test_an_unfired_STRIKE_is_not_healthy():
    # ⛔ THE case that makes escalation possible.  This cycle is offending
    # (dt beyond threshold) but has not yet fired.  Calling it healthy would
    # reset the ladder on every second cycle of a persistent fault.
    assert dt_guard_evidence(+8.0, 10, _cfg(), fired=False) is None


def test_a_persistent_fault_reaches_the_restart():
    """End to end over the guard's real firing pattern.

    Two offending cycles fire, the count resets, two more fire again — so the
    ladder sees fault, (nothing), fault and reaches its second rung.  With
    120 s WSPR cycles that is roughly eight minutes to self-repair, against
    never before.
    """
    from ka9q.recovery_ladder import RecoveryAction, RecoveryLadder

    cfg = _cfg()
    ladder = RecoveryLadder(reprovision_after=1, full_reset_after=2,
                            restart_after=2)
    strikes = 0
    actions = []
    for _ in range(4):                      # four consecutive offending cycles
        strikes, fire = dt_guard_step(strikes, +8.0, 10, cfg)
        ev = dt_guard_evidence(+8.0, 10, cfg, fired=fire)
        actions.append(None if ev is None else ladder.observe(healthy=ev))

    assert actions == [None,
                       RecoveryAction.REPROVISION,
                       None,
                       RecoveryAction.RESTART_SELF], actions


def test_recovery_before_the_second_fire_forecloses_the_restart():
    # ⛔ Safety.  Re-anchoring that WORKS must not be followed by a restart:
    # killing a recovered recorder is worse than the fault it answered.
    from ka9q.recovery_ladder import RecoveryAction, RecoveryLadder

    cfg = _cfg()
    ladder = RecoveryLadder(reprovision_after=1, full_reset_after=2,
                            restart_after=2)
    strikes = 0
    for dt in (+8.0, +8.0):                 # fires on the second
        strikes, fire = dt_guard_step(strikes, dt, 10, cfg)
        ev = dt_guard_evidence(dt, 10, cfg, fired=fire)
        if ev is not None:
            act = ladder.observe(healthy=ev)
    assert act is RecoveryAction.REPROVISION

    # the re-anchor worked: a clean cycle clears everything
    strikes, fire = dt_guard_step(strikes, +0.1, 10, cfg)
    ev = dt_guard_evidence(+0.1, 10, cfg, fired=fire)
    assert ladder.observe(healthy=ev) is RecoveryAction.NONE
    assert ladder.consecutive_degraded == 0


# --- the wall-clock guard needs the ladder MORE than the dt guard ---------
#
# ⛔ AC0G-ND, 2026-09-03.  The first ladder wiring reached only the dt guard,
# and the fault that followed proved that was the wrong guard: a runaway
# anchor destroys every decode, so `dt= ----`, the dt guard has no samples to
# judge, and it goes blind exactly when it is needed.  The wall-clock guard
# needs no decodes.  It fired every cycle for SIX HOURS, re-anchoring each
# time and never escalating, while the slot labels ran further ahead:
#
#     slot 15:56:00 finished 21858.5s BEFORE its nominal end
#     slot 15:58:00 finished 21915.9s BEFORE its nominal end
#     slot 16:00:00 finished 21972.1s BEFORE its nominal end

from wspr_recorder.timing_guard import (  # noqa: E402
    WallClockGuardConfig, wallclock_guard_evidence, wallclock_guard_step,
)


def _wcfg(threshold=5.0, strikes=3, min_completeness=90.0):
    return WallClockGuardConfig(threshold_sec=threshold, strikes=strikes,
                                min_completeness_pct=min_completeness)


def test_a_fired_slot_is_a_fault():
    assert wallclock_guard_evidence(21858.5, 100.0, _wcfg(), fired=True) is False


def test_a_physically_plausible_slot_is_healthy():
    # Completed at or after its nominal end — the only sane direction.
    assert wallclock_guard_evidence(-0.4, 100.0, _wcfg(), fired=False) is True


def test_a_partial_slot_carries_no_evidence():
    # A shutdown flush or gap harvest may legitimately close early; the
    # guard's own rule is "no strike, no forgiveness".
    assert wallclock_guard_evidence(900.0, 40.0, _wcfg(), fired=False) is None


def test_unknown_timing_carries_no_evidence():
    assert wallclock_guard_evidence(None, 100.0, _wcfg(), fired=False) is None


def test_an_unfired_strike_is_not_healthy():
    # Offending but not yet proof — must neither advance nor clear.
    assert wallclock_guard_evidence(900.0, 100.0, _wcfg(), fired=False) is None


def test_six_hours_of_re_anchoring_would_now_escalate():
    """The live sequence, judged once per slot as the recorder does.

    Three offending near-complete slots fire the guard (strikes=3). Judged one
    slot at a time, the second fire reaches RESTART_SELF — so the recorder
    replaces itself after roughly two cycles instead of re-anchoring for six
    hours.
    """
    from ka9q.recovery_ladder import RecoveryAction, RecoveryLadder

    cfg = _wcfg()
    ladder = RecoveryLadder(reprovision_after=1, full_reset_after=2,
                            restart_after=2)
    strikes = 0
    judged = []
    early = 21858.5
    for _ in range(6):                       # six offending slots
        strikes, fire = wallclock_guard_step(strikes, early, 100.0, cfg)
        ev = wallclock_guard_evidence(early, 100.0, cfg, fired=fire)
        if ev is not None:
            judged.append(ladder.observe(healthy=ev))
        early += 56.1                        # the measured growth per slot

    assert judged == [RecoveryAction.REPROVISION,
                      RecoveryAction.RESTART_SELF], judged


def test_a_recovered_anchor_forecloses_the_restart():
    # ⛔ Safety: re-anchoring that WORKS must not be followed by a restart.
    from ka9q.recovery_ladder import RecoveryAction, RecoveryLadder

    cfg = _wcfg()
    ladder = RecoveryLadder(reprovision_after=1, full_reset_after=2,
                            restart_after=2)
    strikes = 0
    for _ in range(3):                       # fires on the third
        strikes, fire = wallclock_guard_step(strikes, 900.0, 100.0, cfg)
        ev = wallclock_guard_evidence(900.0, 100.0, cfg, fired=fire)
        if ev is not None:
            act = ladder.observe(healthy=ev)
    assert act is RecoveryAction.REPROVISION

    strikes, fire = wallclock_guard_step(strikes, -0.3, 100.0, cfg)
    ev = wallclock_guard_evidence(-0.3, 100.0, cfg, fired=fire)
    assert ladder.observe(healthy=ev) is RecoveryAction.NONE
    assert ladder.consecutive_degraded == 0


def test_both_guards_share_one_ladder():
    """Either guard reaching futility is the same conclusion.

    They detect one fault — the anchor is wrong — so a dt-guard fault
    followed by a wall-clock fault must escalate, rather than each guard
    counting to two on its own while the station stays broken.
    """
    from ka9q.recovery_ladder import RecoveryAction, RecoveryLadder

    ladder = RecoveryLadder(reprovision_after=1, full_reset_after=2,
                            restart_after=2)
    assert ladder.observe(
        healthy=dt_guard_evidence(+8.0, 10, _cfg(), fired=True)
    ) is RecoveryAction.REPROVISION
    assert ladder.observe(
        healthy=wallclock_guard_evidence(21858.5, 100.0, _wcfg(), fired=True)
    ) is RecoveryAction.RESTART_SELF


# --- the restart must actually happen, from a worker thread ---------------
#
# ⛔ AC0G-ND, 2026-09-03.  The first implementation raised SystemExit, and
# both timing guards are hooks that run on WORKER threads (CycleBatcher's
# flush hook, and the decode path).  SystemExit raised off the main thread
# does not exit the interpreter — it terminates that one thread, silently.
#
# The result was worse than the fault it answered: the escalation logged
# "only a restart clears it" six times in twelve minutes, the process stayed
# up, and each attempt quietly killed a worker thread.  WSPR bands fell from
# 17 to 2-5 as those threads died.

import re as _re  # noqa: E402
from pathlib import Path as _Path  # noqa: E402

_MAIN = _Path(__file__).resolve().parent.parent / "wspr_recorder" / "__main__.py"


def _restart_method_source() -> str:
    text = _MAIN.read_text()
    m = _re.search(r"def _request_self_restart\(self\)(.|\n)*?\n    def ", text)
    assert m, "_request_self_restart not found — did it get renamed?"
    return m.group(0)


def test_the_restart_does_not_use_SystemExit():
    # SystemExit is thread-local in effect. A guard hook raising it kills a
    # worker and leaves the fault in place.
    # The docstring names SystemExit to warn against it, so look for it as a
    # STATEMENT — a line that actually raises — not as a word.
    raises = [ln.strip() for ln in _restart_method_source().splitlines()
              if ln.strip().startswith("raise SystemExit")]
    assert raises == [], (
        f"SystemExit off the main thread kills only that thread — it cannot "
        f"replace the process (AC0G-ND 2026-09-03): {raises}")


def test_it_signals_its_own_process():
    body = _restart_method_source()
    assert "os.kill(os.getpid()" in body, (
        "a signal to our own pid reaches the main thread from any thread")
    assert "SIGTERM" in body, (
        "SIGTERM lets the process run its own shutdown and looks to systemd "
        "like an ordinary stop, which Restart=always replaces")


def test_there_is_a_last_resort_if_the_signal_does_not_take():
    body = _restart_method_source()
    assert "os._exit" in body, (
        "a signal that is blocked or ignored must not leave the station "
        "broken with nothing further attempted")


def test_the_reason_is_recorded_where_it_regressed():
    # Whitespace-normalised: the explanation wraps across lines.
    body = " ".join(_restart_method_source().split())
    assert "worker thread" in body


# ─── cycle dt consensus (median + majority) ──────────────────────────────
#
# ⛔ KPH3, 2026-12-28: WB6KAL began transmitting ~6.8 s late.  The cycle
# AVERAGE followed it and the guard re-anchored a healthy recorder.  These
# are that night's real spot dts.

import logging  # noqa: E402

from wspr_recorder.timing_guard import cycle_dt_consensus  # noqa: E402


def test_consensus_no_spots_is_none():
    assert cycle_dt_consensus([], 0.5) is None
    assert cycle_dt_consensus([None, None], 0.5) is None


def test_consensus_one_rogue_among_three_is_ignored():
    # 03:08Z: KE7A -0.32, W7IUV -0.40, WB6KAL +6.89 (average +2.06)
    assert cycle_dt_consensus([-0.32, -0.40, 6.89], 0.5) == -0.32


def test_consensus_two_spots_that_disagree_carry_no_evidence():
    # 01:54Z: NV4X -0.06, WB6KAL +6.55 (average and median +3.25)
    assert cycle_dt_consensus([-0.06, 6.55], 0.5) is None


def test_consensus_two_spots_that_agree_report_the_offset():
    # A real anchor fault moves every spot together.
    assert abs(cycle_dt_consensus([-2.0, -2.04], 0.5) - (-2.02)) < 1e-9


def test_consensus_real_fault_with_a_rogue_still_reports_the_offset():
    assert cycle_dt_consensus([-1.9, -2.0, -1.8, 6.9], 0.5) == -1.85


def test_consensus_scattered_spots_carry_no_evidence():
    assert cycle_dt_consensus([-3.0, 0.0, 3.0], 0.5) is None


def test_consensus_large_healthy_population():
    dts = [0.1, 0.2, -0.1, 0.3, 0.0, 6.8, 0.2, -0.2]
    assert abs(cycle_dt_consensus(dts, 0.5) - 0.15) < 1e-9


def test_from_env_agree(monkeypatch):
    monkeypatch.delenv("WSPR_DT_GUARD_AGREE_SEC", raising=False)
    assert DtGuardConfig.from_env().agree_sec == 0.5
    monkeypatch.setenv("WSPR_DT_GUARD_AGREE_SEC", "0.8")
    assert DtGuardConfig.from_env().agree_sec == 0.8
    monkeypatch.setenv("WSPR_DT_GUARD_AGREE_SEC", "junk")
    assert DtGuardConfig.from_env().agree_sec == 0.5


class _Rec:
    """Just enough WsprRecorder to drive _on_cycle_dt."""

    def __init__(self, cfg):
        from wspr_recorder.__main__ import WsprRecorder
        self._dt_guard_cfg = cfg
        self._dt_guard_strikes = {}
        self.observed = []
        self.fired = []
        self._on_cycle_dt = WsprRecorder._on_cycle_dt.__get__(self)

    def _dt_guard_observe(self, rx, dt, n, cfg, *, fired):
        self.observed.append((dt, n, fired))
        if fired:
            self.fired.append(dt)
        return None

    def __getattr__(self, name):
        # Anything the firing path touches past the log line is a no-op.
        return lambda *a, **k: None


def _kph3_cfg():
    return DtGuardConfig(threshold_sec=1.25, min_spots=2, cycles=2)


def test_rogue_transmitter_no_longer_fires_the_guard():
    rec = _Rec(_kph3_cfg())
    # 01:50 and 01:54Z on KPH3, as recorded
    rec._on_cycle_dt("kiwisdr:Kiwi72", 3.38, 2, dts=[-0.10, 6.85])
    rec._on_cycle_dt("kiwisdr:Kiwi72", 3.25, 2, dts=[-0.06, 6.55])
    assert rec.fired == []
    assert rec._dt_guard_strikes["kiwisdr:Kiwi72"] == 0


def test_real_drift_still_fires_through_a_rogue_cycle():
    rec = _Rec(_kph3_cfg())
    rec._on_cycle_dt("kiwisdr:Kiwi72", -1.30, 2, dts=[-1.28, -1.32])
    # a WB6KAL cycle in between: no evidence, must not clear the strike
    rec._on_cycle_dt("kiwisdr:Kiwi72", 2.29, 2, dts=[-1.80, 6.40])
    rec._on_cycle_dt("kiwisdr:Kiwi72", -1.34, 3, dts=[-1.30, -1.38, 6.6])
    assert len(rec.fired) == 1
    assert abs(rec.fired[0] - (-1.30)) < 1e-9


def test_quiet_cycle_with_a_standing_strike_logs_without_error(caplog):
    rec = _Rec(_kph3_cfg())
    rec._on_cycle_dt("kiwisdr:Kiwi72", -1.6, 2, dts=[-1.6, -1.6])
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        # n below min_spots, strike still standing: used to format None
        rec._on_cycle_dt("kiwisdr:Kiwi72", None, 0, dts=[])
        rec._on_cycle_dt("kiwisdr:Kiwi72", -1.6, 1, dts=[-1.6])
    assert rec._dt_guard_strikes["kiwisdr:Kiwi72"] == 1
    assert not any("strike" in r.getMessage() for r in caplog.records)


def test_hook_without_dts_uses_the_average():
    rec = _Rec(_kph3_cfg())
    rec._on_cycle_dt("rx", -1.9, 10)
    rec._on_cycle_dt("rx", -1.8, 10)
    assert len(rec.fired) == 1
