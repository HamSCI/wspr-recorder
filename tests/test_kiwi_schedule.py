"""Tests for the KiwiSDR band schedule (wspr_recorder.kiwi_schedule)."""

import datetime as dt
from unittest import mock
from zoneinfo import ZoneInfo

import pytest

from wspr_recorder import kiwi_schedule as ks
from wspr_recorder.kiwi_schedule import (
    ScheduledBand, active_entry, change_period_s, effective_boundary,
    grid_center, mode_start, next_change, parse_at, parse_band_token,
    parse_schedule, resolve_day, stopping_modes, sun_events, union_modes)

from tests.test_config_kiwisdr import load_config_from_text

UTC = dt.timezone.utc
BANDS = {"20": 14095600, "30": 10138700, "630": 474200, "80eu": 3592600}


def epoch(y, mo, d, h=0, mi=0, tz=UTC):
    return dt.datetime(y, mo, d, h, mi, tzinfo=tz).timestamp()


def sched(entries, tz="UTC", grid=""):
    s, errs = parse_schedule(entries, timezone=tz, grid=grid)
    assert errs == [], errs
    return s


# ---- parsing ---------------------------------------------------------------

@pytest.mark.parametrize("text,want", [
    ("00:00", ("clock", 0)), ("7:05", ("clock", 425)), ("23:59", ("clock", 1439)),
    ("sunrise", ("sunrise", 0)), ("sunset+01:00", ("sunset", 60)),
    ("Sunrise-00:30", ("sunrise", -30)), (" sunset+02:15 ", ("sunset", 135)),
])
def test_parse_at(text, want):
    assert parse_at(text) == want


@pytest.mark.parametrize("text", ["24:00", "12:60", "noon", "sunrise+1", "sunset*01:00", ""])
def test_parse_at_rejects(text):
    with pytest.raises(ValueError):
        parse_at(text)


def test_band_token_forms():
    assert parse_band_token("20", BANDS) == ScheduledBand(14095600, None)
    assert parse_band_token("30,W2:F2:F5", BANDS) == ScheduledBand(10138700, ("W2", "F2", "F5"))
    assert parse_band_token("80EU,w2", BANDS) == ScheduledBand(3592600, ("W2",))
    assert parse_band_token("10138700,F2", BANDS).freq_hz == 10138700
    assert parse_band_token("30,W2:W2", BANDS).modes == ("W2",)


@pytest.mark.parametrize("tok", ["31", "30,FT8", "30,", "30,W2::F2", ","])
def test_band_token_rejects(tok):
    with pytest.raises(ValueError):
        parse_band_token(tok, BANDS)


def test_parse_schedule_collects_errors():
    s, errs = parse_schedule([
        {"at": "25:00", "bands": ["20"]},
        {"at": "sunset", "bands": ["20", "20"]},
        {"at": "01:00", "bands": "20"},
        {"bands": ["20"]},
        {"at": "02:00", "bands": [], "extra": 1},
    ], timezone="Mars/Olympus")
    assert s is None
    text = "\n".join(errs)
    for frag in ("out of range", "named twice", "must be a list", "needs at",
                 "unknown key", "unknown timezone", "need grid"):
        assert frag in text, frag


def test_empty_bands_allowed_and_sizes():
    s = sched([{"at": "00:00", "bands": ["20", "30"]}, {"at": "12:00", "bands": []}])
    assert s.max_bands == 2
    assert s.freqs() == [14095600, 10138700]
    assert not s.uses_sun


# ---- sun and grid ----------------------------------------------------------

def test_grid_center():
    lat, lon = grid_center("CN97uj")
    assert 47.3 < lat < 47.4 and -120.3 < lon < -120.2
    assert grid_center("JO21") == (51.5, 5.0)
    for bad in ("CN9", "ZZ99", "CN97zz", "CNX7"):
        with pytest.raises(ValueError):
            grid_center(bad)


def within(t, want, minutes=3):
    return abs(t - want) <= minutes * 60


def test_sun_london_midsummer():
    rise, sset = sun_events(dt.date(2027, 6, 21), 51.5074, -0.1278)
    assert within(rise, epoch(2027, 6, 21, 3, 43))
    assert within(sset, epoch(2027, 6, 21, 20, 21))


def test_sun_denver_midwinter():
    rise, sset = sun_events(dt.date(2027, 12, 21), 39.7392, -104.9903)
    assert within(rise, epoch(2027, 12, 21, 14, 19))
    assert within(sset, epoch(2027, 12, 21, 23, 39))


def test_sun_polar_night_and_midnight_sun():
    assert sun_events(dt.date(2027, 12, 21), 69.65, 18.96) == (None, None)
    assert sun_events(dt.date(2027, 6, 21), 69.65, 18.96) == (None, None)


# ---- resolving -------------------------------------------------------------

def test_resolve_day_sorts_and_tie_goes_to_later_entry():
    s = sched([{"at": "12:00", "bands": ["20"]}, {"at": "06:00", "bands": ["30"]},
               {"at": "12:00", "bands": ["630"]}])
    rows = resolve_day(s, dt.date(2027, 1, 2))
    assert rows == [(epoch(2027, 1, 2, 6), 1), (epoch(2027, 1, 2, 12), 2)]


def test_active_entry_wraps_to_previous_day():
    s = sched([{"at": "06:00", "bands": ["20"]}, {"at": "18:00", "bands": ["630"]}])
    assert active_entry(s, epoch(2027, 1, 2, 3)) == (epoch(2027, 1, 1, 18), 1)
    assert active_entry(s, epoch(2027, 1, 2, 6)) == (epoch(2027, 1, 2, 6), 0)
    assert next_change(s, epoch(2027, 1, 2, 6)) == (epoch(2027, 1, 2, 18), 1)
    assert next_change(s, epoch(2027, 1, 2, 19)) == (epoch(2027, 1, 3, 6), 0)


def test_host_zone_is_default(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Brussels")
    s = sched([{"at": "08:00", "bands": ["20"]}], tz="")
    rows = resolve_day(s, dt.date(2027, 1, 2))
    assert rows == [(epoch(2027, 1, 2, 7), 0)]          # CET = UTC+1


def test_dst_keeps_local_time():
    s = sched([{"at": "08:00", "bands": ["20"]}], tz="Europe/Brussels")
    assert resolve_day(s, dt.date(2027, 1, 15))[0][0] == epoch(2027, 1, 15, 7)
    assert resolve_day(s, dt.date(2027, 7, 15))[0][0] == epoch(2027, 7, 15, 6)


def test_dst_gap_and_repeat():
    la = "America/Los_Angeles"
    # 2027-03-14 02:30 does not exist: resolves as 03:30 PDT (10:30 UTC).
    s = sched([{"at": "02:30", "bands": ["20"]}], tz=la)
    assert resolve_day(s, dt.date(2027, 3, 14))[0][0] == epoch(2027, 3, 14, 10, 30)
    # 2027-11-07 01:30 happens twice: the first (PDT, 08:30 UTC).
    s = sched([{"at": "01:30", "bands": ["20"]}], tz=la)
    assert resolve_day(s, dt.date(2027, 11, 7))[0][0] == epoch(2027, 11, 7, 8, 30)


def test_sun_entries_resolve_with_offsets():
    s = sched([{"at": "sunrise-01:00", "bands": ["20"]},
               {"at": "sunset+01:00", "bands": ["630"]}], tz="UTC", grid="IO91")
    rows = resolve_day(s, dt.date(2027, 6, 21))
    (t0, i0), (t1, i1) = rows
    assert (i0, i1) == (0, 1)
    assert within(t0, epoch(2027, 6, 21, 2, 44), 6)
    assert within(t1, epoch(2027, 6, 21, 21, 22), 6)
    assert t0 % 60 == 0 and t1 % 60 == 0


def test_polar_day_skips_sun_entries_and_looks_back():
    s = sched([{"at": "sunrise", "bands": ["20"]}, {"at": "sunset", "bands": ["630"]}],
              grid="JP99")                              # ~69.5 N
    assert resolve_day(s, dt.date(2027, 12, 21)) == []
    t = epoch(2027, 12, 21, 12)
    # Polar night began before the look-back window: nothing in force.
    assert active_entry(s, t) is None
    s2 = sched([{"at": "00:00", "bands": ["30"]}, {"at": "sunrise", "bands": ["20"]}],
               grid="JP99")
    assert active_entry(s2, t) == (epoch(2027, 12, 21), 0)


# ---- modes and boundaries ----------------------------------------------------

def test_change_periods():
    assert change_period_s([]) == 120
    assert change_period_s(["W2", "F2"]) == 120
    assert change_period_s(["F5"]) == 600
    assert change_period_s(["F15"]) == 1800
    assert change_period_s(["W15", "F30"]) == 1800


def test_effective_boundary():
    t = epoch(2027, 1, 2, 15, 59)
    assert effective_boundary(t, ["W2"]) == epoch(2027, 1, 2, 16, 0)
    t = epoch(2027, 1, 2, 7, 50)
    assert effective_boundary(t, ["W2", "F15"]) == epoch(2027, 1, 2, 8, 0)
    assert effective_boundary(t, ["F5"]) == epoch(2027, 1, 2, 7, 50)
    t = epoch(2027, 1, 2, 7, 51)
    assert effective_boundary(t, ["F5"]) == epoch(2027, 1, 2, 8, 0)
    assert effective_boundary(epoch(2027, 1, 2, 8), ["F30"]) == epoch(2027, 1, 2, 8)


def test_mode_start():
    b = epoch(2027, 1, 2, 16, 2)
    assert mode_start("W2", b) == b
    assert mode_start("F5", b) == epoch(2027, 1, 2, 16, 5)
    assert mode_start("F30", b) == epoch(2027, 1, 2, 16, 30)


def test_stopping_and_union_modes():
    old = {1: ("W2", "F15"), 2: ("W2",)}
    new = {1: ("W2",), 3: ("W2", "F5")}
    assert sorted(stopping_modes(old, new)) == ["F15", "W2"]
    s = sched([{"at": "00:00", "bands": ["30", "20,W2:F5"]},
               {"at": "12:00", "bands": ["30,F2"]}])
    u = union_modes(s, {10138700: ["W2"], 14095600: ["W2"]})
    assert u == {10138700: ("W2", "F2"), 14095600: ("W2", "F5")}


# ---- config -------------------------------------------------------------

KIWI = '''
[[source]]
kiwisdr = "10.20.23.73:8073"
channels = 2
grid = "CN97uj"
timezone = "UTC"
{extra}
[[band]]
frequency = 14095600
modes = ["W2"]
[[band]]
frequency = 10138700
modes = ["W2"]
[[band]]
frequency = 474200
modes = ["W2"]
'''

SCHED = '''
[[source.schedule]]
at = "sunrise"
bands = ["20", "30,W2:F2"]
[[source.schedule]]
at = "sunset"
bands = ["630", "30"]
'''


def errors_of(text):
    with mock.patch.object(ks, "SCHEDULER_READY", True):
        return load_config_from_text(text).validate()


def test_config_schedule_parses_and_lifts_band_limit():
    cfg = load_config_from_text(KIWI.format(extra=SCHED))
    s = cfg.sources[0].schedule
    assert [e.at for e in s.entries] == ["sunrise", "sunset"]
    assert (s.grid, s.timezone) == ("CN97uj", "UTC")
    # 3 bands, 2 channels: fine, since no entry names more than 2.
    assert errors_of(KIWI.format(extra=SCHED)) == []


def test_config_schedule_refused_while_scheduler_not_ready():
    with mock.patch.object(ks, "SCHEDULER_READY", False):
        errs = load_config_from_text(KIWI.format(extra=SCHED)).validate()
    assert any("not acted on yet" in e for e in errs)


def test_config_scheduled_band_needs_a_two_minute_mode():
    extra = '[[source.schedule]]\nat = "00:00"\nbands = ["20,F15"]\n'
    assert any("needs W2 or F2" in e for e in errors_of(KIWI.format(extra=extra)))


def test_config_entry_over_channels():
    extra = '[[source.schedule]]\nat = "00:00"\nbands = ["20", "30", "630"]\n'
    assert any("3 bands > 2 channels" in e for e in errors_of(KIWI.format(extra=extra)))


def test_config_band_without_block():
    extra = '[[source.schedule]]\nat = "00:00"\nbands = ["17"]\n'
    assert any("no [[band]] block" in e for e in errors_of(KIWI.format(extra=extra)))


def test_config_parse_errors_surface():
    extra = '[[source.schedule]]\nat = "noon"\nbands = ["20"]\n'
    assert any("noon" in e for e in errors_of(KIWI.format(extra=extra)))


def test_config_no_schedule_keeps_old_rule():
    assert any("3 bands > 2 channels" in e for e in errors_of(KIWI.format(extra="")))


def test_config_schedule_on_radiod_source_rejected():
    text = '''
[[source]]
status = "kph1-status.local"
[[source.schedule]]
at = "00:00"
bands = ["20"]
[[band]]
frequency = 14095600
modes = ["W2"]
'''
    assert any("kiwisdr sources only" in e for e in errors_of(text))
