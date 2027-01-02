"""KiwiSourceManager band schedule: fake channels, fake time."""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import numpy as np
import pytest

from wspr_recorder.config import SourceConfig
from wspr_recorder.kiwi_schedule import parse_schedule
from wspr_recorder.kiwi_source import HANDOVER_LEAD_S, KiwiSourceManager
from wspr_recorder.receiver_manager import ChannelSink

F20, F30, F40, F630 = 14095600, 10138700, 7038600, 474200
HOST = "10.22.23.70"
DAY = dt.datetime(2027, 1, 2, tzinfo=dt.timezone.utc)


def at(h, m, s=0):
    return (DAY + dt.timedelta(hours=h, minutes=m, seconds=s)).timestamp()


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class FakeChannel:
    def __init__(self, rig, host, port, freq_hz, *, password, user,
                 on_audio, on_state):
        self.rig, self.freq_hz = rig, freq_hz
        self.on_audio, self.on_state = on_audio, on_state
        self.sample_rate = 12000.0
        self.stopped = False
        self.retunes = []

    def start(self):
        b = self.rig.behaviour.get(self.freq_hz, "connect")
        if b == "refuse":
            self.on_state("refused", "too_busy=1")
        else:
            self.on_state("connected", "sample_rate=12000.0")

    def stop(self):
        self.stopped = True

    def retune(self, freq_hz):
        if self.rig.behaviour.get("retune") == "fail":
            return False
        self.retunes.append(freq_hz)
        self.freq_hz = freq_hz
        return True

    def rebind(self, *, on_audio, on_state):
        self.on_audio, self.on_state = on_audio, on_state


class Rig:
    def __init__(self, entries, start, bands=None, behaviour=None):
        bands = bands or {F20: ["W2"], F30: ["W2"], F40: ["W2"], F630: ["W2"]}
        self.behaviour = dict(behaviour or {})
        self.clock = Clock(start)
        self.channels = []
        self.received = {}
        self.pads = []
        self.modes = []          # (freq, [mode values], from_epoch)
        self.restored = []
        self.producible = []     # (band, producible, from_epoch)
        sched, errs = parse_schedule(entries, timezone="UTC")
        assert not errs, errs
        cfg = SimpleNamespace(
            frequencies=list(bands),
            bands=[SimpleNamespace(frequency=f, modes=m) for f, m in bands.items()])
        src = SourceConfig(key=f"kiwisdr:{HOST}:8073", status_address="",
                           kind="kiwisdr", host=HOST, http_port=8073,
                           channels=8, schedule=sched)
        self.mgr = KiwiSourceManager(
            cfg, self.sink, src, self.on_producible, clock=self.clock,
            channel_factory=self.make_channel, start_supervisor=False)

    def make_channel(self, *a, **kw):
        ch = FakeChannel(self, *a, **kw)
        self.channels.append(ch)
        ch.opened_at = self.clock.t
        return ch

    def sink(self, ssrc, state):
        self.received[ssrc] = []
        return ChannelSink(
            on_samples=lambda s, q: self.received[ssrc].append(len(s)),
            on_stream_restored=lambda info: self.restored.append(ssrc),
            pad_to_minute_end=lambda: (self.pads.append((ssrc, self.clock.t)), 360)[1],
            set_modes=lambda modes, t: self.modes.append(
                (ssrc, [m.value for m in modes], t)))

    def on_producible(self, key, band, producible, from_epoch=None):
        self.producible.append((band, producible, from_epoch))

    def opened(self, freq):
        return [c for c in self.channels if c.freq_hz == freq or freq in c.retunes]

    def starts(self):
        return len(self.channels)

    def run_until(self, t, audio=True):
        while self.clock.t < t:
            self.clock.t += 1.0
            if audio:
                for ch in self.channels:
                    if not ch.stopped:
                        ch.on_audio(np.zeros(12000, np.float32), self.clock.t)
            self.mgr.tick()

    def status(self, freq):
        return self.mgr._bands[freq].status


DAYNIGHT = [{"at": "00:00", "bands": ["20", "30"]},
            {"at": "12:00", "bands": ["630", "30"]}]


def test_connect_opens_only_the_active_entry():
    rig = Rig(DAYNIGHT, at(11, 50, 20))
    assert rig.mgr.connect()
    assert sorted(c.freq_hz for c in rig.channels) == [F30, F20]
    assert rig.status(F630) == "idle" and rig.status(F40) == "idle"
    assert ("630", False, None) in rig.producible
    st = rig.mgr.get_status()
    assert st["channels_wanted"] == 2
    assert st["schedule"]["active"] == ["20", "30"]
    assert st["schedule"]["next_change_at"] == "2027-01-02T12:00Z"


def test_change_retunes_the_leaving_band_and_leaves_the_staying_one_alone():
    rig = Rig(DAYNIGHT, at(11, 58, 0))
    rig.mgr.connect()
    rig.mgr.start_streams()
    ch20 = [c for c in rig.channels if c.freq_hz == F20][0]
    ch30 = [c for c in rig.channels if c.freq_hz == F30][0]
    rig.run_until(at(11, 59, 57) - 1)
    assert ch20.retunes == []
    rig.run_until(at(11, 59, 57))
    assert ch20.retunes == [F630] and ch30.retunes == []
    assert rig.starts() == 2                     # no new connection
    assert rig.status(F630) == "connected" and rig.status(F20) == "idle"
    assert (F630, ["W2"], at(12, 0)) in rig.modes
    rig.run_until(at(12, 0, 2))
    # 630 got audio before the boundary and produces from it.
    assert rig.received[F630]
    assert ("630", True, at(12, 0)) in rig.producible
    # 20 stopped at 11:59:57, padded once the boundary passed, and stops
    # counting for cycles from 12:00 on.
    assert [p for p in rig.pads if p[0] == F20] == [(F20, at(12, 0))]
    assert ("20", False, at(12, 0)) in rig.producible
    assert not ch30.stopped and ch30.retunes == []
    assert rig.mgr.get_status()["schedule"]["active"] == ["630", "30"]


def test_a_stopping_long_mode_delays_the_change_to_its_window_end():
    entries = [{"at": "00:00", "bands": ["630,W2:F15", "20"]},
               {"at": "07:50", "bands": ["20", "30"]}]
    rig = Rig(entries, at(7, 49, 30))
    rig.mgr.connect()
    rig.mgr.start_streams()
    rig.run_until(at(7, 51))
    assert rig.mgr._pending["boundary"] == at(8, 0)
    ch630 = [c for c in rig.channels if c.freq_hz == F630][0]
    rig.run_until(at(7, 59, 56))
    assert ch630.retunes == []
    rig.run_until(at(8, 0, 1))
    assert ch630.retunes == [F30]


def test_extra_arriving_band_gets_a_new_connection_before_the_boundary():
    entries = [{"at": "00:00", "bands": ["20"]},
               {"at": "12:00", "bands": ["630", "40", "20"]}]
    rig = Rig(entries, at(11, 58))
    rig.mgr.connect()
    rig.mgr.start_streams()
    rig.run_until(at(12, 0, 1))
    new = [c for c in rig.channels if c.opened_at > at(11, 58)]
    # No band leaves, so no donor: both arriving bands open, 10 s early.
    assert sorted(c.freq_hz for c in new) == sorted([F40, F630])
    assert all(at(11, 59, 50) <= c.opened_at < at(11, 59, 57) for c in new)


def test_the_highest_priority_arriving_band_gets_the_retune():
    entries = [{"at": "00:00", "bands": ["20", "30"]},
               {"at": "12:00", "bands": ["630", "40", "30"]}]
    rig = Rig(entries, at(11, 58))
    rig.mgr.connect()
    rig.mgr.start_streams()
    rig.run_until(at(12, 0, 1))
    ch20 = [c for c in rig.channels if c.freq_hz == F630 and c.retunes][0]
    assert ch20.retunes == [F630]
    assert [c.freq_hz for c in rig.channels if c.opened_at > at(11, 58)] == [F40]


def test_extra_leaving_band_is_closed_and_padded_at_the_boundary():
    entries = [{"at": "00:00", "bands": ["20", "30", "40"]},
               {"at": "12:00", "bands": ["30"]}]
    rig = Rig(entries, at(11, 58))
    rig.mgr.connect()
    rig.mgr.start_streams()
    ch20 = [c for c in rig.channels if c.freq_hz == F20][0]
    ch40 = [c for c in rig.channels if c.freq_hz == F40][0]
    rig.run_until(at(11, 59, 59))
    assert not ch20.stopped and not ch40.stopped
    rig.run_until(at(12, 0, 1))
    assert ch20.stopped and ch40.stopped
    assert sorted(p[0] for p in rig.pads) == [F40, F20]
    assert rig.mgr.get_status()["channels_wanted"] == 1


def test_an_empty_window_opens_nothing_and_is_healthy():
    entries = [{"at": "00:00", "bands": []}, {"at": "12:00", "bands": ["630"]}]
    rig = Rig(entries, at(11, 58))
    assert rig.mgr.connect() is True
    assert rig.channels == []
    assert rig.mgr.check_health() is True
    rig.mgr.start_streams()
    rig.run_until(at(12, 0, 2))
    assert [c.freq_hz for c in rig.channels] == [F630]


def test_modes_only_change_keeps_the_channel():
    entries = [{"at": "00:00", "bands": ["630,W2"]},
               {"at": "12:00", "bands": ["630,W2:F5"]}]
    rig = Rig(entries, at(11, 58))
    rig.mgr.connect()
    rig.mgr.start_streams()
    rig.run_until(at(12, 0, 2))
    assert rig.starts() == 1 and rig.channels[0].retunes == []
    assert (F630, ["W2", "F5"], at(12, 0)) in rig.modes
    assert rig.pads == []


def test_a_band_coming_back_has_its_recorder_reset():
    entries = [{"at": "00:00", "bands": ["20"]},
               {"at": "12:00", "bands": ["630"]},
               {"at": "12:10", "bands": ["20"]}]
    rig = Rig(entries, at(11, 58))
    rig.mgr.connect()
    rig.mgr.start_streams()
    rig.run_until(at(12, 10, 2))
    assert rig.restored == [F20]               # 630 was never fed before
    ch = rig.channels[0]
    assert ch.retunes == [F630, F20] and rig.starts() == 1


def test_failed_retune_opens_a_new_channel():
    rig = Rig(DAYNIGHT, at(11, 58), behaviour={"retune": "fail"})
    rig.mgr.connect()
    rig.mgr.start_streams()
    rig.run_until(at(12, 0, 2))
    assert [c.freq_hz for c in rig.channels if c.opened_at > at(11, 58)] == [F630]
    assert rig.status(F630) == "connected"


def test_a_waiting_higher_priority_band_takes_the_lowest_band_channel():
    entries = [{"at": "00:00", "bands": ["20", "30"]}]
    rig = Rig(entries, at(11, 50, 20))
    rig.mgr.connect()
    rig.mgr.start_streams()
    ch20 = [c for c in rig.channels if c.freq_hz == F20][0]
    ch30 = [c for c in rig.channels if c.freq_hz == F30][0]
    rig.behaviour[F20] = "refuse"
    ch20.on_state("dropped", "closed")           # a web listener takes it
    rig.run_until(at(11, 51, 56))
    assert rig.status(F20) == "refused"          # the 11:52 retry was refused
    assert ch30.retunes == []
    rig.run_until(at(11, 51, 58))
    # At 11:51:57 (3 s before 11:52) 30 hands its channel to 20.
    assert ch30.retunes == [F20]
    assert rig.status(F20) == "connected"
    assert rig.status(F30) == "refused"
    assert ("30", False, at(11, 52)) in rig.producible
    assert rig.mgr._bands[F30].retry_cycle == int(at(11, 52) // 120) + 1
    # 30 retries for the 11:54 cycle on a new connection.
    rig.run_until(at(11, 53, 55))
    assert rig.status(F30) == "connected"


def test_a_leaving_band_is_not_retried_before_the_change():
    rig = Rig(DAYNIGHT, at(11, 59, 0))
    rig.mgr.connect()
    rig.mgr.start_streams()
    ch20 = [c for c in rig.channels if c.freq_hz == F20][0]
    rig.run_until(at(11, 59, 30))
    ch20.on_state("dropped", "closed")           # due again for 12:00 ...
    rig.run_until(at(12, 0, 2))
    new = [c for c in rig.channels if c.opened_at > at(11, 59, 0)]
    # ... but 20 leaves at 12:00: no retry.  With no donor, 630 opens its
    # own channel.
    assert [(c.freq_hz, c.retunes) for c in new] == [(F630, [])]
    assert rig.status(F20) == "idle"


def test_without_a_schedule_nothing_changes():
    cfg = SimpleNamespace(frequencies=[F20, F30])
    src = SourceConfig(key="k", status_address="", kind="kiwisdr", host=HOST,
                       http_port=8073, channels=8)
    chans = []
    mgr = KiwiSourceManager(
        cfg, lambda ssrc, st: ChannelSink(on_samples=lambda s, q: None), src,
        clock=Clock(at(11, 58)), start_supervisor=False,
        channel_factory=lambda *a, **kw: (chans.append(FakeChannel(
            SimpleNamespace(behaviour={}), *a, **kw)), chans[-1])[1])
    assert mgr.connect()
    assert len(chans) == 2
    assert mgr.get_status()["schedule"] is None
    mgr.shutdown()
