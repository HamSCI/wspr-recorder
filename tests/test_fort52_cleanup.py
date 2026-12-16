"""jt9 --fst4w appends to fort.52 for every spot; it must not accumulate."""
from pathlib import Path

from wspr_recorder.callsign_db import CallsignDB
from wspr_recorder.decode_mode import DecodeMode
from wspr_recorder.decoder import DecoderRunner

FAKE_JT9 = """#!/bin/sh
case " $* " in *" --fst4w "*) ;; *) exit 0;; esac   # an option probe
echo run >> fort.52
echo run >> runs.txt
"""


def _runner(tmp_path: Path) -> DecoderRunner:
    jt9 = tmp_path / "jt9"
    jt9.write_text(FAKE_JT9)
    jt9.chmod(0o755)
    return DecoderRunner(
        band_name="40", frequency_hz=7038600, work_dir=tmp_path / "work",
        callsign_db=CallsignDB(tmp_path / "calls.db"), jt9_path=str(jt9))


def test_fort52_holds_only_the_last_run(tmp_path):
    r = _runner(tmp_path)
    (r.work_dir / "fort.52").write_text("old\n" * 1000)   # left by an old build
    (r.work_dir / "hashtable.txt").write_text("keep\n")
    (r.work_dir / "fst4_decodes.dat").write_text("keep\n")
    for _ in range(3):
        r._decode_fst4w(tmp_path / "x.wav", 120, DecodeMode.F2, None)
    assert (r.work_dir / "runs.txt").read_text() == "run\n" * 3
    assert (r.work_dir / "fort.52").read_text() == "run\n"
    assert (r.work_dir / "hashtable.txt").read_text() == "keep\n"
    assert (r.work_dir / "fst4_decodes.dat").read_text() == "keep\n"
