"""WSPR-15 (W15): wsprd -m on the 900 s slice F15 already records.

G3ZIL asked for it on 2200 m (sigmond#118).  wsprd decodes it, as it does
WSPR-2, but a band's W2 and W15 decodes come due together at :00/:15/:30/:45
and run at once, so W15 keeps its own work directory: two wsprd runs
appending to one ALL_WSPR.TXT would each read the other's spots as new.
"""

import subprocess
from pathlib import Path

import pytest

from wspr_recorder import decoder as decoder_mod
from wspr_recorder.callsign_db import CallsignDB
from wspr_recorder.decode_mode import (
    DECODE_MODE_PERIODS, DECODE_MODE_PKT_MODES, VALID_MODE_STRINGS,
    DecodeMode, group_modes_by_period)
from wspr_recorder.decoder import DecoderRunner, LONG_DECODE_TIMEOUT_S

# One ALL_WSPR.TXT line as wsprd writes it (the format test_fine_freq uses).
LINE = ("%6s %4s %3.0f %5.2f %11.7f  %-22s %2d %5.2f %2d %2d %4d %2d %3d %5u %5d\n"
        % ("261206", "0615", -28, 1.20, 0.1375123, "G3ZIL IO90 30",
           0, 0.45, 1, 1, 0, 1, 12, 81, 3))


def test_w15_is_a_mode_of_its_own():
    assert "W15" in VALID_MODE_STRINGS
    assert DECODE_MODE_PERIODS[DecodeMode.W15] == 900
    assert DECODE_MODE_PKT_MODES[DecodeMode.W15] == 15     # wsprdaemon's WSPR-15


def test_w15_and_f15_share_one_wav():
    assert group_modes_by_period([DecodeMode.F15, DecodeMode.W15]) == {
        900: [DecodeMode.F15, DecodeMode.W15]}


@pytest.fixture
def runs(monkeypatch, tmp_path):
    """Fake wsprd: record each run, append LINE to ALL_WSPR.TXT in its cwd."""
    seen = []

    def fake_run(cmd, *a, **kw):
        if len(cmd) <= 2:                       # an option probe
            return subprocess.CompletedProcess(cmd, 1, "", "")
        seen.append((list(cmd), kw))
        with open(Path(kw["cwd"]) / "ALL_WSPR.TXT", "a") as f:
            f.write(LINE)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    decoder_mod._FINE_FREQ_CACHE.clear()
    monkeypatch.setattr(decoder_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(DecoderRunner, "_check_input", lambda *a: None)
    yield seen
    decoder_mod._FINE_FREQ_CACHE.clear()


def _runner(tmp_path, spread=None):
    return DecoderRunner(band_name="2200", frequency_hz=136_000,
                         work_dir=tmp_path / ".phase2", callsign_db=CallsignDB(),
                         wsprd_path="wsprd", wsprd_spread_path=spread)


def test_w15_runs_wsprd_minus_m_without_the_noise_file(runs, tmp_path):
    _runner(tmp_path).decode_mode(DecodeMode.W15, tmp_path / "261206_0615.wav")
    (cmd, kw), = runs
    assert cmd[0] == "wsprd" and "-m" in cmd
    # -c writes the .c2 the W2 noise reading looks for; W15 must not.
    assert "-c" not in cmd
    assert kw["timeout"] >= LONG_DECODE_TIMEOUT_S        # 8x the audio of W2


def test_w15_spots_carry_code_15(runs, tmp_path):
    spots = _runner(tmp_path).decode_mode(DecodeMode.W15,
                                          tmp_path / "261206_0615.wav")
    assert [(s.call, s.pkt_mode) for s in spots] == [("G3ZIL", 15)]


def test_w15_decodes_in_its_own_directory(runs, tmp_path):
    r = _runner(tmp_path)
    r.decode_mode(DecodeMode.W15, tmp_path / "261206_0615.wav")
    (_, kw), = runs
    assert Path(kw["cwd"]) != r.work_dir
    assert not (r.work_dir / "ALL_WSPR.TXT").exists()


def test_w2_spots_stay_w2_after_a_w15_decode(runs, tmp_path):
    r = _runner(tmp_path)
    r.decode_mode(DecodeMode.W15, tmp_path / "261206_0615.wav")
    w2 = r.decode_mode(DecodeMode.W2, tmp_path / "261206_0628.wav")
    assert [s.pkt_mode for s in w2] == [2]


def test_w15_runs_the_spreading_pass_too(runs, tmp_path):
    _runner(tmp_path, spread="wsprd.spread").decode_mode(
        DecodeMode.W15, tmp_path / "261206_0615.wav")
    assert [c[0] for c, _ in runs] == ["wsprd", "wsprd.spread"]
    assert all("-m" in c for c, _ in runs)


def test_w15_health_is_filed_as_w15(runs, tmp_path, monkeypatch):
    filed = []
    monkeypatch.setattr(decoder_mod.HEALTH, "record",
                        lambda **kw: filed.append((kw["mode"], kw["period_s"])))
    _runner(tmp_path).decode_mode(DecodeMode.W15, tmp_path / "261206_0615.wav")
    assert filed == [("W15", 900)]


def test_decode_cycle_sends_w15_to_wsprd_not_jt9(runs, tmp_path):
    _runner(tmp_path).decode_cycle(tmp_path / "261206_0615.wav", [DecodeMode.W15])
    assert [c[0] for c, _ in runs] == ["wsprd"]
