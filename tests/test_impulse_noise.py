"""Impulse-noise alert: the measurement and the per-band alert state."""
import logging

import numpy as np
import pytest

from wspr_recorder.impulse_noise import (
    ImpulseMonitor, ImpulseReading, measure_impulses, render_impulse_noise)

SR = 12000


def noise(seconds=120, level=1e-4, seed=1):
    return (np.random.default_rng(seed).normal(0, level, seconds * SR)
            .astype(np.float32))


def with_pulses(x, rate_hz, width, size):
    y = x.copy()
    for t in np.arange(0, len(x) / SR, 1 / rate_hz):
        i = int(t * SR)
        y[i:i + width] += size * np.where(np.arange(len(y[i:i + width])) % 2, -1, 1)
    return y


def test_plain_noise_has_nothing_to_gain():
    r = measure_impulses(noise(), SR)
    assert r.ratio == pytest.approx(1.48, abs=0.02)
    assert r.gain_db < 0.2 and r.mains_hz == 0


@pytest.mark.parametrize("rate", [100, 120])
def test_mains_pulses_are_found_and_the_gain_is_right(rate):
    clean = noise()
    r = measure_impulses(with_pulses(clean, rate, 4, 2e-3), SR)
    assert r.ratio > 2 and r.mains_hz == rate
    # true gain: the pulses' power over the noise's, less what blanking costs
    duty = 4 * rate / SR
    true = 10 * np.log10(1 + duty * (2e-3 / 1e-4) ** 2) + 10 * np.log10(1 - duty)
    assert r.gain_db == pytest.approx(true, abs=0.5)


def test_pulses_at_another_rate_are_not_called_mains():
    r = measure_impulses(with_pulses(noise(), 87, 4, 2e-3), SR)
    assert r.ratio > 2 and r.mains_hz == 0


def test_steady_tone_and_single_crash_do_not_count():
    t = np.arange(120 * SR) / SR
    assert measure_impulses((np.sin(2 * np.pi * 1500 * t)).astype(np.float32), SR).ratio < 1.1
    x = noise()
    x[50 * SR: 52 * SR: 7] = 1.0
    assert measure_impulses(x, SR).gain_db < 0.2


def test_level_does_not_matter():
    x = with_pulses(noise(), 120, 4, 2e-3)
    assert measure_impulses(x, SR) == measure_impulses(x * 100, SR)


def test_gaps_and_short_audio():
    x = noise()
    x[: 46 * SR] = 0                            # a recording that started late
    assert measure_impulses(x, SR).ratio == pytest.approx(1.48, abs=0.02)
    x[: 80 * SR] = 0
    assert measure_impulses(x, SR) is None
    assert measure_impulses(np.zeros(120 * SR, np.float32), SR) is None
    assert measure_impulses(noise(30), SR) is None
    assert measure_impulses(None, SR) is None


BAD = ImpulseReading(4.2, 8.3, 9.4, 120)
GOOD = ImpulseReading(1.5, 0.1, 0.1)
NB_ALREADY_ON = ImpulseReading(2.1, 1.2, 1.0)


def test_alert_starts_at_ten_cycles_logs_once_and_clears(caplog):
    m = ImpulseMonitor(ratio=2, gain_db=2, enabled=True)
    with caplog.at_level(logging.INFO, "wspr_recorder.impulse_noise"):
        for _ in range(9):
            m.record("rx", "630", BAD)
        assert m.advisories() == []
        for _ in range(30):
            m.record("rx", "630", BAD)
        assert [r.levelname for r in caplog.records] == ["WARNING"]
        line, = m.advisories()
        assert "rx 630" in line and "about 8 dB" in line and "120 Hz" in line
        for _ in range(11):
            m.record("rx", "630", GOOD)
        assert m.advisories()                    # 4 of 15 still high
        m.record("rx", "630", GOOD)
        assert m.advisories() == []
    assert "cleared" in caplog.records[-1].getMessage()


def test_bands_and_sources_are_separate_and_both_thresholds_apply():
    m = ImpulseMonitor(ratio=2, gain_db=2, enabled=True)
    for _ in range(15):
        m.record("a", "630", BAD)
        m.record("b", "630", GOOD)
        m.record("a", "160", NB_ALREADY_ON)
    assert len(m.advisories()) == 1
    s = m.summary()
    assert {(b["source"], b["band"], b["alert"]) for b in s["bands"]} == {
        ("a", "630", True), ("b", "630", False), ("a", "160", False)}
    assert "ALERT since" in render_impulse_noise(s)


def test_disabled_and_empty():
    m = ImpulseMonitor(enabled=False)
    m.record("a", "630", BAD)
    assert m.summary()["bands"] == [] and "turned off" in render_impulse_noise(m.summary())
    assert "No cycles" in render_impulse_noise(ImpulseMonitor(enabled=True).summary())


def test_recorder_feeds_the_monitor_and_reports_it(tmp_path, monkeypatch, capsys):
    """The noise pass records a reading; IPC and wspr-ctl show it."""
    import struct
    import sys
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import wspr_recorder.__main__ as main_mod
    from wspr_recorder import wspr_ctl

    m = ImpulseMonitor(ratio=2, gain_db=2, enabled=True)
    monkeypatch.setattr(main_mod, "IMPULSES", m)
    body = with_pulses(noise(), 120, 4, 2e-3).tobytes()
    wav = tmp_path / "261216_0700.wav"
    wav.write_bytes(b"RIFF" + struct.pack("<I", 36 + len(body)) + b"WAVEfmt "
                    + struct.pack("<IHHIIHH", 16, 3, 1, SR, 4 * SR, 4, 32)
                    + b"data" + struct.pack("<I", len(body)) + body)
    me = MagicMock()
    me._read_cycle_overloads.return_value = 0
    me._noise_offset_db.return_value = 0.0
    req = SimpleNamespace(band_name="630", rx_source="radiod:test")
    for _ in range(10):
        main_mod.WsprRecorder._submit_noise_for_cycle(
            me, req, wav, tmp_path, radiod_id="test", cycle_key=("k",))
    assert me.cycle_batcher.add_noise.call_count == 10
    report = main_mod.WsprRecorder._ipc_impulse_noise(me, None)
    assert len(report["advisories"]) == 1

    async def fake_call(socket, method, params=None):
        assert method == "impulse_noise"
        return report
    monkeypatch.setattr(wspr_ctl, "call_method", fake_call)
    monkeypatch.setattr(sys, "argv", ["wspr-ctl", "impulse-noise"])
    assert wspr_ctl.main() == 0
    assert "630: impulse noise in 10 of the last 10 cycles" in capsys.readouterr().out
