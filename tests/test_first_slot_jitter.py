"""The first slot after a sync is not lost to millisecond anchor jitter.

WB7ABP 2026-12-08, the fresh wspr-recorder started 01:45:00: all 17 bands
synced at 01:46:00, but only 80eu and 30 emitted the 01:46 W2 period.  The
first harvest picks ``ceil(anchor_utc_now / period) * period``; radiod's
live mapping put each band's anchor sample within a few ms of 01:46:00
(the ANCHOR PAIR AUDIT showed +-3 ms), and a band whose anchor read even
1 ms AFTER the minute rounded up to 01:48 and silently skipped 01:46.
"""

from datetime import datetime, timezone

import pytest

from wspr_recorder.band_recorder import BandRecorder
from wspr_recorder.decode_mode import DecodeMode
from tests.test_band_recorder_ring import _SyncWithCI, feed_ramp

RATE = 1200
ANCHOR = datetime(2026, 4, 8, 0, 2, 0, tzinfo=timezone.utc)   # an even minute


def _first_w2(monkeypatch, anchor_offset_s, minutes=3):
    import ka9q
    frozen = ANCHOR.timestamp()

    def fake(rtp, ci, wallclock_hint_sec=None):
        return frozen + anchor_offset_s + (int(rtp) & 0xFFFFFFFF) / RATE
    monkeypatch.setattr(ka9q, "rtp_to_utc", fake)
    got = []
    rec = BandRecorder(ssrc=1, frequency_hz=14095600, band_name="20",
                       sample_rate=RATE, decode_modes=[DecodeMode.W2],
                       on_period_complete=got.append,
                       sync_strategy=_SyncWithCI(sample_rate=RATE,
                                                 minute_wallclock=ANCHOR))
    feed_ramp(rec, minutes, RATE)
    w2 = [r for r in got if DecodeMode.W2 in r.modes]
    assert w2, "no W2 period at all"
    return w2[0]


@pytest.mark.parametrize("offset_s", [-0.003, 0.0, 0.001, 0.003, 0.2])
def test_first_even_minute_is_harvested(monkeypatch, offset_s):
    first = _first_w2(monkeypatch, offset_s)
    assert first.start_wallclock == ANCHOR


def test_an_anchor_well_past_the_minute_still_skips_it(monkeypatch):
    # 10 s late: the slot's first 10 s were never recorded; skip it.
    first = _first_w2(monkeypatch, 10.0, minutes=5)
    assert first.start_wallclock > ANCHOR
