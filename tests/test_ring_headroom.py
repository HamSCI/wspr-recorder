"""Ring headroom per band (Michael, 2026-12-24): only a band whose longest
period takes the deferred-slice path (host_slot.py) needs the 600 s that lets
a slice wait for a host-wide decode slot.  Every other band extracts its slice
at the boundary and keeps the original 120 s (the W2 that straddles an F5
boundary)."""
from wspr_recorder.band_recorder import BandRecorder, ring_capacity_seconds
from wspr_recorder.decode_mode import DecodeMode as M

W2, F2, F5, F15, F30, W15 = M.W2, M.F2, M.F5, M.F15, M.F30, M.W15


def test_bands_that_never_defer_keep_120_s():
    assert ring_capacity_seconds([W2]) == 240
    assert ring_capacity_seconds([W2, F2]) == 240
    assert ring_capacity_seconds([W2, F2, F5]) == 420


def test_bands_that_defer_keep_600_s():
    assert ring_capacity_seconds([W2, F2, F5, F15]) == 1500
    assert ring_capacity_seconds([W2, F2, F5, F15, F30]) == 2400
    assert ring_capacity_seconds([W2, W15]) == 1500


def test_the_override_moves_only_the_deferred_headroom(monkeypatch):
    monkeypatch.setenv("WSPR_RING_HEADROOM_SECONDS", "300")
    assert ring_capacity_seconds([W2, F30]) == 2100
    assert ring_capacity_seconds([W2]) == 240


def test_the_defer_threshold_decides_which_bands_defer(monkeypatch):
    monkeypatch.setenv("WSPR_DEFER_SLICE_MIN_PERIOD", "300")
    assert ring_capacity_seconds([W2, F5]) == 900
    assert ring_capacity_seconds([W2]) == 240


def test_a_w2_band_allocates_a_four_minute_ring():
    rec = BandRecorder(ssrc=1, frequency_hz=14095600, band_name="20",
                       sample_rate=12000, decode_modes=[W2],
                       on_period_complete=lambda r: None)
    assert rec._ring.capacity_minutes == 4
