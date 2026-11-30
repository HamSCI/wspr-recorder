"""A stream break re-syncs the band recorder at the next clean minute.

ka9q-python's stream-break contract (3.31): a delivery that does not continue
the last one opens a new epoch (``epoch_start``, ``epoch_reason``).  Before,
and on 3.30, the same break shows only as a STREAM_INTERRUPTION gap in
``batch_gaps``.  wspr-recorder ignored both: after a break with no drop the
ring ran short by the missing span, and every later slot landed that much
late (client audit 2026-11-29, 2.2 item 4).  Now either signal resets the
recorder, which syncs again at the next clean minute.
"""

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import List, Optional

import numpy as np

from wspr_recorder.band_recorder import BandRecorder
from wspr_recorder.decode_mode import DecodeMode
from tests.test_band_recorder_ring import FakeSync, feed_minutes


@dataclass
class Gap:
    duration_samples: int = 0
    source: object = None


@dataclass
class Quality:
    first_rtp_timestamp: int = 0
    total_samples_delivered: int = 0
    batch_gaps: List[Gap] = field(default_factory=list)
    epoch: int = 1
    epoch_reason: str = "start"
    epoch_start: bool = False
    measured_gap_samples: Optional[int] = None


def _source(value):
    return SimpleNamespace(value=value)


class CountingSync(FakeSync):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.resets = 0

    def reset(self):
        self.resets += 1
        super().reset()


def _recorder():
    sync = CountingSync(sample_rate=1200)
    rec = BandRecorder(
        ssrc=1, frequency_hz=14095600, band_name="20",
        sample_rate=1200, decode_modes=[DecodeMode.W2],
        on_period_complete=lambda r: None,
        sync_strategy=sync,
    )
    return rec, sync


def _one_delivery(rec, quality, n=240):
    rec.on_samples(np.full(n, 0.01, dtype=np.float32), quality)


def test_a_new_epoch_resets_and_syncs_again():
    # mutation check: drop the epoch test, and the recorder keeps its sync
    rec, sync = _recorder()
    total = feed_minutes(rec, 1, 1200)
    assert rec._synced
    _one_delivery(rec, Quality(total_samples_delivered=total + 240, epoch=2,
                               epoch_reason="sequence_restart", epoch_start=True))
    assert sync.resets == 1
    assert rec.stats.stream_breaks == 1
    # The same delivery starts the new sync (FakeSync syncs on the first one).
    assert rec._synced


def test_the_first_epoch_is_no_break():
    rec, sync = _recorder()
    _one_delivery(rec, Quality(total_samples_delivered=240, epoch_start=True))
    feed_minutes(rec, 1, 1200, total_delivered_start=240)
    assert sync.resets == 0
    assert rec.stats.stream_breaks == 0


def test_a_continuing_delivery_is_no_break():
    rec, sync = _recorder()
    total = feed_minutes(rec, 1, 1200)
    _one_delivery(rec, Quality(total_samples_delivered=total + 240, epoch=3,
                               epoch_reason="gap_too_long", epoch_start=False))
    assert sync.resets == 0


def test_a_stream_interruption_gap_resets_on_ka9q_python_3_30():
    # 3.30 carries no epoch fields; the break shows as the gap alone.
    rec, sync = _recorder()
    total = feed_minutes(rec, 1, 1200)
    q = SimpleNamespace(first_rtp_timestamp=0, total_samples_delivered=total + 240,
                        batch_gaps=[Gap(0, _source("stream_interruption"))])
    _one_delivery(rec, q)
    assert sync.resets == 1
    assert rec.stats.stream_breaks == 1


def test_a_filled_loss_is_no_break():
    rec, sync = _recorder()
    total = feed_minutes(rec, 1, 1200)
    _one_delivery(rec, Quality(total_samples_delivered=total + 240,
                               batch_gaps=[Gap(120, _source("network_loss"))]))
    assert sync.resets == 0
    assert rec.stats.gaps_detected == 1


def test_a_break_before_sync_resets_nothing():
    # A restore already reset the recorder (on_stream_restored); the new
    # line's first delivery opens channel_recreated and needs no second reset.
    rec, sync = _recorder()
    _one_delivery(rec, Quality(total_samples_delivered=240, epoch=2,
                               epoch_reason="channel_recreated", epoch_start=True))
    assert sync.resets == 0
    assert rec.stats.stream_breaks == 0
