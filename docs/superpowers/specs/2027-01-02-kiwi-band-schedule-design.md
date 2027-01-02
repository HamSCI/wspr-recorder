# Kiwi band schedule in wspr-recorder: design

Draft, 2027-01-02. Rob and Claude. For Michael to build (wspr-recorder, then sigmond).

## 1. Why

wspr-recorder's Kiwi source records a fixed band list, one Kiwi channel per band, all day.
docs/KIWISDR.md says "No band scheduling yet". The sigmond multi-receiver spec puts it off
(§7b.2: "a later feature, not this design"). Its rollout table holds ON5KQ's move off
WsprDaemon until "band scheduling (§7b.7, schedule in each Kiwi's `[[receiver]]`)". That
§7b.7 was never written. This document is it.

What WsprDaemon Kiwi sites run today (read from their wsprdaemon.conf, 2027-01-02):

| Site | Kiwis | Schedule |
|---|---|---|
| W7WKR-K1 (Dick) | 1 | 4 entries: `00:00`, `sunrise-01:00`, `sunrise+01:00`, `sunset+01:00`. 7 bands in each, and the set changes (630/160/60 at night, 15/12/10 by day). |
| ON5KQ (Ulli) | 6 + 2 RX888 | A day and a night set per band (`MERG_40` / `MERG_40n`), each naming different Kiwis. Resolved times are 00:00, 07:50 and 15:59 UTC. |
| CU8/NU6F (Ron) | 2 (3 names) | `sunrise`, `sunset`, `sunset+02:15`. 2200 and 630 only at night, with FST4W-900/1800. |

What this shows:

- Nearly every schedule hangs on sunrise and sunset.
- Band sets change between windows, not only in size.
- Changes land on odd minutes, such as 15:59 and 07:50.
- FST4W-900 and FST4W-1800 are in use on the bands that come and go.

## 2. Goals and non-goals

Goals:

1. A Kiwi `[[source]]` can name more bands over a day than it has channels. A schedule of
   times picks which bands are active. Times are clock times or sunrise/sunset ± offset.
2. A schedule change re-uses open channels: it retunes them at the even minute. It does not
   close and reopen them. On a public Kiwi, a slot we give up can go to a web listener before
   we get it back.
3. No cycle is lost at a change, on either the band that leaves or the band that arrives.
4. No FST4W-900/1800 window is cut in half.
5. A source with no schedule behaves exactly as today.

Non-goals (left out on purpose):

- Per-band Kiwi receiver settings, such as Ron's per-name AGC and noise blanker. That is a
  separate feature. It also decides whether one Kiwi can appear as two sources.
- Rotating bands within a window to cover more bands than channels (time-slicing). WD does not
  do this either.
- Reloading the schedule without a restart. An edit takes effect at the next restart, as every
  other config key does today.

## 3. Configuration

### 3.1 wspr-recorder (what KPH3 and the lab Pi use now)

```toml
[[source]]
kiwisdr  = "192.168.1.141:8073"
channels = 7
key      = "kiwisdr:K1"
grid     = "CN97uj"          # needed only when an entry uses sunrise/sunset
# timezone = "UTC"           # default is the host's local zone; "UTC" or any IANA name allowed

[[source.schedule]]
at    = "00:00"
bands = ["80", "40", "30", "20,W2:F2:F5", "17,W2:F2:F5", "15", "10"]

[[source.schedule]]
at    = "sunrise-01:00"
bands = ["630,W2:F2:F5", "80", "60", "40", "30,W2:F2:F5", "20,W2:F2:F5", "17,W2:F2:F5"]

[[source.schedule]]
at    = "sunrise+01:00"
bands = ["40", "30", "20", "17", "15", "12", "10"]

[[source.schedule]]
at    = "sunset+01:00"
bands = ["630", "160", "80", "60", "40", "30", "20"]

# Every band any entry names has its [[band]] block. Its modes are the default for an entry
# that names the band without modes.
[[band]]
frequency = "14095600"
modes = ["W2", "F2", "F5"]
# ...
```

Rules:

- `at` takes `HH:MM`, or `sunrise` / `sunset` with an optional `+HH:MM` / `-HH:MM`. This is
  WD's syntax, so converted schedules read the same.
- `bands` takes band names (`"20"`, `"80eu"`, `"2200"`, as `freq_to_band_name` writes them)
  or frequencies in Hz. Each must match a `[[band]]` block, or config is rejected.
- Modes can be set per window (Rob, 2027-01-02): `"30,W2:F2:F5"`, WD's own form, so a
  converted schedule copies across unchanged. A band named without modes uses its `[[band]]`
  block's `modes`. A band's ring buffer is sized at start for the longest mode any entry gives
  it.
- `bands = []` is allowed. It closes every channel for that window, as Ron's daytime LF
  receiver does.
- Order in `bands` is priority (Rob, 2027-01-02): when the Kiwi gives fewer channels than the
  entry asks for, the earlier bands get them (§4.4).
- `channels` must be at least the size of the largest entry, not the union. With no schedule,
  today's rule stands: all `[[band]]` entries must fit in `channels`.
- `timezone` applies to `HH:MM` entries. The default is the host's local zone, as in WD
  (Rob, 2027-01-02); `timezone = "UTC"` or an IANA name overrides it. Windows keep their local
  times across DST. On the spring-forward day a time the gap skips moves forward by the gap
  (02:30 becomes 03:30); on the fall-back day a time that occurs twice takes the first.
- `grid` is required when any entry uses sunrise/sunset, and ignored otherwise.

### 3.2 sigmond `[[receiver]]`

The same keys, one level up, rendered into the recorder config above:

```toml
[[receiver]]
reporter_id = "ON5KQ-KIWI-3"
kiwisdr     = "192.168.10.153:8075"
channels    = 8
# bands = [...]   when there is no schedule, as §4 of the multi-receiver spec has it
[[receiver.schedule]]
at    = "sunrise"
bands = ["160", "80", "40", "30", "20", "17"]
[[receiver.schedule]]
at    = "sunset"
bands = ["630", "160", "80", "80eu", "40", "30", "20"]
```

- `grid` defaults to the receiver's upload grid.
- `bands` and `schedule` are mutually exclusive.
- Today sigmond refuses every `kiwisdr` receiver ("KiwiSDR receivers arrive with Phase 4c",
  receivers.py). This lands with that work, or after it. Until then, stations write the
  wspr-recorder form by hand, as KPH3 does.

## 4. Behaviour

### 4.1 Resolving the day

- At start and at each midnight in the schedule's zone, the source turns every entry into a
  UTC instant for that day. Sunrise and sunset come from the NOAA solar equations in pure Python, with no new
  dependency, at the grid square's centre.
- Entries are sorted by that instant. The active set at time t comes from the latest entry at
  or before t. Before the day's first entry, the previous day's last entry holds, as in WD.
- Where the sun does not rise or set that day (polar sites), a sunrise/sunset entry is skipped
  for the day and logged once. The DASI sites include the South Pole.
- Two entries that resolve to the same instant: the later one in the file wins, and a warning
  is logged.

### 4.2 When a change takes effect

A change takes effect at an even-minute boundary, never mid-cycle. The boundary is the first
instant at or after the resolved time that ends both a 2-minute cycle and the window of every
mode that **stops** (a band that leaves stops all its modes; a band that stays may stop some).
That is the least common multiple of their periods:

- only W2/F2 stopping: the next even minute (15:59 becomes 16:00);
- F5 stopping: the next multiple of 10 minutes;
- F15, W15 or F30 stopping: the next :00 or :30. (:15 and :45 end a 15-minute window but fall
  inside a 2-minute cycle.)

So a mode that stops always finishes its long window. A mode that starts, on an arriving band
or a staying one, starts at its own next window start from B: a partial long window is never
decoded or uploaded (check that BandRecorder already behaves this way for a band that starts
mid-window). A staying band whose modes change keeps its slot and gets no Kiwi command; only
its recorder's mode list changes, at B.

The alternative is to let the leaving band hold its channel past the change until its long
window ends. That needs a spare channel during the overlap, and on a full Kiwi there is none.
Delaying the whole change by up to 30 minutes is simpler and costs little on LF bands. Rob
agreed, 2027-01-02.

### 4.3 The change itself (retune)

*(As built, parts 2 and 4. The first draft moved each channel's timing into a new "slot"
object so the arriving band could inherit it. That was not needed: the recorder already
syncs a band on the next minute boundary when its first audio comes before it, which is how
today's reconnect avoids losing a cycle.)*

At a change with effective boundary B:

1. **B − 10 s** (`RECONNECT_LEAD_S`): arriving bands that no leaving band can hand a channel
   to open new connections, exactly as a reconnect does today, and anchor on B. The
   highest-priority arriving bands are kept for the retunes, because a slot we already hold
   is surer than a new one.
2. **B − 3 s** (`HANDOVER_LEAD_S`):
   - Each leaving band that holds a channel hands it to an arriving band:
     `KiwiChannel.rebind()` points the channel's callbacks at the arriving band and
     `KiwiChannel.retune()` sends `SET mod=usb low_cut=1340 high_cut=1660 freq=…` on the same
     connection, in the same Kiwi slot.
   - The arriving band's recorder is reset if it ran before. Its first audio comes before B,
     so it syncs on B and records that cycle whole.
   - The old-frequency audio still in flight lands before B and is discarded by that sync.
   - Bands that stay get their new modes from B (`BandRecorder.set_modes`) and no Kiwi
     command, so their audio does not glitch.
3. **B**:
   - Leaving bands that still hold a channel close it, which gives the slot back to web
     listeners.
   - Every leaving band's minute is finished with zeros, recorded as a gap
     (`BandRecorder.pad_to_minute_end`), so the cycle ending on B is decoded. A WSPR or
     FST4W-120 transmission ends about 111.6 s into its cycle, so the padded 3 s are silence.
   - The upload batcher stops expecting the band for cycles from B on
     (`set_band_producible(False, from_epoch=B)`). It still waits for the cycle that ends
     on B.

If a retune fails, the arriving band opens a new channel instead. A band that leaves at the
pending change is not retried before it.

### 4.4 Fewer channels than bands

This happens when the Kiwi refuses a new connection (`too_busy`), or a slot drops and the
retry is refused.

- Just before each cycle boundary, a higher-priority band that is waiting for a channel takes
  the channel of the lowest-priority band that has one, with the same retune and padding.
- That band then waits like any refused band and retries on a new connection the next cycle.
- Web listeners are still never pre-empted (multi-receiver spec §7b.6). Only our own channels
  move between our own bands.

### 4.5 Timing

Scheduling leaves the timing tier alone: it is still the host clock. Each band that gets a
channel, new or retuned, syncs afresh on its first boundary, so no timing carries across a
retune and the median dt-guard needs no change. A band that stays keeps its timing as today.

### 4.6 Upload batcher

The batcher is told each band's periods from every window (the union), and expects a
scheduled band every 2-minute cycle while it is active. So every scheduled band must include
W2 or F2 in every window; config validation says so.

### 4.7 Status and logs

- The `N of M channels obtained` line keeps its form. M is the size of the active entry.
- `get_status()` gains `schedule`:
  - the active entry's `at` and its resolved UTC instant;
  - the next change's effective boundary;
  - bands active, bands idle, and bands waiting for a slot.
- At each change, one INFO line: `schedule: <at> (hh:mmZ) at hh:mmZ: +160 +630 -15 -10;
  retuned 2, opened 0, closed 0`.
- The day's resolved table is logged at start and at each midnight in the schedule's zone. A wrong grid or zone
  shows up there before it costs a night.

## 5. What does not change

- Decode, spot rows, noise rows and uploads: an idle band simply produces no rows.
- The Kiwi protocol subset: retune is the same `SET mod=... freq=` that `_configure` sends.
- radiod sources: they have every band all day and need no schedule. The `[[source.schedule]]`
  key is rejected on a radiod source.

## 6. Moving a WsprDaemon Kiwi site (wd-to-sigmond.sh)

For each `KIWI_*` receiver in RECEIVER_LIST:

- Collect every WSPR_SCHEDULE entry that names it, directly or through a `MERG_*` receiver
  that lists it (ON5KQ names its Kiwis only through MERG_). Each WD entry becomes one
  `[[source.schedule]]` entry, keeping its `at` text.
- A window where the Kiwi is not named becomes `bands = []`.
- Each band keeps its per-window modes, copied as written. A WD band with no modes gets
  `W2`, WD's default.
- `timezone` is left out, so the host's zone applies, as it did in WD. `grid` becomes the
  receiver's grid.
- `channels` becomes the largest window. Warn if the Kiwi's `/status` reports fewer
  users_max.
- One Kiwi under two WD names, as with Ron's `KIWI_FLORES` and `KIWI_FLORES_LF`, is not
  converted. Report it and stop: it needs the per-band settings feature.

## 7. Tests and trials

Unit tests, on fake time through the existing `clock` and `channel_factory` hooks:

- shared bands get no command at a change;
- the retune lands at B − lead, and the arriving band's first cycle is whole, with its gap
  flagged;
- the long-window rule: an F15 band leaving at :50 waits until :00, and an F30 band leaving at
  :40 waits until :00;
- the wrap before the first entry, and `bands = []`;
- sunrise/sunset against the NOAA table for three grids, one of them polar;
- a DST change with `timezone`;
- priority reassignment after a refused connection;
- channels validation against the largest entry.

Trials:

1. **Lab Pi, Kiwis .85/.86 (no antenna).** A schedule that changes every 10 minutes for 6
   hours. Check that:
   - every WAV is 1,440,000 frames;
   - no cycle is missing on either side of a change;
   - measure the settle time from the S-meter and audio RMS across each retune, since with no
     antenna there is no signal to watch.
2. **KPH3 (Kiwi72).** A real day/night schedule, for example 2200/630 from sunset−01:00 to
   sunrise+01:00 and 40/30 by day. Compare spot counts for the night windows with the fixed
   schedule of the week before.
3. **Parity with WsprDaemon** before ON5KQ moves, as spec §10 asks: a site where WD and
   wspr-recorder can share a Kiwi with the same schedule. W7WKR-K1 is the natural candidate:
   one Kiwi, a sunrise/sunset schedule, not a Pi. But its Kiwi showed users 1/1 on
   2027-01-02, so check that a second client can get a channel there first.

## 8. Rob's decisions (2027-01-02)

1. Modes are settable per window, in WD's `band,MODE:MODE` form.
2. Times default to the host's local zone, with `timezone = "UTC"` (or any zone) as the option.
3. A change waits for the longest stopping long-mode window to end.
4. Priority is the order of bands in the entry.

## 9. As built (wspr-recorder, 2027-01-02)

Five draft PRs, reviewed by Michael:

| Part | PR | What |
|---|---|---|
| 1 | #15 | `kiwi_schedule.py` (parsing, sunrise/sunset, day resolution, boundaries) and config checks |
| 2 | #16 | `KiwiChannel.retune`/`rebind`, `BandRecorder.pad_to_minute_end`, `ChannelSink.pad_to_minute_end` |
| 3 | #17 | `BandRecorder.set_modes` (modes that change at an epoch), `ring_modes` |
| 4 | #18 | the scheduler in `KiwiSourceManager`, the batcher's from-epoch drop, `__main__` wiring |
| 5 | this | docs: KIWISDR.md, CONFIG.md, this section |

The first draft planned six parts: it had a slot refactor and a dt-guard change, and §4.3
says why neither was needed.

Still to do:

- The three trials in §7, starting with the lab Pi, which also measures the settle time
  against the 3 s lead.
- sigmond: `[[receiver.schedule]]` and rendering, with the Phase 4c Kiwi receiver work.
- wsprdaemon: the wd-to-sigmond.sh converter (§6).
