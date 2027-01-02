"""The pieces a band-schedule change is built from: KiwiChannel.retune /
rebind, and BandRecorder.pad_to_minute_end for the band retuned away."""

from datetime import datetime, timezone

import numpy as np

from wspr_recorder.band_recorder import BandRecorder
from wspr_recorder.decode_mode import DecodeMode
from wspr_recorder.receiver_manager import ChannelSink

from tests.test_band_recorder_ring import FakeSync, MockQuality, feed_minutes
from tests.test_kiwi_channel import (FakeWS, Recorder, _channel,
                                     _server_messages, _snd_frames, _replay)

RATE = 1200
SPM = RATE * 60


def _recorder(results):
    return BandRecorder(
        ssrc=1, frequency_hz=474200, band_name="630", sample_rate=RATE,
        decode_modes=[DecodeMode.W2],
        on_period_complete=results.append,
        sync_strategy=FakeSync(sample_rate=RATE, minute_wallclock=datetime(
            2026, 4, 8, 0, 2, 0, tzinfo=timezone.utc)))


def _feed(rec, n, start_total):
    total = start_total + n
    rec.on_samples(np.full(n, 0.25, np.float32),
                   MockQuality(first_rtp_timestamp=0,
                               total_samples_delivered=total))
    return total


# ---- BandRecorder.pad_to_minute_end -----------------------------------------

def test_pad_completes_the_cycle_with_a_gap():
    results = []
    rec = _recorder(results)
    total = feed_minutes(rec, 1, RATE, value=0.25)
    _feed(rec, SPM - 3 * RATE, total)            # stream stops 3 s early
    assert results == []
    assert rec.pad_to_minute_end() == 3 * RATE
    assert len(results) == 1
    req = results[0]
    assert req.period_seconds == 120 and len(req.samples) == 2 * SPM
    assert np.all(req.samples[-3 * RATE:] == 0)
    assert np.all(req.samples[:-3 * RATE] == np.float32(0.25))
    assert rec.stats.gaps_detected == 1
    assert rec.stats.gaps_filled_samples == 3 * RATE


def test_pad_does_nothing_unsynced_or_on_a_complete_minute():
    results = []
    rec = _recorder(results)
    assert rec.pad_to_minute_end() == 0
    feed_minutes(rec, 2, RATE)
    n = len(results)
    assert rec.pad_to_minute_end() == 0
    assert len(results) == n


def test_sink_default_pad_is_a_no_op():
    assert ChannelSink(on_samples=lambda s, q: None).pad_to_minute_end() == 0


# ---- KiwiChannel.retune / rebind ------------------------------------------------

def test_retune_before_configuration_is_refused():
    rec, ws = Recorder(), FakeWS()
    ch = _channel(rec)
    ch._handle_open(ws)
    assert ch.retune(474_200) is False
    assert ch.freq_hz == 14_095_600


def test_retune_sends_the_tune_line_and_keeps_the_connection():
    rec, ws = Recorder(), FakeWS()
    ch = _channel(rec)
    _replay(ch, ws, _server_messages())
    tune = [t for t in ws.sent if t.startswith("SET mod=usb")]
    assert tune == ["SET mod=usb low_cut=1340 high_cut=1660 freq=14095.600"]
    assert ch.retune(474_200) is True
    assert ws.sent[-1] == "SET mod=usb low_cut=1340 high_cut=1660 freq=474.200"
    assert ch.freq_hz == 474_200
    assert not ws.closed


def test_retune_after_the_channel_ended_is_refused():
    rec, ws = Recorder(), FakeWS()
    ch = _channel(rec)
    _replay(ch, ws, _server_messages())
    ch._finish(ws, "dropped", "test")
    assert ch.retune(474_200) is False


def test_rebind_sends_later_frames_to_the_new_callbacks():
    old, new, ws = Recorder(), Recorder(), FakeWS()
    ch = _channel(old)
    frames = _snd_frames()
    _replay(ch, ws, _server_messages(), frames[:2])
    ch.rebind(on_audio=new.on_audio, on_state=new.on_state)
    for f in frames[2:5]:
        ch._handle_message(ws, f)
    assert len(old.audio) == 2 and len(new.audio) == 3
    ch._finish(ws, "dropped", "test")
    assert new.states == [("dropped", "test")]
