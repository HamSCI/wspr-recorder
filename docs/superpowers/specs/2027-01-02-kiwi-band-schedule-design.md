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
  entry asks for, the earlier bands get them (§4.5).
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

### 4.3 Channels follow slots, not bands

This is the main change to kiwi_source.py. Today a `_Band` owns its `KiwiChannel`, its
resampler and its sample counter (`KiwiStreamQuality`, the synthetic RTP timestamp). Split
that:

- A `_Slot` is one open Kiwi connection. It owns the `KiwiChannel`, the `StreamResampler`, the
  sample counter and the timing anchor (the sample-count to host-clock tie made at connect).
- A `_Band` keeps its sink (BandRecorder), its noise state and its producible flag, and points
  at a slot or at none.

BandRecorders are built for every band in the union at start. An idle one receives nothing
and costs only its buffers.

### 4.4 The change itself (retune)

At a change, with effective boundary B:

1. Bands in both sets keep their slots untouched. No command is sent, and their audio does not
   glitch.
2. Each slot freed by a leaving band is paired with an arriving band, in the new entry's
   priority order. At `B − HANDOVER_LEAD_S` the slot sends
   `SET mod=usb low_cut=1340 high_cut=1660 freq=<new>`. It is the same connection and the
   same Kiwi slot.
3. The sample counter runs on through the retune, so the arriving band inherits the slot's
   timing anchor. Its first cycle, starting at B, is recorded whole, with no re-anchor on the
   next minute (today a new connection anchors on the minute after its first audio).
4. The handover stretch is declared as a gap through `batch_gaps`, which already exists for
   lost audio:
   - for the leaving band: [B − lead, B);
   - for the arriving band: [B, B + settle), covering audio still in flight on the old
     frequency plus the filter's settling time.

   Noise and decoding treat the stretch as they treat any gap.
5. If more bands arrive than leave, the extra bands open new connections, as a reconnect does
   today: `RECONNECT_LEAD_S` before B, anchoring on B. If more leave than arrive, the extra
   slots close at B, which gives them back to web listeners.
6. At B the batcher is told:
   - leaving bands: `set_band_producible(False)`;
   - arriving bands: `set_band_producible(True, from_epoch=B)`.

   Both calls already exist.

`HANDOVER_LEAD_S` is 2 s to start with. A WSPR or FST4W-120 transmission occupies about +1 s
to +111 s of the cycle, so the last 8 s carry no signal for W2/F2. F5/F15/F30 windows end on
B too, and their last seconds are also tail; check this against jt9's FST4W timing. The real
settle time of a v1.902 Kiwi after a retune is not known. Measure it in the lab (§7) and set
`settle` from that, likely a few hundred ms.

### 4.5 Fewer channels than bands

This happens when the Kiwi refuses a new connection (`too_busy`), or a slot drops and the
retry is refused.

- The bands without a slot are always the **lowest** priority in the active entry.
- If a higher-priority band loses its slot, the slot of the lowest-priority band that has one
  is retuned to it at the next even minute (same handover as §4.4). The low-priority band then
  waits for a slot like any refused band, and is retried once a cycle as today.
- Web listeners are still never pre-empted (spec §7b.6). We only move our own slots between
  our own bands.

### 4.6 Timing

Scheduling leaves the timing tier alone: it is still the host clock, tied at connect.

- A slot keeps one anchor across its retunes. So a silent short-audio step on that connection
  (the KPH3 dt steps) now carries across a band change instead of being cleared by a
  reconnect. The median dt-guard already re-anchors per recorder. After a retune it must
  judge the slot's timeline, not restart its count from zero for the arriving band.
- Simplest: the guard's re-anchor acts on the slot (it resets the slot's anchor), and every
  band on that slot picks it up.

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

## 9. Implementation plan

Six wspr-recorder draft PRs, each small enough to review alone, each leaving main working.
Then trials, then the sigmond and WD pieces.

| # | Repo | PR | Behaviour change |
|---|---|---|---|
| 1 | wspr-recorder | `kiwi_schedule.py`: parse entries and `band,MODES` tokens; NOAA sunrise/sunset; resolve a day in a zone (DST rules); compute the effective boundary (§4.2). config.py accepts and validates `[[source.schedule]]`, `grid`, `timezone`; rejects it on radiod sources. Pure functions, unit tests. | None: parsed, not used yet |
| 2 | wspr-recorder | Slot refactor in kiwi_source.py (§4.3): `_Slot` owns channel, resampler, sample counter, anchor; `_Band` points at a slot. `KiwiChannel.retune(freq)` sends the `SET mod=...freq=` line. | None: all existing tests pass unchanged |
| 3 | wspr-recorder | BandRecorder takes a mode list that changes at an epoch: `set_modes(modes, at_epoch)`; ring sized for the union of modes; a started long mode waits for its next window; confirm no partial long window is decoded. | None without a schedule |
| 4 | wspr-recorder | The scheduler in KiwiSourceManager (§4.4, §4.5, §4.7): changes at B, retune with the handover gaps, anchor carried to the arriving band, extra slots opened or closed, batcher told, priority reassignment, day re-resolve, status and log lines. Fake-time tests from §7. | Schedules work |
| 5 | wspr-recorder | dt-guard re-anchors the slot, not just the band (§4.6). | Only after a retune |
| 6 | wspr-recorder | docs/KIWISDR.md: schedule section; drop "No band scheduling yet". | Docs |

Trials, in order:

1. **Lab Pi (.85/.86), from a branch build.** 10-minute schedule for 6 h: WAV frame counts,
   no missing cycles around a change, settle time measured and `settle` set from it. Mine to
   run; the lab Pi is ours.
2. **KPH3 (Kiwi72).** A day/night LF schedule for a few days against the fixed week before.
   It is a software change on KPH, so I ask you before deploying.
3. **WD parity** on a shared Kiwi, W7WKR-K1 if a second channel is free there (ask Dick
   first).

After that:

- **sigmond:** `[[receiver.schedule]]` keys and rendering, with the Phase 4c Kiwi receiver
  work (today sigmond refuses every Kiwi receiver). A draft PR per your PR-only rule for main.
- **wsprdaemon:** the wd-to-sigmond.sh converter (§6), including MERG_ expansion for ON5KQ.
  WD is pushed to master, so I ask before pushing.
- **ON5KQ** moves only after parity, per the spec.

Who builds: code work on Sigmond normally goes through Michael and the B3-dev session. This
plan can go to him as it stands, or I can write the wspr-recorder PRs and send each to him for
review.
