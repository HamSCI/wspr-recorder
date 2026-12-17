"""A radiod that ran for hours restarts and the recorder keeps running.

KJ6MKI 2026-12-16: the new radiod counts samples from zero, so its first
clock pair, read against a sample of the old count, gives a time 4 h 13 m
ahead (the old radiod's uptime).  psk-recorder stamped 218 spots with it and
wspr-recorder's 160 m band correlated to 23:48:00 at 19:34.
"""
import time
from types import SimpleNamespace

import numpy as np
import pytest
from ka9q.discovery import ChannelInfo

from wspr_recorder.band_recorder import BandRecorder
from wspr_recorder.decode_mode import DecodeMode
from wspr_recorder.sync_strategy import RtpSyncStrategy

RATE = 1200
UPTIMES = [4 * 3600 + 13 * 60, 600]


class _NoAuthority:
    def read(self):
        return None


def _gps_ns(utc):
    return int((utc - 315964800 + 18) * 1e9)


class _Station:
    """One band, fed by a radiod that has run for uptime_s, up to now."""

    def __init__(self, uptime_s):
        self.now = time.time()
        self.ci = ChannelInfo(ssrc=1, preset="usb", sample_rate=RATE, frequency=1.8366e6,
                              snr=0.0, multicast_address="239.1.2.3", port=5004)
        self.ci.update_anchor(_gps_ns(self.now), uptime_s * RATE)
        self.got = []
        self.rec = BandRecorder(ssrc=1, frequency_hz=1836600, band_name="160",
                                sample_rate=RATE, decode_modes=[DecodeMode.W2],
                                on_period_complete=self.got.append,
                                sync_strategy=RtpSyncStrategy(RATE, _NoAuthority(), self.ci))

    def feed(self, first_rtp, seconds, **kw):
        for i in range(seconds):
            self.rec.on_samples(np.ones(RATE, dtype=np.float32), SimpleNamespace(
                first_rtp_timestamp=first_rtp, total_samples_delivered=(i + 1) * RATE,
                batch_gaps=[], **kw))
            kw = {}

    def restart(self):
        """The new radiod's first pair arrives, 1 s into its count."""
        self.ci.update_anchor(_gps_ns(self.now), RATE)

    def future(self):
        return [str(r.start_wallclock) for r in self.got
                if r.start_wallclock.timestamp() + 120 > time.time() + 5]


@pytest.mark.parametrize("uptime_s", UPTIMES)
def test_a_running_band_never_emits_a_cycle_later_than_now(uptime_s):
    s = _Station(uptime_s)
    s.feed((uptime_s - 400) * RATE, 400)
    assert s.got and not s.future()
    n = len(s.got)
    s.restart()
    s.feed(uptime_s * RATE, 3)                  # the old stream's last seconds
    assert s.future() == []
    assert len(s.got) == n
    assert s.rec.periods_refused == 1
    # The new stream: the band re-syncs to the right minute.
    s.feed(RATE, 62, epoch_start=True, epoch_reason="rtp_backward")
    assert s.rec._first_wallclock.timestamp() - s.now < 62


@pytest.mark.parametrize("uptime_s", UPTIMES)
def test_an_old_sample_read_with_the_new_pair_is_not_emitted(uptime_s):
    s = _Station(uptime_s)
    s.restart()
    s.feed((uptime_s - 400) * RATE, 400)
    assert s.future() == []


def test_the_guard_can_be_turned_off(monkeypatch):
    monkeypatch.setenv("WSPR_WALLCLOCK_GUARD_SEC", "0")
    s = _Station(UPTIMES[0])
    s.feed((UPTIMES[0] - 400) * RATE, 400)
    s.restart()
    s.feed(UPTIMES[0] * RATE, 3)
    assert s.future()
