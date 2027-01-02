"""BandRecorder.set_modes: modes that change at an epoch (Kiwi band
schedule).  A slot is emitted for the modes in force at its start."""

from datetime import datetime, timezone

import pytest

from wspr_recorder.band_recorder import BandRecorder
from wspr_recorder.decode_mode import DecodeMode as M

from tests.test_band_recorder_ring import FakeSync, feed_minutes

RATE = 1200
T0 = datetime(2026, 4, 8, 0, 0, 0, tzinfo=timezone.utc)
E0 = T0.timestamp()


def _rec(results, modes, ring_modes=None):
    return BandRecorder(
        ssrc=1, frequency_hz=474200, band_name="630", sample_rate=RATE,
        decode_modes=modes, ring_modes=ring_modes,
        on_period_complete=results.append,
        sync_strategy=FakeSync(sample_rate=RATE, minute_wallclock=T0))


def _starts(results, period):
    return [int((r.start_wallclock.timestamp() - E0) // 60)
            for r in results if r.period_seconds == period]


def test_modes_start_and_stop_on_boundaries():
    results = []
    rec = _rec(results, [M.W2], ring_modes=[M.W2, M.F5])
    rec.set_modes([M.W2, M.F5], E0 + 10 * 60)
    rec.set_modes([M.F5], E0 + 20 * 60)
    feed_minutes(rec, 30, RATE)
    assert _starts(results, 120) == list(range(0, 20, 2))
    assert _starts(results, 300) == [10, 15, 20, 25]


def test_a_long_mode_starting_mid_window_waits_for_its_next_window():
    results = []
    rec = _rec(results, [M.W2], ring_modes=[M.W2, M.F15])
    rec.set_modes([M.W2, M.F15], E0 + 4 * 60)
    feed_minutes(rec, 30, RATE)
    assert _starts(results, 900) == [15]
    assert _starts(results, 120) == list(range(0, 30, 2))


def test_a_later_set_modes_replaces_the_plan_after_it():
    results = []
    rec = _rec(results, [M.W2], ring_modes=[M.W2, M.F5])
    rec.set_modes([M.F5], E0 + 20 * 60)
    rec.set_modes([M.W2, M.F5], E0 + 10 * 60)     # supersedes the 20-min entry
    feed_minutes(rec, 30, RATE)
    assert _starts(results, 120) == list(range(0, 30, 2))
    assert _starts(results, 300) == [10, 15, 20, 25]


def test_a_period_dropped_then_restored():
    results = []
    rec = _rec(results, [M.W2, M.F5], ring_modes=[M.W2, M.F5])
    rec.set_modes([M.W2], E0 + 10 * 60)
    rec.set_modes([M.W2, M.F5], E0 + 20 * 60)
    feed_minutes(rec, 30, RATE)
    assert _starts(results, 300) == [0, 5, 20, 25]
    assert _starts(results, 120) == list(range(0, 30, 2))


def test_modes_longer_than_the_ring_are_refused():
    rec = _rec([], [M.W2])
    with pytest.raises(ValueError):
        rec.set_modes([M.F30], E0)


def test_without_set_modes_nothing_changes():
    results = []
    rec = _rec(results, [M.W2, M.F5])
    feed_minutes(rec, 10, RATE)
    assert _starts(results, 120) == [0, 2, 4, 6, 8]
    assert _starts(results, 300) == [0, 5]
    assert rec.current_modes() == [M.W2, M.F5]
