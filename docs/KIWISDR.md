# KiwiSDR sources

A `[[source]]` with `kiwisdr = "host[:port]"` makes wspr-recorder record
from a KiwiSDR instead of a radiod. Each band gets its own Kiwi audio channel
(a WebSocket), and WSPR and FST4W are decoded from the same 12 kHz audio.
Without a schedule the bands are fixed: every `[[band]]`, all day. With a
[band schedule](#band-schedule) the bands change at set times, so a day can
cover more bands than the Kiwi has channels. FT8 and FT4 are not available on a Kiwi,
because they need frequencies a WSPR-tuned channel does not cover; config
validation rejects them.

## Configuration

```toml
[[source]]
kiwisdr = "10.22.23.70:8073"
channels = 4
password = ""
label = "lab Kiwi"
# key = "kiwisdr:10.22.23.70:8073"
# noise_offset_db = 0.0
```

| Key | Meaning |
|---|---|
| `kiwisdr` | `host` or `host:port`; port defaults to 8073. Selects the Kiwi source kind. |
| `channels` | Required, a positive integer: the audio channels this source may use. Without a schedule, config is rejected if there are more `[[band]]` entries than `channels`; with one, if any schedule entry names more bands than `channels`. |
| `password` | Optional Kiwi user password; empty by default. |
| `label` | Free-text label. |
| `key` | Optional. `key=` is accepted; the default is `kiwisdr:<host>:<port>`. It names the source in logs, status and `rx_source`. |
| `noise_offset_db` | dB added to the noise row's levels; default 0.0 (see Known limits). |
| `grid` | Maidenhead locator, 4 or 6 characters. Needed only when a schedule entry uses `sunrise` or `sunset`: they are computed at the square's centre. |
| `timezone` | Zone for the schedule's `HH:MM` entries. Default: the host's own zone, as in wsprdaemon. `"UTC"` or any IANA name (`"Europe/Brussels"`) overrides it. |

## "N of M channels obtained"

Every cycle the source logs `kiwisdr:<host>:<port>: N of M channels obtained`
(`get_status()` carries the same two numbers). M is the number of bands; N is
how many Kiwi channels are connected. A band without a channel is skipped, and
the others keep recording.

The Kiwi may refuse a channel:

* `too_busy` (also `down`, `redirect`): the Kiwi has no free channel for us.
  Web listeners are never pre-empted. The band is retried each cycle.
* `badp`: a refusal code. **Only `badp=1` is a password fault.** It is logged
  as a configuration error and retried hourly. Every other code (for example
  `badp=5`, multiple connections from the same IP) is retried each cycle.

## Kiwi admin limit on API connections

The Kiwi admin page limits non-browser (API) connections (`ext_api`).
wspr-recorder's channels are API connections. The lab Kiwi allowed only 4, so
the bands you configure must fit within that limit; setting `channels` higher
does not raise it. Check the Kiwi's admin settings if you get fewer channels
than bands.

## Timing

Timing is the host clock, correlated when each channel connects; no GPS or
hf-timestd authority is used. WAV sidecars say host-clock only. The Kiwi
reports its own sample rate (about 12000 Hz): audio is resampled to exactly
12000 Hz, or passed through when the rate is within 0.001 Hz of 12000.

## Reconnects

A dropped channel (or one silent for 10 s) loses the cycle in progress. The
reconnect is attempted about 10 s before the next even minute, so the next
cycle records whole. The outage is not charged to that next cycle: it is
logged and counted in `get_status()` (`outage_count`, `outage_missing_s` per
channel).

## Band schedule

`[[source.schedule]]` entries under a Kiwi `[[source]]` pick which bands record
when. The syntax is wsprdaemon's WSPR_SCHEDULE, so a converted schedule reads
the same.

```toml
[[source]]
kiwisdr  = "192.168.1.141:8073"
channels = 7
grid     = "CN97uj"

[[source.schedule]]
at    = "sunrise-01:00"
bands = ["630,W2:F2:F5", "80", "60", "40", "30,W2:F2:F5", "20,W2:F2:F5", "17"]

[[source.schedule]]
at    = "sunrise+01:00"
bands = ["40", "30", "20", "17", "15", "12", "10"]

[[source.schedule]]
at    = "sunset+01:00"
bands = ["630", "160", "80", "60", "40", "30", "20"]

# Every band any entry names needs its [[band]] block, as today.
```

| Key | Meaning |
|---|---|
| `at` | `HH:MM` (in `timezone`), or `sunrise` / `sunset` with an optional `+HH:MM` / `-HH:MM`. |
| `bands` | The bands to record from then on, in priority order. Each token is a band name (`"20"`, `"80eu"`, `"630"`) or a frequency in Hz, optionally followed by modes for this window: `"30,W2:F2:F5"`. A band without modes uses its `[[band]]` modes. `bands = []` records nothing in that window. |

Rules:

* Before the day's first entry, the latest earlier entry holds (the previous day's last one).
* Each band must have a `[[band]]` block, and every scheduled band must run W2 or F2 in every
  window: the upload batcher expects it every 2-minute cycle.
* Where the sun does not rise or set that day, a sunrise/sunset entry is skipped for the day.
* A wall time the spring-forward gap skips moves forward by the gap (02:30 becomes 03:30). A
  time the fall-back hour repeats takes its first occurrence.
* A schedule on a radiod source is rejected.

### When a change takes effect

A change lands on an even minute that also ends the window of every mode it stops: the next
even minute when only W2/F2 stop, the next multiple of 10 minutes when F5 stops, and the next
:00 or :30 when F15, W15 or F30 stop. So no cycle or FST4W window is cut. A mode that starts
begins at its own next window; a partial FST4W window is never decoded.

### What happens at a change

* 10 s before the boundary, arriving bands that won't get a retuned channel open new ones.
* 3 s before the boundary, each leaving band's channel is **retuned** to an arriving band.
  It is the same connection and the same Kiwi slot, so a web listener can't take the slot in
  between. The arriving band syncs on the boundary and records that cycle whole. Bands that
  stay are not touched; only their modes change, if the entry says so.
* At the boundary, leaving bands that still hold a channel close it. Each leaving band's last
  3 s are padded with silence (recorded as a gap) so its last cycle decodes. WSPR and
  FST4W-120 transmissions end about 111.6 s into the cycle, so nothing is lost.

When the Kiwi gives fewer channels than an entry asks for, the bands listed first get them.
Just before each cycle, a waiting higher-priority band takes the channel of the
lowest-priority band that has one; that band retries the next cycle. Web listeners are never
pre-empted.

Logs and status:

* `schedule entry '<at>' in force: <bands>` at start;
* `schedule entry '<at>' (at HH:MMZ) takes effect at HH:MMZ: +630 -15 ...` when a change is
  taken up;
* `channel retuned 20 -> 630 for HH:MMZ` and `<band>: last 3.0 s of the cycle padded`.

`get_status()["schedule"]` holds the entry in force, the zone, the next change, any pending
boundary, and the active, idle and waiting bands. `N of M channels obtained` counts the
entry in force.

The design is in
[superpowers/specs/2027-01-02-kiwi-band-schedule-design.md](superpowers/specs/2027-01-02-kiwi-band-schedule-design.md).

## Known limits

* A schedule change takes effect at the next restart after the config is edited.
* The 3 s retune lead assumes the Kiwi's audio latency is under 3 s; not yet measured.
* No IQ-mode GPS timestamps; timing is the host clock.
* The noise calibration offset is 0.0 until a parity run with a real antenna.

## Lab results, 2026-11-22

AI6VN-2 with the lab Kiwi (KiwiSDR 1 v1.902), no antenna, manual gain 60,
21:57:30-23:58:10Z:

* 54-57 cycles per band.
* 181 WAV headers, all 12000 Hz x 1,440,000 frames.
* Cycle completion within -0.212..+0.090 s of the boundary over 2 h: no
  measurable drift.
* 0 spots, as expected with no antenna; `adc_ov` = 0.
* A forced disconnect at 22:41:00Z on 20 m reconnected at 22:41:50; only the
  22:40 cycle was lost.
* Unplanned, 23:15:17Z: the Kiwi closed all 4 connections (no reboot). 40 m
  and 30 m were back the next cycle; 80 m at 23:18 and 20 m at 23:20, after
  "no handshake within 10 s" retries.

### No-antenna noise baseline

| Band | rms dBm | fft dBm |
|---|---|---|
| 80 m | -102.8 | -102.0 |
| 40 m | -103.3 | -101.9 |
| 30 m | -102.2 | -101.0 |
| 20 m | -100.7 | -99.7 |
