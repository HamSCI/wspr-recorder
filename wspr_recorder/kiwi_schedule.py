"""Band schedule for a KiwiSDR source.

A Kiwi ``[[source]]`` may carry ``[[source.schedule]]`` entries.  Each
names a start time and the bands to record from then on, so a day can
cover more bands than the Kiwi has channels.  This module is the pure
part: parsing, sunrise/sunset, turning a day's entries into UTC instants
and working out the even-minute boundary a change takes effect on.  The
KiwiSourceManager acts on it.

Entry syntax follows wsprdaemon's WSPR_SCHEDULE, so a converted schedule
reads the same:

* ``at``: ``HH:MM``, or ``sunrise`` / ``sunset`` with an optional
  ``+HH:MM`` / ``-HH:MM``;
* ``bands``: tokens ``BAND`` or ``BAND,MODE:MODE...``.  BAND is a band
  name as ``freq_to_band_name`` writes it (``"20"``, ``"80eu"``) or a
  frequency in Hz.  Without modes the band's ``[[band]]`` modes apply.
  Order is priority: on a busy Kiwi the earlier bands get channels.

``HH:MM`` is wall-clock time in the source's ``timezone``: the host's own
zone by default, as in wsprdaemon, or ``"UTC"`` / any IANA name.  A wall
time the spring-forward gap skips resolves as ``zoneinfo`` does (02:30
becomes 03:30); one the fall-back hour repeats takes its first
occurrence.  Sunrise and sunset are the NOAA equations (zenith 90.833
degrees) at the centre of the source's ``grid`` square; on a day the sun
does not rise or set there, that entry is skipped.

Before the day's first entry the latest earlier entry holds (the
previous day's last one), as in wsprdaemon.  Two entries resolving to the
same instant: the later one in the file wins.
"""
from __future__ import annotations

import datetime as _dt
import math
import os
import re
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .decode_mode import DECODE_MODE_PERIODS, DecodeMode, VALID_MODE_STRINGS

CYCLE_S = 120
# False until KiwiSourceManager acts on schedules: config validation then
# refuses a schedule rather than accept one that would be ignored.
SCHEDULER_READY = False
# How far back active_entry() looks for an entry that resolved on some day
# (only matters where sun entries are skipped for days at a time).
_LOOKBACK_DAYS = 7

# A bare number below this is a mistyped band name, not a frequency.
_MIN_FREQ_HZ = 100_000

_CLOCK_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_SUN_RE = re.compile(r"^(sunrise|sunset)(?:([+-])(\d{1,2}):(\d{2}))?$")


@dataclass(frozen=True)
class ScheduledBand:
    freq_hz: int
    modes: Optional[Tuple[str, ...]] = None   # None: the [[band]] modes


@dataclass(frozen=True)
class ScheduleEntry:
    at: str                  # as written
    kind: str                # "clock" | "sunrise" | "sunset"
    minutes: int             # clock: minutes after midnight; sun: offset
    bands: Tuple[ScheduledBand, ...]

    @property
    def freqs(self) -> Tuple[int, ...]:
        return tuple(b.freq_hz for b in self.bands)


@dataclass(frozen=True)
class KiwiSchedule:
    entries: Tuple[ScheduleEntry, ...]
    timezone: str = ""       # "" = the host's zone
    grid: str = ""

    @property
    def uses_sun(self) -> bool:
        return any(e.kind != "clock" for e in self.entries)

    @property
    def max_bands(self) -> int:
        return max((len(e.bands) for e in self.entries), default=0)

    def freqs(self) -> List[int]:
        """Every band any entry names, first-seen order."""
        out: List[int] = []
        for e in self.entries:
            for f in e.freqs:
                if f not in out:
                    out.append(f)
        return out


# ---- parsing ---------------------------------------------------------------

def parse_at(text: str) -> Tuple[str, int]:
    """``"HH:MM"`` -> ("clock", minutes); ``"sunset-01:30"`` -> ("sunset", -90)."""
    t = str(text).strip().lower()
    m = _CLOCK_RE.match(t)
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
        if h > 23 or mi > 59:
            raise ValueError(f"time {text!r} out of range")
        return "clock", h * 60 + mi
    m = _SUN_RE.match(t)
    if m:
        off = 0
        if m.group(2):
            h, mi = int(m.group(3)), int(m.group(4))
            if mi > 59 or h > 23:
                raise ValueError(f"offset in {text!r} out of range")
            off = h * 60 + mi
            if m.group(2) == "-":
                off = -off
        return m.group(1), off
    raise ValueError(f"{text!r} is not HH:MM or sunrise/sunset[+-HH:MM]")


def parse_band_token(token: str, band_freqs: Dict[str, int]) -> ScheduledBand:
    """``"30"`` or ``"30,W2:F2"`` or ``"10138700,W2"`` -> ScheduledBand."""
    from .config import parse_frequency
    band, sep, modes_s = str(token).strip().partition(",")
    band = band.strip()
    if not band:
        raise ValueError(f"empty band in {token!r}")
    if band.lower() in band_freqs:
        freq = band_freqs[band.lower()]
    else:
        try:
            freq = parse_frequency(band)
        except ValueError:
            freq = 0
        if freq < _MIN_FREQ_HZ:        # "31" is a mistyped band, not 31 Hz
            raise ValueError(f"unknown band {band!r}")
    modes = None
    if sep:
        parts = tuple(p.strip().upper() for p in modes_s.split(":"))
        if not parts or any(not p for p in parts):
            raise ValueError(f"empty mode in {token!r}")
        bad = [p for p in parts if p not in VALID_MODE_STRINGS]
        if bad:
            raise ValueError(f"unknown mode {bad[0]!r} in {token!r}; must be "
                             f"one of {sorted(VALID_MODE_STRINGS)}")
        modes = tuple(dict.fromkeys(parts))
    return ScheduledBand(freq_hz=freq, modes=modes)


def parse_schedule(raw: Sequence[dict], *, timezone: str = "",
                   grid: str = "") -> Tuple[Optional[KiwiSchedule], List[str]]:
    """Parse ``[[source.schedule]]`` tables.  Returns (schedule, errors);
    the schedule is None when there is any error."""
    from .config import WSPR_BANDS
    band_freqs = {name.lower(): f for f, name in WSPR_BANDS.items()}
    errors: List[str] = []
    entries: List[ScheduleEntry] = []
    if not isinstance(raw, (list, tuple)) or not raw:
        return None, ["schedule: needs at least one [[source.schedule]] entry"]
    for i, item in enumerate(raw, 1):
        who = f"schedule entry {i}"
        if not isinstance(item, dict):
            errors.append(f"{who}: not a table")
            continue
        unknown = set(item) - {"at", "bands"}
        if unknown:
            errors.append(f"{who}: unknown key(s) {sorted(unknown)}")
        if "at" not in item:
            errors.append(f"{who}: needs at")
            continue
        who = f"schedule entry {i} (at {item['at']!r})"
        try:
            kind, minutes = parse_at(item["at"])
        except ValueError as e:
            errors.append(f"{who}: {e}")
            continue
        tokens = item.get("bands")
        if not isinstance(tokens, list):
            errors.append(f"{who}: bands must be a list (it may be empty)")
            continue
        bands: List[ScheduledBand] = []
        for tok in tokens:
            try:
                sb = parse_band_token(tok, band_freqs)
            except ValueError as e:
                errors.append(f"{who}: {e}")
                continue
            if any(b.freq_hz == sb.freq_hz for b in bands):
                errors.append(f"{who}: band {tok!r} named twice")
                continue
            bands.append(sb)
        entries.append(ScheduleEntry(at=str(item["at"]), kind=kind,
                                     minutes=minutes, bands=tuple(bands)))
    tz = str(timezone or "").strip()
    if tz:
        try:
            ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError):
            errors.append(f"schedule: unknown timezone {tz!r}")
    g = str(grid or "").strip()
    if any(e.kind != "clock" for e in entries):
        if not g:
            errors.append("schedule: sunrise/sunset entries need grid")
        else:
            try:
                grid_center(g)
            except ValueError as e:
                errors.append(f"schedule: {e}")
    if errors:
        return None, errors
    return KiwiSchedule(entries=tuple(entries), timezone=tz, grid=g), []


# ---- zones and the sun -------------------------------------------------------

def host_zone() -> _dt.tzinfo:
    """The host's zone, DST rules included: $TZ, then /etc/localtime."""
    name = os.environ.get("TZ", "").lstrip(":")
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    try:
        with open("/etc/localtime", "rb") as f:
            return ZoneInfo.from_file(f, key="localtime")
    except (OSError, ValueError):
        return _dt.timezone.utc


def schedule_zone(schedule: KiwiSchedule) -> _dt.tzinfo:
    return ZoneInfo(schedule.timezone) if schedule.timezone else host_zone()


def grid_center(grid: str) -> Tuple[float, float]:
    """Maidenhead (4 or 6 characters) -> (lat, lon) of the square's centre."""
    g = grid.strip()
    if len(g) not in (4, 6):
        raise ValueError(f"grid {grid!r} must be 4 or 6 characters")
    g = g[:2].upper() + g[2:4] + g[4:].lower()
    if not ("A" <= g[0] <= "R" and "A" <= g[1] <= "R"
            and g[2].isdigit() and g[3].isdigit()):
        raise ValueError(f"grid {grid!r} is not a Maidenhead locator")
    lon = (ord(g[0]) - 65) * 20 - 180 + int(g[2]) * 2
    lat = (ord(g[1]) - 65) * 10 - 90 + int(g[3])
    if len(g) == 6:
        if not ("a" <= g[4] <= "x" and "a" <= g[5] <= "x"):
            raise ValueError(f"grid {grid!r} is not a Maidenhead locator")
        lon += (ord(g[4]) - 97) * (5 / 60) + 2.5 / 60
        lat += (ord(g[5]) - 97) * (2.5 / 60) + 1.25 / 60
    else:
        lon += 1.0
        lat += 0.5
    return lat, lon


def sun_events(date: _dt.date, lat: float, lon: float
               ) -> Tuple[Optional[float], Optional[float]]:
    """(sunrise, sunset) as UTC epoch seconds for the UTC ``date`` at
    (lat, lon), or None where the sun does not rise or set that day.
    NOAA solar equations, zenith 90.833 degrees; accurate to ~1 minute."""
    noon = _dt.datetime(date.year, date.month, date.day, 12,
                        tzinfo=_dt.timezone.utc).timestamp()
    # Julian century at the approximate local solar noon.
    jd = (noon - lon / 360.0 * 86400.0) / 86400.0 + 2440587.5
    t = (jd - 2451545.0) / 36525.0
    l0 = (280.46646 + t * (36000.76983 + 0.0003032 * t)) % 360
    m = 357.52911 + t * (35999.05029 - 0.0001537 * t)
    e = 0.016708634 - t * (0.000042037 + 0.0000001267 * t)
    mr = math.radians(m)
    c = (math.sin(mr) * (1.914602 - t * (0.004817 + 0.000014 * t))
         + math.sin(2 * mr) * (0.019993 - 0.000101 * t)
         + math.sin(3 * mr) * 0.000289)
    omega = 125.04 - 1934.136 * t
    app = l0 + c - 0.00569 - 0.00478 * math.sin(math.radians(omega))
    eps0 = 23 + (26 + (21.448 - t * (46.815 + t * (0.00059 - t * 0.001813)))
                 / 60) / 60
    eps = eps0 + 0.00256 * math.cos(math.radians(omega))
    decl = math.asin(math.sin(math.radians(eps))
                     * math.sin(math.radians(app)))
    y = math.tan(math.radians(eps / 2)) ** 2
    l0r = math.radians(l0)
    eqt = 4 * math.degrees(
        y * math.sin(2 * l0r) - 2 * e * math.sin(mr)
        + 4 * e * y * math.sin(mr) * math.cos(2 * l0r)
        - 0.5 * y * y * math.sin(4 * l0r) - 1.25 * e * e * math.sin(2 * mr))
    latr = math.radians(lat)
    cos_ha = (math.cos(math.radians(90.833)) / (math.cos(latr) * math.cos(decl))
              - math.tan(latr) * math.tan(decl))
    if cos_ha > 1 or cos_ha < -1:
        return None, None            # polar night or midnight sun
    ha = math.degrees(math.acos(cos_ha))
    solar_noon_min = 720 - 4 * lon - eqt          # minutes after 00:00 UTC
    midnight = noon - 43200
    rise = midnight + (solar_noon_min - 4 * ha) * 60
    sset = midnight + (solar_noon_min + 4 * ha) * 60
    return rise, sset


def _wall_to_epoch(day: _dt.date, minutes: int, tz: _dt.tzinfo) -> float:
    base = _dt.datetime(day.year, day.month, day.day, tzinfo=tz)
    wall = base.replace(hour=minutes // 60, minute=minutes % 60)
    return wall.timestamp()


# ---- resolving -------------------------------------------------------------

def resolve_day(schedule: KiwiSchedule, day: _dt.date,
                tz: Optional[_dt.tzinfo] = None
                ) -> List[Tuple[float, int]]:
    """The local ``day``'s entries as (utc_epoch, entry_index), sorted.
    Sun entries use the sun's events on that local day; an entry the sun
    does not allow that day is left out.  Of entries on the same instant
    only the last one in the file is kept."""
    tz = tz or schedule_zone(schedule)
    latlon = grid_center(schedule.grid) if schedule.uses_sun else None
    start = _wall_to_epoch(day, 0, tz)
    end = _wall_to_epoch(day + _dt.timedelta(days=1), 0, tz)
    sun_cache: Dict[_dt.date, Tuple[Optional[float], Optional[float]]] = {}

    def sun(kind: str) -> Optional[float]:
        # The event that falls in this local day: try the UTC dates the
        # local day overlaps.
        for d in (day - _dt.timedelta(days=1), day, day + _dt.timedelta(days=1)):
            if d not in sun_cache:
                sun_cache[d] = sun_events(d, *latlon)
            ev = sun_cache[d][0 if kind == "sunrise" else 1]
            if ev is not None and start <= ev < end:
                return ev
        return None

    by_time: Dict[float, int] = {}
    for i, e in enumerate(schedule.entries):
        if e.kind == "clock":
            t = _wall_to_epoch(day, e.minutes, tz)
        else:
            ev = sun(e.kind)
            if ev is None:
                continue
            t = ev + e.minutes * 60
        t = float(int(t // 60) * 60)          # whole minutes, as WD does
        by_time[t] = i                         # later entry wins a tie
    return sorted(by_time.items())


def _local_day(t: float, tz: _dt.tzinfo) -> _dt.date:
    return _dt.datetime.fromtimestamp(t, tz).date()


def active_entry(schedule: KiwiSchedule, t: float,
                 tz: Optional[_dt.tzinfo] = None
                 ) -> Optional[Tuple[float, int]]:
    """(start_epoch, entry_index) of the entry in force at ``t``, or None
    if no entry resolved in the last ``_LOOKBACK_DAYS`` days."""
    tz = tz or schedule_zone(schedule)
    day = _local_day(t, tz)
    for back in range(_LOOKBACK_DAYS + 1):
        rows = resolve_day(schedule, day - _dt.timedelta(days=back), tz)
        before = [r for r in rows if r[0] <= t]
        if before:
            return before[-1]
    return None


def next_change(schedule: KiwiSchedule, t: float,
                tz: Optional[_dt.tzinfo] = None
                ) -> Optional[Tuple[float, int]]:
    """(start_epoch, entry_index) of the first entry starting after ``t``."""
    tz = tz or schedule_zone(schedule)
    day = _local_day(t, tz)
    for ahead in range(_LOOKBACK_DAYS + 1):
        rows = resolve_day(schedule, day + _dt.timedelta(days=ahead), tz)
        after = [r for r in rows if r[0] > t]
        if after:
            return after[0]
    return None


# ---- modes and boundaries -------------------------------------------------------

def entry_modes(band: ScheduledBand, default: Sequence[str]) -> Tuple[str, ...]:
    return band.modes if band.modes is not None else tuple(default)


def union_modes(schedule: KiwiSchedule,
                defaults: Dict[int, Sequence[str]]) -> Dict[int, Tuple[str, ...]]:
    """Every mode any entry gives each band (sizes its ring buffer)."""
    out: Dict[int, List[str]] = {}
    for e in schedule.entries:
        for b in e.bands:
            acc = out.setdefault(b.freq_hz, [])
            for m in entry_modes(b, defaults.get(b.freq_hz, ("W2",))):
                if m not in acc:
                    acc.append(m)
    return {f: tuple(ms) for f, ms in out.items()}


def active_modes(entry: ScheduleEntry,
                 defaults: Dict[int, Sequence[str]]) -> Dict[int, Tuple[str, ...]]:
    return {b.freq_hz: entry_modes(b, defaults.get(b.freq_hz, ("W2",)))
            for b in entry.bands}


def stopping_modes(old: Dict[int, Sequence[str]],
                   new: Dict[int, Sequence[str]]) -> List[str]:
    """Modes running in ``old`` that ``new`` stops, on any band."""
    out: List[str] = []
    for f, ms in old.items():
        keep = set(new.get(f, ()))
        out.extend(m for m in ms if m not in keep)
    return out


def change_period_s(modes: Iterable[str]) -> int:
    """A change must land on an instant that ends a 2-minute cycle and
    every stopping mode's window: the least common multiple of their
    periods (F5 -> 600 s, F15 or F30 -> 1800 s)."""
    p = CYCLE_S
    for m in modes:
        p = math.lcm(p, DECODE_MODE_PERIODS[DecodeMode(m)])
    return p


def effective_boundary(t: float, modes_stopping: Iterable[str]) -> int:
    """The first instant at or after ``t`` a change stopping these modes
    may take effect on."""
    p = change_period_s(modes_stopping)
    return int(math.ceil(t / p) * p)


def mode_start(mode: str, boundary: float) -> int:
    """Where a mode that starts at ``boundary`` first decodes from: its
    own next window start (a partial long window is never decoded)."""
    p = DECODE_MODE_PERIODS[DecodeMode(mode)]
    return int(math.ceil(boundary / p) * p)
