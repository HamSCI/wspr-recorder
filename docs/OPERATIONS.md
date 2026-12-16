# Operations guide

Running wspr-recorder day-to-day: starting/stopping, reading logs,
verifying recording health, troubleshooting.

## Service control

```bash
sudo systemctl start    wspr-recorder@<radiod_id>
sudo systemctl stop     wspr-recorder@<radiod_id>
sudo systemctl restart  wspr-recorder@<radiod_id>
sudo systemctl status   wspr-recorder@<radiod_id>

# All instances:
sudo systemctl restart 'wspr-recorder@*'
```

The canonical unit ([systemd/wspr-recorder@.service](../systemd/wspr-recorder@.service))
is `Type=notify` with `WatchdogSec=180`, `MemoryMax=4G`, and
`MALLOC_ARENA_MAX=2`. Restarts always with `RestartSec=5`. `install.sh`
installs this unit by symlink; pre-contract installs that left behind
a non-templated `/etc/systemd/system/wspr-recorder.service` are
cleaned up automatically on the next `install.sh` run.

After repeated start failures systemd will give up
(`StartLimitBurst=10` over `StartLimitIntervalSec=300`):

```bash
sudo systemctl reset-failed wspr-recorder@<radiod_id>
```

## Logs

The process log goes to the systemd journal — the unit sets
`StandardOutput=journal` (sigmond standard). There is no separate
`/var/log/wspr-recorder/<instance>.log` file; `journalctl` is the
single source.

| Stream | Location | Notes |
|---|---|---|
| Process log | `journalctl -u wspr-recorder@<id>` | All daemon output (`StandardOutput=journal`). `SyslogIdentifier=wspr-recorder@<id>`. |
| Status JSON | `<output_dir>/status.json` | Refreshed every 60 s; mirrors IPC `status`. |

`/var/log/wspr-recorder/` still exists (the unit `mkdir`s it and lists
it in `ReadWritePaths`) but the daemon does not write a log file
there.

Useful filters:

```bash
journalctl -fu wspr-recorder@bee3 | grep -E 'Stream|sync|memprofile'
journalctl -u wspr-recorder@bee3 --since today | grep -E 'spots|noise|hs-uploader'
journalctl -fu wspr-recorder@bee3 | grep -E 'READY|sd_notify|watchdog'
```

## Monitoring via `wspr-ctl`

`wspr-ctl` ([wspr_ctl.py](../wspr_recorder/wspr_ctl.py)) speaks the
Unix-socket JSON-RPC at `/run/wspr-recorder/control.sock`.

```bash
wspr-ctl ping                   # {"pong": true}
wspr-ctl health                 # exit 0 healthy, 2 unhealthy
wspr-ctl decode-health          # cycles the decoders did not finish in time (exit 2 if any were lost)
wspr-ctl impulse-noise          # bands where a noise blanker would help
wspr-ctl status                 # full status (uptime, bands, timing, exec queue)
wspr-ctl timing                 # chrony/hf-timestd source + tier
wspr-ctl bands                  # per-band: ssrc, synced, ring minutes, packets, periods
wspr-ctl band 20                # one band's full stats
wspr-ctl config                 # config summary
wspr-ctl methods                # list registered IPC methods
wspr-ctl -c status              # compact (one-line) JSON
wspr-ctl call <method> '{...}'  # raw call
```

`health` exits 2 if unhealthy. `issues` fields to look for:

- `"Not running"` — daemon still starting or crashed.
- `"No active channels"` — `ReceiverManager.check_health()` failed;
  usually radiod/mDNS.
- `"Executor backlog high: N queued"` — WAV-write pool can't keep up;
  almost always disk-I/O or CPU contention.

## Recording health indicators

### Per-band `wspr-ctl bands` fields

| Field | Meaning |
|---|---|
| `synced` | Sync strategy has located a minute boundary. `false` for up to ~1 minute after start, then persistently `false` means the strategy can't agree with incoming samples. |
| `ring_minutes` | Full minutes currently resident in the ring. Grows to `max_period/60 + 2` at steady state. |
| `current_minute_sample_count` | Samples accumulated into the in-progress minute. Should advance monotonically toward 720 000 then roll over. |
| `packets_received` / `periods_emitted` | Monotonic counters; `periods_emitted` should tick at every configured cadence (W2 → every 2 min, F30 → every 30 min). |

### Stream quality

`StreamQuality` counters are threaded from ka9q-python into
`BandRecorder` and exposed in `wspr-ctl status` under each band. Key
fields: `batch_gaps` (RTP sequence gaps filled with zeros),
`packets_out_of_order`, `rtp_sync_wraps`. Non-zero gaps recorded in
the ring are rebased into the per-WAV JSON sidecar's `gaps` list and
reduce `completeness_pct`.

## Validating and inventorying

```bash
wspr-recorder validate --json
wspr-recorder inventory --json
wspr-recorder version --json
```

These subcommands keep stdout pristine for `jq` (logs go to stderr
only). Exit 0 on `validate` iff no `severity: fail` issues. Shape
documented in [SIGMOND-CONTRACT.md](SIGMOND-CONTRACT.md).

Example:

```bash
wspr-recorder validate --json | jq '.issues[] | select(.severity=="fail")'
wspr-recorder inventory --json | jq '.instances[0] | {radiod_id, ka9q_channels, modes}'
```

## Output layout

```
/dev/shm/wspr-recorder/
├── status.json
├── 20/
│   ├── 20260415T012000Z_14095600_usb_120.wav
│   ├── 20260415T012000Z_14095600_usb_120.json
│   └── ...
├── 630/
│   ├── 20260415T013000Z_474200_usb_1800.wav  # F30 every 30 min
│   └── ...
```

Each WAV has a matching `.json` sidecar with `frequency_hz`,
`band_name`, `period_seconds`, `samples`, `start_rtp_timestamp`,
`gaps`, `completeness_pct`, `int16_scale`, `float32_peak`, `timing`,
and `decode_modes`. In recorder-only mode an external consumer reads
the sidecar to decide which decoder(s) to run; in full-pipeline mode
the recorder consumes its own spool.

In full-pipeline mode (`WD_DECODE_VIA_DB=1`) each band directory also
contains a hidden `.phase2/` work_dir holding the in-process
decoder's per-band `ALL_WSPR.TXT` / hashtable artefacts and the
wsprd-friendly WAV symlinks.

Writes are atomic: `.<name>.tmp` followed by `rename()`, so readers
never see partial WAVs.

## Decode and upload pipeline (full-pipeline mode)

When `WD_DECODE_VIA_DB=1` is set in the unit's env, every cycle's WAV
is decoded in-process and the spots land in sigmond's SQLite sink:

```bash
# spots written this hour:
sqlite3 /var/lib/sigmond/sink.db \
  "SELECT count(*) FROM wspr_spots WHERE time > strftime('%s','now','-1 hour')"
# per-cycle noise rows:
sqlite3 /var/lib/sigmond/sink.db "SELECT count(*) FROM wspr_noise"
```

The journal logs one line per cycle, e.g.
`cycle UTC 20:52 → 24 spots in wspr.spots` and a per-band
`<band> <mode>: N spots → cycle batcher` line.

When `WSPR_USE_HS_UPLOADER=1` is also set, the in-process uploader
ships those rows upstream. Watch its progress:

```bash
journalctl -fu wspr-recorder@<id> | grep hs-uploader
```

The uploader keeps per-pipeline watermarks under `/var/lib/hs-uploader`.
If uploads stall, check that pipeline's watermark store and the
journal for SFTP / HTTP errors. The uploader is non-fatal — if it
fails to start (missing `WD_RECEIVER_CALL`/`GRID`, `hs-uploader` not
installed, no SFTP servers) the recorder logs the reason and keeps
recording.

## Common failure modes

### "Failed to resolve `<host>-status.local`" / no channels appear

Avahi can't see the radiod. Check:

```bash
systemctl is-active radiod@<id>
avahi-resolve -n <host>-status.local
ip maddr show                  # confirm the host joined the mcast groups
```

### `synced=false` persists beyond startup

`SyncStrategy` cannot align minute boundaries. Causes:

- Clock is way off (> 1 s) and `authority != "rtp"`. Check `chronyc tracking`.
- `authority = "rtp"` but radiod's stream is actually clock-driven —
  the single wall-clock correlation at startup landed in the wrong
  minute. Set `authority = "auto"` or fix radiod's timing source.
- Sample rate mismatch — `channel_defaults.sample_rate` must equal
  the radiod preset's actual rate; otherwise 720 000 samples ≠ 60 s.

### `decode backlog STUCK` / `decode backlog GROWING` (log and `wspr-ctl health`)

The decode-backlog monitor (`backlog_monitor.py`) samples the decoder
pool once a minute and judges it two ways:

- **STUCK** — the oldest queued decode has waited longer than
  `WSPR_BACKLOG_WARN_WAIT_SEC` (default 120 s, one W2 period). One
  cycle's work was not drained within a cycle, so the queue can only
  grow from here.
- **GROWING** — the queue is at least `WSPR_BACKLOG_FLOOR` deep
  (default: the worker count) and has grown, never shrinking, across
  `WSPR_BACKLOG_GROW_SAMPLES` samples (default 5, i.e. 5 minutes).

The spike at :00 and :30, when every cadence emits at once, trips
neither. A WARNING is logged on entry, repeated every 10 minutes while
it persists, and an INFO line marks recovery; `status.json` and
`wspr-ctl health` carry the latest assessment under `decode_backlog`.

Causes: CPU contention (another process saturating a core
wspr-recorder is pinned to — see `run_isolated.sh`), a decoder clock
cap set too low (the wsprdaemon K6FOD case: a 1.4 GHz cap starved the
decoders and 3600 files piled up unnoticed), `Nice=5` being
overridden, or wsprd / jt9 decodes running long in full-pipeline mode.

### A band stops keeping up: `wspr-ctl decode-health`

A decode that runs longer than its cycle is **not** a fault. Decode jobs
are triggered by the audio being available, never by a clock:
`band_recorder` emits a slot the moment
`leading_off >= start_off + n_samples` and walks its `_slot_next_utc`
cursor forward one period at a time, so a late emitter emits every
pending slot in order; `_dispatch_request` submits without blocking, and
`PriorityDecodePool` runs short periods ahead of long ones. The :00 and
:30 waves, where F5+F15+F30 come due together on every band, drain by
themselves.

The decode-health ledger (`decode_health.py`) records what happens when
they don't. `wspr-ctl decode-health` prints it (`--hours N`, `--json`):

- **BEHIND** — a band has been at least `WSPR_DECODE_LATE_SEC` (120 s,
  one W2 cycle) behind for `WSPR_DECODE_SUSTAIN_CYCLES` (5) decodes in a
  row *and* has made no net progress over that run. Logged ERROR once
  per episode, reminder every 5 cycles. A burst that is draining —
  lateness falling cycle over cycle — never trips it, however late it
  started.
- **CAUGHT_UP** — a late run ended by itself; says how long it lasted
  and how far behind it got. A transient leaves a record, never an
  error.
- **KILLED** — wsprd / jt9 was killed by its timeout, so that mode
  reported no spots for that cycle. A definite lost cycle.
- **DROPPED** — the cycle was never decoded: its audio was no longer
  resident in the ring (a slid short slot, or a deferred F15/F30 slice
  evicted before its host-wide slot came free).
- **LATE** — one late start. Recorded, never alarmed on its own; it is
  what the BEHIND rule is computed from.

`late` — the seconds from "audio complete" to "decode started" — is the
backlog in seconds, per band. `wspr-ctl health` goes unhealthy while a
band is in a BEHIND episode or a cycle has been lost in the last hour.
Events are appended to `decode-health.jsonl` in the state directory
(`/var/lib/wspr-recorder` under systemd), so the history survives a
restart and `wspr-ctl decode-health` still reports after a crash, when
the socket is gone. `WSPR_DECODE_HEALTH=0` disables the ledger.

The decoder's wall-clock kill scales with the slot: 110 s for the
2-minute modes, which really are racing the next cycle, and
`WSPR_LONG_DECODE_TIMEOUT_SEC` (default 300 s) for F5/F15/F30, which are
not — killing an F30 jt9 at 110 s threw away a decode that had 30
minutes of headroom, and did it silently.

wsprdaemon carries the same rule and the same names in
`wd-decode-health.sh`, reported by `wsprdaemon.sh -b` (`wdb`), so one
report reads the same on either system.

### A band has impulse noise: `wspr-ctl impulse-noise`

Power-line and switching noise arrives as short pulses that raise the
noise `wsprd` sees. Each 2-minute WAV is checked for it
([impulse_noise.py](../wspr_recorder/impulse_noise.py)): `ratio` is
RMS over the median sample size (plain noise 1.48), and `gain dB` is
what zeroing the pulses would win. A band raises one WARNING when 10 of
its last 15 cycles reach both 2.0 and 2 dB, and clears at 3 or fewer.
It is listed under `advisories` in `wspr-ctl health`, which stays
healthy: this is advice, and the recorder does not blank anything.

If the pulses repeat at 100 or 120 Hz, look for mains-powered equipment
near the antenna or feed line first. On a KiwiSDR, try its noise
blanker. ka9q-radio's `blank=` acts only on full-scale ADC samples, so
it will not remove weaker pulses.

`WSPR_IMPULSE_ALERT=0` turns the check off; `WSPR_IMPULSE_RATIO` and
`WSPR_IMPULSE_GAIN_DB` change the thresholds.

### RSS grows steadily, Python heap flat

Glibc malloc-arena fragmentation. The templated unit sets
`MALLOC_ARENA_MAX=2` for this reason (see
[systemd/wspr-recorder@.service](../systemd/wspr-recorder@.service)
lines 19-26 for the full profiling note). If you installed the
simpler `install.sh`-generated unit, add that env var manually or
switch to the templated unit.

### Service in `failed` with `result 'watchdog'`

`Type=notify` timed out at `WatchdogSec=180`. The main loop stopped
calling `sd_notify(WATCHDOG=1)`. Look in the process log for the
last activity before the kill. Common causes: a blocking stderr
drain in an external process, or an `asyncio` deadlock. Reproduce
with `--memprofile` (see below).

### `StreamQuality` shows rising `batch_gaps`

RTP packets are being dropped on the wire. Check NIC errors
(`ethtool -S`), switch igmp-snooping state, and whether the host is
multicast-reachable from radiod. A handful of gaps at startup is
normal as the PacketResequencer buffer primes.

## Memory profiling

Run the daemon under tracemalloc to hunt leaks:

```bash
sudo -u wsprrec /opt/wspr-recorder/venv/bin/wspr-recorder \
    -c /etc/wspr-recorder/config.toml --memprofile
```

Every 60 s it logs the top 15 growth allocators vs. a baseline
captured at t=60 s, plus `current_mb` / `peak_mb` / `executor_backlog`.
Totals also appear under `tracemalloc` in `wspr-ctl status`.

## Inspecting a WAV

```bash
python3 - <<'EOF'
import wave, math, struct
w = wave.open('/dev/shm/wspr-recorder/20/20260415T012000Z_14095600_usb_120.wav')
n = w.getnframes(); raw = w.readframes(n)
s = struct.unpack(f'<{len(raw)//2}h', raw)
print(f'frames={n} rate={w.getframerate()} peak={max(abs(x) for x in s)} '
      f'rms={math.sqrt(sum(x*x for x in s)/n):.1f}')
EOF
```

Peak should be near 32 767 (peak-normalized). Large deviations
suggest `float32_peak` was clamped — check the sidecar.
