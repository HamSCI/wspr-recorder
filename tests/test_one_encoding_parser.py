"""Encoding names go through ka9q.parse_encoding, the one parser.

Private copies disagreed about "s16" and about unknown names, and a client
that guesses wrong reads floats as shorts.
"""
import re
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "wspr_recorder"


def test_no_private_table_of_encoding_names():
    copies = [str(p.relative_to(SOURCE)) for p in SOURCE.rglob("*.py")
              if re.search(r"""['"]s16[bl]e['"]\s*:""", p.read_text(), re.I)]
    assert not copies, f"use ka9q.parse_encoding instead: {copies}"


def test_an_unknown_name_warns_and_asks_for_f32(caplog):
    from wspr_recorder.receiver_manager import _resolve_encoding
    assert _resolve_encoding("s16") == 2      # radiod's reading; was F32
    assert _resolve_encoding("flaot") == 4
    assert "flaot" in caplog.text
