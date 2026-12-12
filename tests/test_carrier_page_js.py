"""Run the carrier browser page's own JavaScript (under node, stub DOM,
the real /api/compare body) so a runtime error in it fails a test.

The other page tests only grep the HTML; a strict-mode ReferenceError in
loadCompare() (2026-11-26) left the page on "Loading ..." for good.
"""
from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from wspr_recorder import carrier_browser as cb

from tests.test_ww0wwv_compare import _json, _serve, archive  # noqa: F401

HARNESS = Path(__file__).parent / "js" / "run_page.js"
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def page_script() -> str:
    m = re.search(r"<script>(.*?)</script>", cb.PAGE, re.S)
    assert m, "no <script> in PAGE"
    return m.group(1)


def run(tmp_path, api: dict, fname: str) -> dict:
    js = tmp_path / "page.js"
    js.write_text(page_script())
    (tmp_path / "api.json").write_text(json.dumps(api))
    out = subprocess.run(["node", str(HARNESS), str(js), str(tmp_path / "api.json"), fname],
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.fixture
def compare(archive):  # noqa: F811
    srv = _serve(archive)
    try:
        return _json(srv, "/api/compare?date=20261115")
    finally:
        srv.shutdown(); srv.server_close()


@needs_node
def test_load_compare_runs_and_reports(tmp_path, compare):
    r = run(tmp_path, {"/api/compare": compare, "/api/dates": ["20261115"],
                       "__date": "20261115"}, "loadCompare")
    assert r["errors"] == []
    assert not r["status"].startswith("Loading")


@needs_node
def test_load_compare_with_wwv_pending_says_so(tmp_path, compare):
    c = copy.deepcopy(compare)
    c["bands"][0].setdefault("wwv", {})
    c["bands"][0]["wwv"].update({"pending": 5, "channel": "WWV_10000"})
    r = run(tmp_path, {"/api/compare": c, "__date": "20261115"}, "loadCompare")
    assert r["errors"] == []
    assert "5 ten-minute files queued" in r["status"]


@needs_node
def test_init_runs(tmp_path, compare):
    r = run(tmp_path, {"/api/compare": compare, "/api/dates": ["20261115"],
                       "/api/cycles": [], "__date": "20261115"}, "init")
    assert r["errors"] == []


@needs_node
def test_fixed_scales(tmp_path):
    """Fixed scale: Doppler +/-1 Hz (ppb: 1 Hz at the band's nominal), dB over
    100 dB with a line every 10 dB; auto still fits the data."""
    expr = ("(()=>{const o={};unit='hz';o.hz=dopScale([0.01,-0.02],7040100,0.05);"
            "o.hz2=dopScale([1.3,-0.2],7040100,0.05);o.hz4=dopScale([0.1,-3.5],7040100,0.05);"
            "o.hz1=dopScale([0.1].concat(Array(200).fill(0.2),[5]),7040100,0.05);"
            "unit='ppb';o.ppb=dopScale([3],10000000,5);o.ppb2=dopScale([150],10000000,5);"
            "o.db=dbScale([-123.4,-87.2,null]);o.dbwide=dbScale([-150,-10]);"
            "scale='auto';o.auto=dbScale([-20,-10]);"
            "$('status').textContent=JSON.stringify(o);})")
    r = run(tmp_path, {"/api/dates": ["20261115"]}, expr)
    assert r["errors"] == []
    o = json.loads(r["status"])
    assert o["hz"]["yr"] == [-1, 1] and o["hz"]["yt"][1] - o["hz"]["yt"][0] == 0.25
    assert o["hz2"]["yr"] == [-2, 2] and o["hz2"]["yt"][1] - o["hz2"]["yt"][0] == 0.5
    assert o["hz4"]["yr"] == [-4, 4] and o["hz4"]["yt"][1] - o["hz4"]["yt"][0] == 1
    assert o["hz1"]["yr"] == [-1, 1]          # one stray point stays at the edge
    assert o["ppb"]["yr"] == [-100, 100] and o["ppb2"]["yr"] == [-200, 200]
    assert all(float(v).is_integer() for v in o["ppb2"]["yt"])
    assert o["db"]["yr"] == [-180, -80] and o["db"]["yt"][1] - o["db"]["yt"][0] == 10
    assert len(o["db"]["yt"]) == 11
    assert o["dbwide"]["yr"] == [-160, 0]
    assert o["auto"]["yr"][0] < -20 and o["auto"]["yr"][1] > -10


@needs_node
def test_trend_is_a_running_median(tmp_path):
    expr = ("(()=>{const p=[];for(let i=0;i<30;i++)p.push([i*60,i%2?1:0]);p.push([1800,50]);"
            "p.push([99999,7]);"           # alone: too few neighbours
            "$('status').textContent=JSON.stringify(trend(p,300,5));})")
    r = run(tmp_path, {"/api/dates": ["20261115"]}, expr)
    assert r["errors"] == []
    t = json.loads(r["status"])
    assert all(v in (0, 1, 0.5) for _, v in t)          # the outlier at 1800 s is ignored
    assert t[-1][0] == 1800 and 99999 not in [x for x, _ in t]


@needs_node
def test_weak_wwv_minutes_are_hidden(tmp_path):
    expr = ("(()=>{const wv={reliable:true};"
            "$('status').textContent=JSON.stringify([wwvWeak(wv,{snr:20}),wwvWeak(wv,{snr:40}),"
            "wwvWeak(wv,{}),wwvWeak({reliable:false},{snr:5})]);})")
    r = run(tmp_path, {"/api/dates": ["20261115"]}, expr)
    assert r["errors"] == []
    assert json.loads(r["status"]) == [True, False, False, False]
