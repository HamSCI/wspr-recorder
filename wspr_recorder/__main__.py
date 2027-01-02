#!/usr/bin/env python3
"""
wspr-recorder main entry point.

Records WSPR audio from ka9q-radio RTP streams to WAV files.
"""

import argparse
import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
import threading
import time
import tracemalloc
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np

from .config import (
    Config, extract_reporter_id, freq_to_band_name, load_config,
    NoOwnConfig, resolve_config_path, placeholder_status_addresses,
    RADIOD_STATUS_PLACEHOLDER,
)
from .receiver_manager import ReceiverManager, ChannelState, ChannelSink
from .kiwi_source import KiwiSourceManager
from .band_recorder import BandRecorder, GapEvent, DecodeRequest
from .wav_writer import WavWriter
from .timing_service import TimingService
from .ipc_server import IPCServer
from .decode_mode import DecodeMode
from .decoder import DecoderRunner, decoders_read_float, wav_format_tag
from .carrier_archive import CarrierArchive, purge as carrier_archive_purge
from .callsign_db import CallsignDB
from .spot_sink import SpotSink, CycleBatcher, resolve_reporter_identity
from .noise import compute_noise, read_wav_mono_float, overload_delta
from .timing_guard import (
    DtGuardConfig, cycle_dt_consensus, dt_guard_evidence, dt_guard_step,
    WallClockGuardConfig, wallclock_guard_evidence, wallclock_guard_step,
)
from ka9q.recovery_ladder import RecoveryAction, RecoveryLadder
from .hs_uploader_shim import WsprUploaderHs
from .backlog_monitor import BacklogMonitor
from .decode_health import HEALTH as DECODE_HEALTH
from .impulse_noise import IMPULSES, measure_impulses

logger = logging.getLogger(__name__)


class _ProgressGate:
    """Decide whether to pet the systemd watchdog from a data-path progress
    signal, so a *wedged* (not crashed) daemon stops pinging and gets
    restarted while a healthy-but-idle one keeps pinging.

    ``update(progress, now)`` returns True to ping, False to withhold.
    Withholds only after the progress counter has stalled past ``stall_sec``;
    enforcement begins once progress has advanced at least once.  A separate,
    longer ``startup_grace_sec`` covers the never-progressed (dead-from-start)
    case without false-firing during slow provisioning.  ``progress is None``
    means unknown -> always ping (fail-safe: uncertainty never withholds).
    """

    def __init__(self, stall_sec, startup_grace_sec=None):
        self._stall = stall_sec
        self._startup_grace = (
            startup_grace_sec if startup_grace_sec is not None
            else stall_sec * 2
        )
        self._last = None
        self._last_advance = None
        self._seen = False
        self._start = None

    def update(self, progress, now) -> bool:
        if self._start is None:
            self._start = now
        if progress is None:
            return True
        if self._last_advance is None:
            self._last = progress
            self._last_advance = now
        if progress != self._last:
            self._last = progress
            self._last_advance = now
            self._seen = True
        if self._seen:
            stalled = (now - self._last_advance) > self._stall
        else:
            stalled = (now - self._start) > self._startup_grace
        return not stalled


def _radiod_is_local(status_address: str, conf_dir: str = "/etc/radio") -> bool:
    """True when this recorder's radiod runs on THIS host.

    A local radiod instance is configured via
    ``<conf_dir>/radiod@<instance>.conf`` (and appears as a local
    ``radiod@<instance>.service``); a remote receiver (bee1 etc.) has
    neither here.  The instance is the status address with its
    ``-status.local`` suffix stripped — e.g. ``B4-100-rx888mk2-status.local``
    → ``radiod@B4-100-rx888mk2.conf``.  (Retained as a general local/remote
    discriminator; the wall-clock skew monitor it once gated has been
    replaced by BandRecorder's tier-sourced integrity alarm.)
    """
    addr = (status_address or "").strip()
    if not addr:
        return False
    inst = addr
    for suffix in ("-status.local", ".local"):
        if inst.endswith(suffix):
            inst = inst[: -len(suffix)]
            break
    if not inst:
        return False
    return Path(conf_dir, f"radiod@{inst}.conf").exists()


class _EpisodeGuard:
    """For one waiting episode: quiet the per-try log lines, pet the watchdog.

    Per-try records at or below ERROR from ka9q and from the client's
    receiver manager are dropped, so an outage logs the episode's one
    WARNING and one INFO and nothing between.  A thread sends WATCHDOG=1
    every half WATCHDOG_USEC (floor 1 s), because provisioning against a
    radiod that resolves but stays silent blocks for up to two minutes
    with no chance to pet from the caller.  A missing, zero or negative
    WATCHDOG_USEC means no petting.  Call start(), then stop() in a finally.
    """

    class _Drop(logging.Filter):
        def filter(self, record):
            return record.levelno > logging.ERROR

    def __init__(self, notify, logger_names):
        self._notify = notify
        self._names = tuple(logger_names)
        self._filter = self._Drop()
        self._stop = threading.Event()
        self._thread = None
        try:
            usec = int(os.environ.get("WATCHDOG_USEC", "0"))
        except ValueError:
            usec = 0
        self._period = max(1.0, usec / 1_000_000 / 2) if usec > 0 else None

    def start(self):
        for name in self._names:
            logging.getLogger(name).addFilter(self._filter)
        if self._period is not None:
            self._thread = threading.Thread(
                target=self._pet, name="watchdog-pet", daemon=True)
            self._thread.start()

    def _pet(self):
        while not self._stop.wait(self._period):
            self._notify(b"WATCHDOG=1")

    def stop(self):
        for name in self._names:
            logging.getLogger(name).removeFilter(self._filter)
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None


class WsprRecorder:
    """
    Main WSPR recorder application.

    Coordinates:
    - ReceiverManager: radiod channel lifecycle via ka9q-python MultiStream
    - BandRecorder: per-band sample buffering + decode scheduling
    - WavWriter: file output
    """
    
    CLEANUP_INTERVAL = 300  # 5 minutes
    STATUS_INTERVAL = 60    # 1 minute
    HEALTH_CHECK_INTERVAL = 120  # 2 minutes - give time for packets to arrive
    STARTUP_GRACE_PERIOD = 180  # 3 minutes before health checks start
    MEMPROFILE_INTERVAL = 60  # tracemalloc snapshot cadence (seconds)
    MEMPROFILE_TOP_N = 15     # top allocators reported per snapshot
    
    def __init__(
        self,
        config: Config,
        memprofile: bool = False,
        *,
        reporter_id: Optional[str] = None,
    ):
        """
        Initialize WSPR recorder.

        Args:
            config: Loaded configuration
            memprofile: If True, enable tracemalloc and log top allocators
                periodically. See MEMPROFILE_INTERVAL / MEMPROFILE_TOP_N.
            reporter_id: Per-instance reporter identifier from sigmond's
                MULTI-INSTANCE-ARCHITECTURE.md §3 (e.g. ``AC0G-B1``).
                Passed to ``SpotSink`` so every spot row carries it;
                ``None`` in legacy single-instance deployments —
                ``SpotSink`` falls back to ``radiod_id`` so spot rows
                still have a meaningful identifier during the deprecation
                window.
        """
        self.config = config
        self._memprofile = memprofile
        self._memprofile_baseline: Optional[tracemalloc.Snapshot] = None
        self._reporter_id = reporter_id
        
        # Components
        # Dict keyed by SourceConfig.key — one ReceiverManager per
        # configured source.  Single-source deployments still produce
        # a one-entry dict; multi-source (multi-RX888 plan, phase 3a)
        # spawns one per [[source]] in config.toml.
        self.receiver_managers: Dict[str, ReceiverManager] = {}
        self.wav_writer: Optional[WavWriter] = None
        self.timing_service: Optional[TimingService] = None
        self.ipc_server: Optional[IPCServer] = None
        # Keyed by (source_key, ssrc) — SSRCs are only unique within a
        # single radiod's output, so two radiods can produce colliding
        # SSRCs.  Single-source deployments still get one entry per
        # SSRC (just paired with the synthesised source_key).
        self.band_recorders: Dict[Tuple[str, int], BandRecorder] = {}
        # Last cumulative radiod AD_OVER counter seen per (radiod_id, band),
        # so each cycle's overload_count is the delta over that 2-min window
        # (mirrors wsprdaemon decoding.sh's new_sdr_overloads_count).
        self._last_ad_over: Dict[Tuple[str, str], int] = {}
        # Last cumulative radiod output block-drop counter per (radiod_id,
        # band), so each cycle's drop count is the delta.  Output-path frame
        # loss (radiod CPU/cache contention) that input-side monitors miss.
        self._last_filter_drops: Dict[Tuple[str, str], int] = {}
        # External-truth timing guard (timing_guard.py): per-rx strike
        # counts for the cycle-dt re-anchor trigger.  None = disabled
        # (WSPR_DT_GUARD_SEC=0).
        self._dt_guard_cfg = DtGuardConfig.from_env()
        self._dt_guard_strikes: Dict[str, int] = {}
        #: One RecoveryLadder per rx, so a fault on one receiver never
        #: escalates another.  SHARED by both timing guards: they detect the
        #: same underlying fault (the RTP->UTC anchor is wrong), so either one
        #: reaching futility is the same conclusion and must not have to
        #: rediscover it separately.
        self._anchor_ladders: Dict[str, RecoveryLadder] = {}
        #: Last slot already judged by the wall-clock guard, per rx — that
        #: guard fires several times in a cycle when many bands offend.
        self._wallclock_ladder_slot: Dict[str, object] = {}
        # Wall-clock slot guard (timing_guard.py): catches GROSS anchor
        # faults (minutes off) with zero decodes, where the dt guard is
        # blind.  Stepped from decode-pool worker threads, hence the
        # lock.  None = disabled (WSPR_WALLCLOCK_GUARD_SEC=0).
        self._wallclock_guard_cfg = WallClockGuardConfig.from_env()
        self._wallclock_guard_strikes: Dict[str, int] = {}
        self._wallclock_guard_lock = threading.Lock()
        # hs-uploader pumps wspr.spots + wspr.noise → wsprdaemon.org
        # from in-process; the server forwards the spots to wsprnet.org
        # and pskreporter.info.  v3 Phase A absorbed this from
        # the standalone wd-upload-hs@.service; gated on
        # WSPR_USE_HS_UPLOADER=1 so operators opt in alongside
        # stopping the legacy unit.  None until run() builds it.
        self.uploader: Optional[WsprUploaderHs] = None

        # Pipeline v2 — DB-direct decode + SpotSink.  Off by default;
        # enabled by `WD_DECODE_VIA_DB=1` in the unit's env.  When off,
        # _on_period_complete behaves exactly as it did pre-v2 and the
        # legacy `wd-decode@*` bash chain is unchanged.  See
        # docs/PIPELINE-V2-DESIGN.md in wsprdaemon-client.
        self.callsign_db: Optional[CallsignDB] = None
        self.spot_sink: Optional[SpotSink] = None
        self.cycle_batcher: Optional[CycleBatcher] = None
        # band_name -> DecoderRunner; lazily built on first decode for
        # a given band so we don't pay the work_dir/hashtable setup
        # cost on bands with no slots completed yet.
        # Keyed by (rx_source, band_name).  Each source gets its own
        # DecoderRunner (and therefore its own ``.phase2`` work_dir +
        # hashtable.txt) — wsprd subprocesses across sources must not
        # share working state (multi-RX888 plan, phase 3c).
        self._decoders: Dict[Tuple[str, str], DecoderRunner] = {}

        # Thread pool for WAV writes + per-period decoder dispatch
        # (wsprd / jt9 subprocesses are spawned from inside this pool
        # by `_on_period_complete` → `_run_decoders_for`).
        #
        # This is a PRIORITY pool (decode_pool.py), not a plain FIFO
        # ThreadPoolExecutor: at a cycle boundary every enabled band's
        # decodes are submitted at once, and we want every 2-minute
        # decode (W2/F2) to run BEFORE any F5/F15/F30 — a W2 that
        # doesn't finish inside its ~110 s window is effectively lost.
        # The pool orders jobs by ``DecodeRequest.period_seconds``
        # (shortest first) and reserves workers so the slow, heavy
        # F15/F30 wave can't occupy every thread and starve the short
        # decodes.  Worker count + long-decode concurrency come from
        # CPU affinity and the WSPR_DECODE_WORKERS / WSPR_DECODE_LONG_SLOTS
        # env vars; per-job memory stays bounded by the deferred-slice +
        # host-wide-slot machinery (band_recorder.py / host_slot.py), so
        # the worker count drives CPU use, not peak RSS.
        from .decode_pool import build_decode_pool
        self.executor = build_decode_pool()
        # Decode-backlog monitor: samples the pool every minute, warns when the
        # decoders fall behind the cycle (see backlog_monitor.py).
        self._backlog_monitor = BacklogMonitor(workers=self.executor._max_workers)

        # GPSDO/RTP-ruler integrity alarm (tier-sourced) replaces the old
        # wall-clock skew monitor.  BandRecorder reads the timing tier from
        # the authority reader attached to each sync strategy and raises a
        # fault — never a resync — when it collapses below WSPR_TIER_FLOOR
        # (default T2).  No per-recorder wiring needed here; tuning is via
        # WSPR_TIER_FLOOR / WSPR_TIER_ALARM_AFTER, read in BandRecorder.

        # State
        self._running = False
        self._shutdown_event: Optional[asyncio.Event] = None
        self._start_time: Optional[float] = None
    
    def _build_sink(
        self,
        ssrc: int,
        channel_state: ChannelState,
        *,
        source_key: str,
    ) -> ChannelSink:
        """Sink factory: build BandRecorder and return its ChannelSink.

        Called by ReceiverManager during provisioning, once per channel,
        with the SSRC and ChannelState freshly populated from
        ensure_channel(). The returned callbacks are handed directly to
        MultiStream.add_channel() — no post-hoc wiring.
        """
        logger.info(
            "Channel ready: %s SSRC %d -> %s",
            source_key, ssrc, channel_state.band_name,
        )

        band_config = self.config.get_band_config(channel_state.frequency_hz)
        decode_modes = [DecodeMode(m) for m in band_config.modes]
        # A KiwiSDR band schedule may give the band other modes in some
        # windows: size the ring for every one of them.
        ring_modes = list(decode_modes)
        for m in self._scheduled_modes(source_key).get(
                channel_state.frequency_hz, ()):
            if DecodeMode(m) not in ring_modes:
                ring_modes.append(DecodeMode(m))

        if self._is_kiwi_source(source_key):
            # KiwiSDR audio is timed by this host's clock (Rob, spec
            # §7b.4): correlate the band's sample counter to the wall
            # clock once, with no ka9q ChannelInfo and no hf-timestd
            # authority, so the band never claims an injected T-tier.
            sync_strategy = self.timing_service.create_sync_strategy(
                sample_rate=self.config.channel_defaults.sample_rate,
                channel_info=None,
                host_clock=True,
            )
        else:
            sync_strategy = self.timing_service.create_sync_strategy(
                sample_rate=self.config.channel_defaults.sample_rate,
                channel_info=channel_state.channel_info,
            )
            # Feed ka9q ChannelInfo so RtpSyncStrategy correlates via
            # rtp_to_wallclock (RTP/GPS timebase) rather than the client
            # wall clock (S3). No-op for non-RTP strategies. channel_state
            # is freshly populated from ensure_channel() at this point.
            sync_strategy.set_channel_info(channel_state.channel_info)
        recorder = BandRecorder(
            ssrc=ssrc,
            frequency_hz=channel_state.frequency_hz,
            band_name=channel_state.band_name,
            sample_rate=self.config.channel_defaults.sample_rate,
            decode_modes=decode_modes,
            on_period_complete=self._on_period_complete,
            executor=self.executor,
            sync_strategy=sync_strategy,
            rx_source=source_key,
            ring_dtype="int16" if self._is_kiwi_source(source_key) else "float32",
            ring_modes=ring_modes,
        )
        self.band_recorders[(source_key, ssrc)] = recorder

        # Capture the right ReceiverManager for record_samples — each
        # source has its own RM with its own SSRC namespace.  Bound in
        # the closure rather than re-looked-up per packet to keep the
        # hot path tight.
        rm = self.receiver_managers.get(source_key)

        def on_samples(samples, quality):
            if rm is not None:
                rm.record_samples(ssrc, len(samples))
            recorder.on_samples(samples, quality)

        def on_stream_dropped(reason):
            logger.warning(f"{channel_state.band_name}: Stream dropped — {reason}")
            channel_state.drop_count += 1

        def on_stream_restored(channel_info):
            # MultiStream only fires this after _drop_timeout_sec (default
            # 15s) of silence + successful ensure_channel() — a real
            # radiod restart, not a transient packet hiccup.
            #
            # 2026-05-14: in-place recovery was attempted and produced
            # full-size WAVs that wsprd rejected as cycle-unaligned, so
            # the bail-out below switched to os._exit(75) (costs 2-4 WSPR
            # cycles per radiod cascade plus a process restart).
            #
            # 2026-05-19: root-caused — the prior reset cleared the
            # BandRecorder and recreated the ring buffer, but
            # ``RtpSyncStrategy`` retained its correlation cache
            # (``_correlated``, ``_last_raw``, ``_unwrapped``,
            # ``_next_boundary``).  radiod reinitializes its RTP counter
            # on restart, so the stale correlation mapped the new RTP
            # space against the old anchor and the next-minute math
            # landed at a non-UTC-aligned phase offset.
            # ``BandRecorder.reset()`` now also calls
            # ``self.sync_strategy.reset()`` (added 2026-05-19), so
            # in-place recovery produces clean UTC-aligned WAVs and we
            # match v3 bash wsprdaemon-client's zero-cycle-loss
            # behavior.  Lost time: ~30-60 s waiting for the next clean
            # UTC minute boundary, vs 4+ min on the os._exit path.
            outage_kind = ("source" if self._is_kiwi_source(source_key)
                           else "radiod")
            logger.warning(
                f"{channel_state.band_name}: Stream restored after "
                f"{outage_kind} outage — resetting recorder + sync_strategy "
                f"in place (waiting for next UTC minute boundary to "
                f"resume decoding)"
            )
            channel_state.restore_count += 1
            try:
                recorder.reset()
                # radiod restarted its RTP counter + RTP_TIMESNAP; the
                # new ChannelInfo must drive the re-correlation (S3).
                # A Kiwi band passes None, which leaves its host-clock
                # strategy as it was built (no ChannelInfo).
                recorder.sync_strategy.set_channel_info(channel_info)
            except Exception:
                # Fallback to the legacy process-exit path if anything
                # goes wrong in the in-place reset — os._exit(75) leaves
                # systemd to respawn us, which is the prior known-safe
                # state.
                logger.exception(
                    f"{channel_state.band_name}: recorder.reset() raised; "
                    f"falling back to process exit so systemd respawns"
                )
                import os as _os
                _os._exit(75)

        return ChannelSink(
            on_samples=on_samples,
            on_stream_dropped=on_stream_dropped,
            on_stream_restored=on_stream_restored,
            pad_to_minute_end=recorder.pad_to_minute_end,
            set_modes=recorder.set_modes,
        )
    
    def _scheduled_modes(self, source_key: str) -> dict:
        """{freq: every mode a source's band schedule gives it}, or {}."""
        for src in self.config.sources:
            if src.key == source_key and src.schedule is not None:
                from .kiwi_schedule import union_modes
                return union_modes(src.schedule, {
                    bc.frequency: bc.modes for bc in self.config.bands})
        return {}

    def _is_kiwi_source(self, source_key: str) -> bool:
        """True when ``source_key`` names a ``kind = "kiwisdr"`` source.

        Decided by the configured kind only (a custom ``key =`` need not
        start with ``kiwisdr:``); an unknown key is not a Kiwi."""
        for src in getattr(self.config, "sources", None) or []:
            if src.key == source_key:
                return src.kind == "kiwisdr"
        return False

    def _make_receiver_manager(self, src):
        """The source manager for one ``[[source]]``: a KiwiSourceManager
        for a KiwiSDR, a ReceiverManager for a radiod.  Both feed
        ``_build_sink`` and report to the cycle batcher."""
        sink_factory = (
            lambda ssrc, state, sk=src.key:
                self._build_sink(ssrc, state, source_key=sk)
        )
        on_band_producible = (
            self.cycle_batcher.set_band_producible
            if self.cycle_batcher is not None else None)
        if src.kind == "kiwisdr":
            return KiwiSourceManager(
                config=self.config,
                sink_factory=sink_factory,
                source=src,
                on_band_producible=on_band_producible,
            )
        return ReceiverManager(
            config=self.config,
            sink_factory=sink_factory,
            status_address=src.status_address,
            port=src.port,
            source_key=src.key,
            on_band_producible=on_band_producible,
        )

    def _on_period_complete(self, request: DecodeRequest) -> None:
        """
        Called when a decode period completes.

        Writes period-length WAV file (runs in thread pool via
        BandRecorder).  When pipeline-v2 DB-direct decode is enabled,
        also runs wsprd / jt9 on the WAV and pushes the resulting
        spots into the canonical hamsci_sink sink (`wspr.spots`).

        For F15 / F30 the slice is **deferred** in band_recorder.py
        (``request.samples is None``, ``request.extract`` set) and is
        materialized here only AFTER acquiring a host-wide decode slot
        (see ``host_slot.py``).  That keeps multi-receiver fleets from
        piling N × 86 MB of slices into the executor queue at the
        top-of-hour F30 boundary.
        """
        if not self.wav_writer:
            if request.lease is not None:
                request.lease.release()
            return
        from .host_slot import host_wide_slot, slot_for_period
        slot_info = slot_for_period(request.period_seconds)
        slot_ctx = (
            host_wide_slot(*slot_info)
            if slot_info is not None
            else contextlib.nullcontext()
        )
        try:
            with slot_ctx:
                # Materialize the slice now if it was deferred.  Doing
                # this AFTER acquiring the slot is the whole point —
                # only ONE process per slot holds the 86 MB float32
                # copy at a time across the host.
                ring_fs = getattr(self.wav_writer, "ring_fs", None)
                if (ring_fs is not None and request.samples is None
                        and request.ring is not None):
                    # ring_fs: hold the window in place; nothing is copied.
                    # Normally leased when the period completed (band_recorder
                    # RING_FS_LEASE_EARLY); leased here only if that failed.
                    lease = request.lease or request.ring.lease(
                        request.ring_offset, request.ring_samples)
                    if lease is None:
                        request.extract = None
                        logger.warning(
                            "%s: deferred %ds slice no longer resident — "
                            "skipping cycle", request.band_name,
                            request.period_seconds,
                        )
                        DECODE_HEALTH.record_drop(
                            band=request.band_name,
                            period_s=request.period_seconds,
                            cycle_start=request.start_wallclock.timestamp(),
                            detail="deferred slice was evicted from the ring "
                                   "before its host-wide decode slot came free",
                        )
                        return
                    request.lease = lease
                    request.gaps = request.ring.gaps_in(
                        request.ring_offset, request.ring_samples)
                    request.end_rtp_timestamp = (
                        request.start_rtp_timestamp + lease.n) & 0xFFFFFFFF
                    request.extract = None
                    request.ring = None
                elif request.samples is None and request.extract is not None:
                    extracted = request.extract()
                    if extracted is None:
                        # Slide-follow window is no longer resident in the ring
                        # (evicted while waiting for the host-wide decode slot).
                        # Skip this cycle rather than decode stale/garbage audio.
                        request.extract = None
                        logger.warning(
                            "%s: deferred %ds slice no longer resident — "
                            "skipping cycle", request.band_name,
                            request.period_seconds,
                        )
                        DECODE_HEALTH.record_drop(
                            band=request.band_name,
                            period_s=request.period_seconds,
                            cycle_start=request.start_wallclock.timestamp(),
                            detail="deferred slice was evicted from the ring "
                                   "before its host-wide decode slot came free",
                        )
                        return
                    samples, gaps, start_wc, start_rtp = extracted
                    request.samples = samples
                    request.gaps = gaps
                    request.start_wallclock = start_wc
                    request.start_rtp_timestamp = start_rtp
                    request.end_rtp_timestamp = (
                        start_rtp + len(samples)
                    ) & 0xFFFFFFFF
                    # extract is one-shot — drop the closure ref so the
                    # captured ring buffer doesn't get held longer than
                    # needed by the GC.
                    request.extract = None
                    logger.info(
                        f"{request.band_name}: deferred slice "
                        f"materialized ({len(samples)} samples) "
                        f"after host-wide slot acquired"
                    )

                self._wallclock_guard_check(request)

                wav_path = self.wav_writer.write_period(
                    request,
                    max_files_per_band=self.config.recorder.max_files_per_band,
                )
                if wav_path is None:
                    return  # WAV write failed; nothing to decode

                # Slice is on disk now (as int16 WAV); the in-memory
                # float32 copy is dead weight.  Drop it BEFORE
                # _run_decoders_for so the wsprd/jt9 subprocess fork
                # wave doesn't carry it along.  On B4-100 this drops a
                # sustained 200-500 MB off the cgroup peak during the
                # F5+F15+F30 wave at the top of the hour —
                # _run_decoders_for reads the WAV path, never
                # request.samples.
                request.samples = None  # type: ignore[assignment]

                if self.spot_sink is None or not self.spot_sink.enabled:
                    return  # legacy path — `wd-decode@*` bash chain handles decode

                self._run_decoders_for(request, wav_path)
        finally:
            # ring_fs: the decoders are done with the virtual WAV (or never
            # got it): drop it and release the ring window.
            if request.ring_name:
                ring_fs = getattr(self.wav_writer, "ring_fs", None)
                if ring_fs is not None:
                    ring_fs.remove(request.ring_name)
                if request.sidecar_path is not None:
                    try:
                        request.sidecar_path.unlink(missing_ok=True)
                    except OSError:
                        pass
            if request.lease is not None:
                request.lease.release()
                request.lease = None
            # Release the per-period 5.76 MB (W2/F2) or 14.4 MB (F5/F15/F30)
            # NumPy slice copy + decoder-subprocess C buffers back to the OS.
            # Without this glibc keeps freed pages in its arena and RSS
            # climbs hundreds of MB/hour even though tracemalloc shows the
            # Python heap is stable — was the underlying reason the
            # historical `RuntimeMaxSec=45min` was needed.  See
            # _malloc_trim.py for the full rationale.
            from ._malloc_trim import trim
            trim()

    def _resolve_decoder_binaries(self) -> tuple:
        """Locate (wsprd_path, wsprd_spread_path, jt9_path) from the normal
        install path.

        wsprd and jt9 are resolved on PATH — sigmond's from-source
        wsjtx-decoders build installs them to /usr/local/bin.  The recorder no
        longer ships pre-compiled decoder binaries (GPLv3: build from retained
        source on-host rather than redistribute binaries; see sigmond
        _build_wsjtx_decoders).

        The Doppler-spreading second pass is retired.  It relied on a separate,
        distrusted wsprd variant that never emitted a validated spreading
        metric — and on x86 the committed "spread" binary was byte-identical to
        the standard one, so it added nothing but CPU.  A proper redesign
        (making wsprd emit a spreading value the way jt9 does) is future work;
        until then WSPR is decoded by the single standard wsprd pass.
        """
        import shutil
        wsprd_path = shutil.which("wsprd") or "wsprd"
        jt9_path = shutil.which("jt9") or "jt9"
        wsprd_spread = None   # spread pass retired pending redesign (see above)
        return wsprd_path, wsprd_spread, jt9_path

    def _resolve_decoder(
        self,
        band_name: str,
        frequency_hz: int,
        rx_source: str = "",
    ) -> Optional[DecoderRunner]:
        """Get-or-build a DecoderRunner for one (source, band) pair.

        Per-(source, band) working directory is
        ``<output_dir>/<source-slug>/<band>/.phase2/`` — a hidden
        subdir under the band's WAV recording dir.  With multiple
        sources tuned to the same band, each source needs its own
        ``.phase2`` so concurrent wsprd subprocess invocations don't
        share state files (hashtable.txt, ALL_WSPR.TXT, decdata, etc.)
        and step on each other.

        The directory is created if missing, but its CONTENTS are
        never wiped by this module — wsprd populates and updates
        hashtable.txt across runs and the operator's expectation
        (recorded 2026-05-19) is that those accumulated files persist
        across cycles.  Cleanup of stale ``*.wav`` files in
        ``.phase2`` symlink form is the only mutation we perform; the
        real persistent state files in there are untouchable.

        When ``rx_source`` is empty (legacy single-source contexts,
        tests), the work_dir falls back to ``<output_dir>/<band>/.phase2/``
        — same path the recorder used pre-phase-3c.
        """
        if self.callsign_db is None or self.wav_writer is None:
            return None
        cache_key = (rx_source, band_name)
        runner = self._decoders.get(cache_key)
        if runner is not None:
            return runner
        wsprd_path, wsprd_spread, jt9_path = self._resolve_decoder_binaries()
        # Mirrors wav_writer.get_band_dir layout decision: with an
        # rx_source the band lives under a per-source slug; without,
        # the legacy flat layout.
        from .wav_writer import source_slug as _slug
        slug = _slug(rx_source)
        if slug:
            work_dir = self.wav_writer.output_dir / slug / band_name / ".phase2"
        else:
            work_dir = self.wav_writer.output_dir / band_name / ".phase2"
        work_dir.mkdir(parents=True, exist_ok=True)
        # Carrier scratch left by a recorder that died mid-decode (the WAV
        # cleanup deliberately never looks inside carrier.d).
        CarrierArchive.sweep_scratch(work_dir, older_than_s=3600)
        runner = DecoderRunner(
            band_name=band_name,
            frequency_hz=frequency_hz,
            work_dir=work_dir,
            callsign_db=self.callsign_db,
            wsprd_path=wsprd_path,
            wsprd_spread_path=wsprd_spread,
            jt9_path=jt9_path,
            # None (the default, [carrier_archive] enabled = false): the
            # decoder command lines are exactly as before.
            carrier_archive=self._carrier_archive_for(rx_source),
        )
        self._decoders[cache_key] = runner
        return runner

    def _carrier_archive_for(self, rx_source: str = "") -> Optional[CarrierArchive]:
        """The CarrierArchive for one source's decoders, or None when
        [carrier_archive] is not enabled."""
        cfg = getattr(self.config, "carrier_archive", None)
        if getattr(cfg, "enabled", False) is not True:
            return None
        archive = CarrierArchive.from_config(cfg, self._carrier_receiver(rx_source))
        archive.ensure_root()        # create + mark the root (never raises)
        return archive

    def _carrier_receiver(self, rx_source: str = "") -> str:
        """RECEIVER in the carrier archive's path: the reporter id (e.g.
        AC0G-B1), else the radiod name; with several sources, the source's
        slug appended so two receivers on one band never collide.
        CarrierArchive makes it filesystem-safe (AC0G/S -> AC0G-S)."""
        from .config import _derive_radiod_id
        base = self._reporter_id or _derive_radiod_id(
            self.config.radiod.status_address or "")
        if rx_source and len(self.config.sources) > 1:
            from .wav_writer import source_slug as _slug
            base = f"{base}_{_slug(rx_source)}"
        return base

    def _purge_carrier_archive(self) -> None:
        """Purge the carrier archive by age and disk use.  Called from the
        cleanup timer, never from a decode; never raises."""
        cfg = getattr(self.config, "carrier_archive", None)
        if getattr(cfg, "enabled", False) is not True:
            return
        try:
            carrier_archive_purge(cfg.root, max_age_days=cfg.max_age_days,
                                  max_disk_pct=cfg.max_disk_pct)
        except Exception as exc:                              # noqa: BLE001
            logger.warning("carrier archive: purge failed: %s", exc)

    @staticmethod
    def _wsprd_compatible_wav(wav_path: Path, work_dir: Path) -> Optional[Path]:
        """Create a wsprd-readable symlink for `wav_path`.

        wsprd parses date/time from the FILENAME PREFIX (it expects
        `YYMMDD_HHMM.wav` or similar).  wspr-recorder's WavWriter
        produces `20260512T201400Z_<freq>_usb_<period>.wav` — wsprd
        scans that for digits and lands on garbage like `'600_us'`
        for the date, producing bogus rows.  The legacy bash
        `wd-decode` chain works around this by `cp`-ing every WAV
        to a `YYMMDD_HHMM.wav` short name before invoking wsprd.

        We do the same with a symlink (cheap; no I/O), inside the
        `.phase2` work_dir so the bash chain's same-named copies
        in the parent band dir don't collide with ours.

        Returns the symlink path, or None if the source filename
        doesn't match wspr-recorder's expected pattern (in which
        case the caller should skip decode for this WAV).
        """
        import re as _re
        # wspr-recorder writes "YYYYMMDDTHHMMSS Z _<freq>_..._<period>.wav".
        m = _re.match(
            r"^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z_.*\.wav$",
            wav_path.name,
        )
        if not m:
            return None
        yyyy, mm, dd, hh, mn, _ss = m.groups()
        yy = f"{int(yyyy) % 100:02d}"
        short = f"{yy}{mm}{dd}_{hh}{mn}.wav"
        target = work_dir / short
        try:
            if target.is_symlink() or target.exists():
                target.unlink()
            target.symlink_to(wav_path)
        except OSError as exc:
            logger.warning(
                "phase2: could not create wsprd symlink %s -> %s: %s",
                target, wav_path, exc,
            )
            return None
        return target

    def _run_decoders_for(self, request: DecodeRequest, wav_path: Path) -> None:
        """Decode the WAV for every mode the period covers and
        publish results to the SpotSink.  Per-mode failures are
        logged but don't propagate — one bad decode doesn't kill
        the rest of the cycle."""
        runner = self._resolve_decoder(
            request.band_name, request.frequency_hz,
            rx_source=request.rx_source,
        )
        if runner is None:
            return
        # wsprd / jt9 both extract date+time from the WAV filename's
        # prefix.  WavWriter's `YYYYMMDDTHHMMSSZ_<freq>_usb_<N>.wav`
        # format isn't wsprd-compatible (it ends up parsing freq
        # digits as the date — produces bogus YYMMDD like '600_us').
        # Symlink to a wsprd-friendly short name inside the .phase2
        # work_dir before invoking the decoder.
        decoder_wav = self._wsprd_compatible_wav(wav_path, runner.work_dir)
        if decoder_wav is None:
            logger.warning(
                "phase2: %s: WAV %s has no wsprd-compatible name; skipping decode",
                request.band_name, wav_path.name,
            )
            return
        radiod_id = self.config.radiod.status_address
        # Cycle key from the slot's wall-clock start — deterministic
        # regardless of decoder kind (FST4 spots leave date/time empty
        # in RawSpot since jt9 doesn't print them).
        cycle_key = (
            request.start_wallclock.strftime("%y%m%d"),
            request.start_wallclock.strftime("%H%M"),
        )
        # Tell the batcher to expect this band's decode result.  The
        # matching mark_done call in the ``finally`` below fires
        # regardless of mode success/failure or spot count — that's
        # the v3-style "I attempted, here is my result (or absence
        # thereof)" signal.  Without this pair the batcher couldn't
        # know when the cycle is actually done and would fall back
        # to its wall-clock backstop (slower + emits a WARNING).
        self.cycle_batcher.expect_band(
            cycle_key, request.band_name,
            radiod_id=radiod_id,
            rx_source=request.rx_source,
        )
        try:
            for mode in request.modes:
                try:
                    if mode == DecodeMode.W2:
                        spots = runner.decode_wspr(
                            decoder_wav,
                            cycle_start=request.start_wallclock.timestamp(),
                        )
                        # wsprd's `-c` flag wrote the C2 file in the same
                        # work_dir.  Compute per-cycle noise immediately so
                        # we don't race the next decode that would overwrite
                        # it.  Only W2 decodes produce C2 — F-modes use
                        # jt9 without C2 output, and they share the same
                        # cycle so this single noise reading covers them.
                        self._submit_noise_for_cycle(
                            request, decoder_wav, runner.work_dir,
                            radiod_id=radiod_id, cycle_key=cycle_key,
                        )
                    else:
                        # FST4W by jt9; WSPR-15 by wsprd -m (decode_mode).
                        spots = runner.decode_mode(
                            mode, decoder_wav,
                            cycle_start=request.start_wallclock.timestamp(),
                        )
                except Exception as exc:
                    logger.warning(
                        "%s %s: decode failed (%s); skipping batch",
                        request.band_name, mode.value, exc,
                    )
                    continue
                if not spots:
                    continue
                # FST4 spots have empty date/time on the RawSpot — fill
                # from cycle context so spot_to_row's strptime succeeds.
                for s in spots:
                    if not s.date:
                        s.date = cycle_key[0]
                    if not s.time:
                        s.time = cycle_key[1]
                # Enqueue to the cycle batcher — does NOT write to SQLite
                # here.  All Writer.insert() calls happen on the batcher's
                # dedicated thread; this avoids the sqlite cross-thread
                # restriction that band-pool workers would otherwise hit.
                self.cycle_batcher.add(
                    cycle_key, request.band_name, spots,
                    radiod_id=radiod_id,
                    rx_source=request.rx_source,
                )
                logger.debug(
                    "%s %s: %d spots → cycle batcher (key=%s)",
                    request.band_name, mode.value, len(spots), cycle_key,
                )
        finally:
            # v3-style "decode attempt complete" signal.  Fires whether
            # any spots were produced, all decoders failed, or wsprd
            # found nothing — the batcher uses this to know the cycle
            # is one band closer to flushable.  In a ``finally`` so an
            # unexpected exception in the loop still releases the
            # batcher's wait on this band.
            self.cycle_batcher.mark_done(
                cycle_key, request.band_name,
                rx_source=request.rx_source,
            )
            # Spots + noise are now in sink.db; the /dev/shm WAV is dead
            # weight.  Evict it (and its decode by-products) NOW instead
            # of waiting for the age-based backstop — holding hundreds of
            # decoded WAVs for ``max_file_age_minutes`` is the dominant
            # /dev/shm consumer and a chronic memory-pressure source on
            # RAM-tight hosts.  See _evict_decoded_files.
            self._evict_decoded_files(wav_path, decoder_wav, runner.work_dir)

    def _evict_decoded_files(
        self,
        wav_path: Path,
        decoder_wav: Optional[Path],
        work_dir: Path,
    ) -> None:
        """Delete a period WAV and its decode by-products immediately
        after decode + noise extraction, rather than leaving them for
        the age-based ``WavWriter.cleanup_old_files`` backstop.

        In the DB-direct pipeline the ``/dev/shm`` WAV is consumed ONLY
        by the in-process wsprd/jt9 decoder and the inline noise pass
        (``_submit_noise_for_cycle``, which runs synchronously before we
        reach here).  Nothing external reads it: the wsprdaemon.org tar
        ships ``wspr.spots`` + ``wspr.noise`` from ``sink.db``, not the
        audio, and ``lsof`` confirms no other consumer.  Holding each WAV
        for the full ``max_file_age_minutes`` therefore pins hundreds of
        dead files in tmpfs — measured at ~2 GB of /dev/shm on a 13-band
        triple-receiver host, enough to drive the box into global OOM.
        Evicting at decode time keeps tmpfs at the in-flight working set.

        Best-effort: every error is swallowed so a cleanup failure can
        never disturb decoding.  ``cleanup_old_files`` /
        ``enforce_max_files_per_band`` stay in place as the backstop for
        any WAV whose decode bailed out before reaching this point.
        """
        # Real period WAV + its JSON sidecar (mirrors cleanup_old_files).
        try:
            wav_path.unlink(missing_ok=True)
            wav_path.with_suffix(".json").unlink(missing_ok=True)
        except OSError as exc:
            logger.debug("evict: could not remove %s: %s", wav_path.name, exc)
        # wsprd-compatible symlink + wsprd's <stem>.c2, both in .phase2.
        if decoder_wav is not None:
            try:
                decoder_wav.unlink(missing_ok=True)
                (work_dir / f"{decoder_wav.stem}.c2").unlink(missing_ok=True)
            except OSError as exc:
                logger.debug(
                    "evict: could not remove decode by-products for %s: %s",
                    decoder_wav.name, exc,
                )

    def _on_cycle_dt(self, rx_source: str, avg_dt, n_spots: int,
                     dts=None) -> None:
        """CycleBatcher flush hook: external-truth timing guard.

        The cycle's median decoder dt measures the slot anchor's offset
        from true UTC (transmitters are UTC-aligned) — evidence no stale or
        self-consistent radiod mapping can fool.  The median, not the
        average, so one rogue transmitter cannot move it, and only when the
        spots agree (``cycle_dt_consensus``).  Two consecutive offending
        cycles ⇒ LOUD fault + re-anchor every band on that rx (see
        timing_guard.py for the full rationale + the 2026-07-16 incident).
        """
        cfg = self._dt_guard_cfg
        if cfg is None:
            return
        cyc_dt = (cycle_dt_consensus(dts, cfg.agree_sec)
                  if dts is not None else avg_dt)
        strikes, fire = dt_guard_step(
            self._dt_guard_strikes.get(rx_source, 0), cyc_dt, n_spots, cfg)
        self._dt_guard_strikes[rx_source] = strikes

        # Record this cycle against the ladder BEFORE the non-firing return: a
        # clean cycle is what forecloses an escalation, so it has to be seen
        # even though it asks for nothing.
        action = self._dt_guard_observe(rx_source, cyc_dt, n_spots, cfg,
                                        fired=fire)

        if not fire:
            # Only a cycle that COUNTED can report a strike: a quiet or
            # disagreeing cycle keeps the old strikes but has no dt to show
            # (formatting None here raised a logging TypeError every time).
            if strikes and cyc_dt is not None and n_spots >= cfg.min_spots:
                logger.warning(
                    "dt-guard rx=%s: cycle median dt %+.2fs (n=%d) beyond "
                    "%.2fs [strike %d/%d]",
                    rx_source, cyc_dt, n_spots, cfg.threshold_sec,
                    strikes, cfg.cycles)
            return
        logger.error(
            "TIMING FAULT rx=%s mode=wspr: cycle median dt %+.2fs (n=%d) "
            "beyond %.2fs for %d consecutive cycles — slot anchors are off "
            "true UTC (radiod mapping stepped or status feed stale); "
            "re-anchoring EVERY band on this rx off fresh channel_info; "
            "INVESTIGATE radiod (sample loss / output stalls)",
            rx_source, cyc_dt, n_spots, cfg.threshold_sec, cfg.cycles)

        if action is RecoveryAction.RESTART_SELF:
            # ⛔ AC0G-ND, 2026-09-03.  Re-anchoring is the deepest repair this
            # process has, and it had already failed: reset all 17 band
            # recorders, re-seed each from fresh channel_info, fault again two
            # cycles later, for as long as the fault lasted.  A poisoned
            # anchor lives in process memory, so only a new process clears it
            # — and a human had to notice, because every liveness check stayed
            # green while the recorder completed 120 s slots at "100%
            # complete" and decoded nothing.
            ladder = self._anchor_ladders.get(rx_source)
            logger.critical(
                "TIMING FAULT rx=%s: re-anchoring has NOT cleared this fault "
                "(%d consecutive faulted cycles); the slot anchor is held in "
                "this process and only a restart clears it. Exiting so "
                "systemd (Restart=always) replaces us. Spots resume within a "
                "cycle or two of the new process settling.",
                rx_source, getattr(ladder, "consecutive_degraded", 0))
            self._request_self_restart()
            return

        self._reanchor_rx(rx_source)

    def _dt_guard_observe(self, rx_source: str, avg_dt, n_spots: int,
                          cfg, *, fired: bool):
        """Record this cycle against the rx's RecoveryLadder.

        The POLICY — when to re-anchor, and when to stop believing that
        re-anchoring will help — lives in ka9q-python, because recovering the
        client<->radiod relationship is a property of that interface.  This
        method supplies the evidence and carries out the verdict, which is the
        split ka9q.recovery_ladder's own contract asks for.
        """
        evidence = dt_guard_evidence(avg_dt, n_spots, cfg, fired=fired)
        if evidence is None:
            return None          # no evidence: neither advance nor clear
        return self._anchor_ladder_for(rx_source).observe(healthy=evidence)

    def _anchor_ladder_for(self, rx_source: str) -> RecoveryLadder:
        """The anchor-recovery ladder for one rx, created on first use.

        SHARED by both timing guards.  They detect the same underlying fault —
        the RTP->UTC anchor is wrong — so either one reaching futility is the
        same conclusion, and neither should have to rediscover it alone.

        Two reachable rungs, not three: re-anchoring is the ONLY in-process
        remedy for a wrong anchor, so a second faulted judgement is proof it
        did not work rather than a reason to repeat it.  FULL_RESET is
        deliberately unreachable — there is no deeper repair a client can
        perform on itself.
        """
        ladder = self._anchor_ladders.get(rx_source)
        if ladder is None:
            ladder = RecoveryLadder(reprovision_after=1, full_reset_after=2,
                                    restart_after=2)
            self._anchor_ladders[rx_source] = ladder
        return ladder

    def _wallclock_ladder_observe(self, rx_source: str, slot, early_by,
                                  completeness: float, cfg, *, fired: bool):
        """Record this SLOT against the rx's anchor ladder, at most once.

        ⛔ At most once per slot, deliberately.  The guard's own comment notes
        that "all ~17 bands of a broken rx offend every cycle", so it fires
        several times within one cycle — and re-anchoring can only be judged
        by the NEXT slot.  Advancing per fire would exit the process seconds
        after re-anchoring, before the repair had any chance to show.  One
        judgement per slot gives it that chance.
        """
        evidence = wallclock_guard_evidence(early_by, completeness, cfg,
                                            fired=fired)
        if evidence is None:
            return None
        if self._wallclock_ladder_slot.get(rx_source) == slot:
            return None                      # this slot already judged
        self._wallclock_ladder_slot[rx_source] = slot
        return self._anchor_ladder_for(rx_source).observe(healthy=evidence)

    def _request_self_restart(self) -> None:
        """Ask the supervisor to replace this process, from ANY thread.

        ⛔ This must NOT raise SystemExit.  AC0G-ND, 2026-09-03: the first
        version did, and both timing guards are hooks that run on worker
        threads — CycleBatcher's flush hook and the decode path.  SystemExit
        raised off the main thread does not exit the interpreter; it
        terminates that one thread, silently.  So the escalation logged
        "only a restart clears it" six times in twelve minutes, the process
        stayed up, and each attempt QUIETLY KILLED A WORKER THREAD.  Bands
        fell from 17 to 2-5 as the threads died — the fix made the station
        worse than the fault it was answering.

        SIGTERM to our own pid reaches the main thread wherever it is raised,
        runs whatever shutdown the process already installs, and looks to
        systemd like an ordinary stop, which `Restart=always` then replaces.
        `os._exit` is the last resort: it cannot be blocked, but it also skips
        every flush, so it is only for a signal that did not take.
        """
        import signal as _signal

        logger.critical("requesting replacement: SIGTERM to self (pid %d)",
                        os.getpid())
        try:
            os.kill(os.getpid(), _signal.SIGTERM)
        except Exception:                                    # noqa: BLE001
            logger.exception("SIGTERM to self failed; exiting hard")
            os._exit(1)

    def _wallclock_guard_check(self, request: 'DecodeRequest') -> None:
        """Decode-path hook: wall-clock slot guard (needs no decodes).

        A near-complete slot that finishes before its nominal end time
        is physically impossible unless the RTP→UTC anchor runs ahead
        of true UTC (see timing_guard.py for the 2026-07-23 incident).
        Strikes accumulate per rx across bands; firing re-anchors every
        band on that rx — the same recovery as the dt guard.  The slot
        itself still gets written/decoded: it is harmless, and recovery
        applies from the next harvest on.
        """
        cfg = self._wallclock_guard_cfg
        if cfg is None or request.start_wallclock is None:
            return
        n = request.n_samples
        if n == 0:
            return
        gap_samples = sum(g.duration_samples for g in request.gaps)
        completeness = (n - gap_samples) / n * 100.0
        nominal_end = request.start_wallclock + timedelta(
            seconds=request.period_seconds)
        early_by = (nominal_end - datetime.now(timezone.utc)).total_seconds()
        with self._wallclock_guard_lock:
            strikes, fire = wallclock_guard_step(
                self._wallclock_guard_strikes.get(request.rx_source, 0),
                early_by, completeness, cfg)
            self._wallclock_guard_strikes[request.rx_source] = strikes
        action = self._wallclock_ladder_observe(
            request.rx_source, request.start_wallclock, early_by,
            completeness, cfg, fired=fire)
        if fire:
            logger.error(
                "TIMING FAULT rx=%s mode=wspr: slot %s (%ds, %.0f%% "
                "complete) finished %.1fs BEFORE its nominal end — "
                "physically impossible unless the RTP→UTC anchor runs "
                "ahead of true UTC (anchor grabbed during radiod "
                "startup?); re-anchoring EVERY band on this rx off fresh "
                "channel_info; INVESTIGATE radiod restart/startup timing",
                request.rx_source, request.start_wallclock,
                request.period_seconds, completeness, early_by)
            if action is RecoveryAction.RESTART_SELF:
                # ⛔ AC0G-ND, 2026-09-03.  This guard fired every cycle for
                # SIX HOURS, re-anchoring each time, while the slot labels ran
                # further ahead: 21858s, 21915s, 21972s... and every decode was
                # lost, so `dt= ----` and the dt guard — the only guard then
                # wired to this ladder — saw no samples and never escalated.
                logger.critical(
                    "TIMING FAULT rx=%s: re-anchoring has NOT cleared an "
                    "anchor that runs ahead of true UTC (%d faulted "
                    "judgements). It is held in this process; only a restart "
                    "clears it. Exiting so systemd (Restart=always) replaces "
                    "us.", request.rx_source,
                    self._anchor_ladder_for(request.rx_source)
                        .consecutive_degraded)
                self._request_self_restart()
                return
            self._reanchor_rx(request.rx_source)
        elif strikes:
            logger.warning(
                "wallclock-guard rx=%s: slot %s (%.0f%% complete) "
                "finished %.1fs before its nominal end [strike %d/%d]",
                request.rx_source, request.start_wallclock, completeness,
                early_by, strikes, cfg.strikes)

    def _reanchor_rx(self, rx_source: str) -> None:
        """Reset + rebind every band recorder of ``rx_source`` against its
        CURRENT ChannelState.channel_info — the same recovery as the
        stream-restored path (recorder.reset() re-seeds the sync strategy;
        the fresh ChannelInfo drives re-correlation).  Costs the in-flight
        cycle per band; decoding resumes at the next clean UTC boundary.
        """
        rm = self.receiver_managers.get(rx_source)
        states_by_freq = {}
        if rm is not None:
            try:
                states_by_freq = {
                    st.frequency_hz: st
                    for st in rm.state.channels.values()
                }
            except Exception:                       # noqa: BLE001
                logger.exception(
                    "dt-guard rx=%s: could not read channel states",
                    rx_source)
        n = 0
        for (src, _ssrc), rec in list(self.band_recorders.items()):
            if src != rx_source:
                continue
            st = states_by_freq.get(rec.frequency_hz)
            try:
                rec.reset()
                if st is not None and st.channel_info is not None:
                    rec.sync_strategy.set_channel_info(st.channel_info)
                n += 1
            except Exception:                       # noqa: BLE001
                logger.exception(
                    "dt-guard rx=%s: reset failed for %s",
                    rx_source, rec.band_name)
        logger.warning(
            "dt-guard rx=%s: re-anchored %d band recorder(s); decoding "
            "resumes at the next clean UTC minute boundary", rx_source, n)

    def _receiver_manager_for(self, radiod_id: str):
        """The ReceiverManager whose radiod matches ``radiod_id`` (its status
        address), for reaching that radiod's RadiodControl.  Falls back to the
        sole manager in single-source deployments."""
        for rm in self.receiver_managers.values():
            if getattr(rm, "_status_address", None) == radiod_id:
                return rm
        if len(self.receiver_managers) == 1:
            return next(iter(self.receiver_managers.values()))
        return None

    def _counter_source_for(self, request: 'DecodeRequest', radiod_id: str):
        """(manager, id) whose front-end counters cover ``request``.

        A KiwiSDR band reads its own KiwiSourceManager, keyed by its
        rx_source, so it never polls a radiod with a Kiwi's synthetic SSRC
        and never shares a delta baseline with a radiod band of the same
        name.  Radiod bands are unchanged: the radiod matching
        ``radiod_id``."""
        rm = self.receiver_managers.get(request.rx_source)
        if isinstance(rm, KiwiSourceManager):
            return rm, request.rx_source
        return self._receiver_manager_for(radiod_id), radiod_id

    def _noise_offset_db(self, request: 'DecodeRequest') -> float:
        """The source's noise_offset_db for a KiwiSDR band; 0.0 for radiod."""
        rm = self.receiver_managers.get(request.rx_source)
        if isinstance(rm, KiwiSourceManager):
            return rm.source.noise_offset_db
        return 0.0

    def _ssrc_for_request(self, request: 'DecodeRequest') -> Optional[int]:
        """The real radiod-assigned SSRC for this band's channel.

        SSRC is a radiod-assigned handle (ka9q-python derives it via
        ``allocate_ssrc``'s hash of freq/encoding/rate, not ``round(freq_khz)``),
        so it must never be recomputed from frequency — use the value
        ``ensure_channel`` returned, carried on the BandRecorder.
        """
        for (src_key, ssrc), rec in self.band_recorders.items():
            if src_key == request.rx_source and rec.frequency_hz == request.frequency_hz:
                return ssrc
        return None

    def _read_cycle_overloads(self, request: 'DecodeRequest', radiod_id: str) -> int:
        """ADC overrange events during this cycle: the delta of radiod's
        cumulative AD_OVER counter since this band's previous cycle.

        Mirrors wsprdaemon decoding.sh (``new_sdr_overloads_count``): read the
        monotonic counter, subtract the value from the prior cycle, and report
        the difference.  Fails open — returns 0 on the first cycle (baseline),
        on any read failure, and on a counter reset (radiod restart), so a
        missing reading never fabricates a spike.
        """
        rm, counter_id = self._counter_source_for(request, radiod_id)
        if rm is None:
            return 0
        # AD_OVER is front-end wide, so any live channel's status carries the
        # same counter — but we must poll the channel's REAL SSRC, not a
        # frequency-derived guess (radiod SSRCs need not track frequency).
        ssrc = self._ssrc_for_request(request)
        if ssrc is None:
            return 0
        current = rm.read_frontend_ad_over(ssrc)
        if current is None:
            return 0                       # read failed — keep baseline, report 0
        key = (counter_id, request.band_name)
        last = self._last_ad_over.get(key)
        self._last_ad_over[key] = current
        return overload_delta(last, current)

    def _read_cycle_filter_drops(self, request: 'DecodeRequest',
                                 radiod_id: str) -> int:
        """radiod output block-drops on THIS band's channel this cycle.

        st.filter_drops (metadump [77] "block drops") increments when radiod
        drops a filter/output block because its output threads fell behind —
        an output-path frame loss the input-side AD/RTP monitors can't see
        (0 STEPPED / 0 A/D loss, yet the decode window slips → dt walk).
        Logged LOUD when >0 so drops are visible in the journal and can be
        correlated with timing drift.  Per-channel counter (poll the band's
        real SSRC).  Fails open (0) on baseline, read failure, or a counter
        reset (radiod restart)."""
        rm, counter_id = self._counter_source_for(request, radiod_id)
        if rm is None:
            return 0
        ssrc = self._ssrc_for_request(request)
        if ssrc is None:
            return 0
        current = rm.read_channel_filter_drops(ssrc)
        if current is None:
            return 0
        key = (counter_id, request.band_name)
        last = self._last_filter_drops.get(key)
        self._last_filter_drops[key] = current
        if last is None or current < last:
            return 0                       # baseline / radiod restart reset
        dropped = current - last
        if dropped > 0:
            logger.warning(
                "radiod OUTPUT block-drops rx=%s %s: +%d this cycle "
                "(cumulative %d) — output-path frame loss (radiod "
                "CPU/cache contention); slips decode-window timing",
                request.rx_source, request.band_name, dropped, current,
            )
        return dropped

    def _submit_noise_for_cycle(
        self,
        request: 'DecodeRequest',
        decoder_wav: Path,
        work_dir: Path,
        *,
        radiod_id: str,
        cycle_key: tuple,
    ) -> None:
        """Compute and enqueue one NoiseMeasurement for this (band, cycle).

        RMS side reads the decoder WAV directly; FFT side reads
        wsprd's `<stem>.c2` file written to the work_dir by the
        `-c` flag.  All errors are swallowed — noise is an enrichment,
        not a primary product; missing it just emits zeros.
        """
        if self.cycle_batcher is None:
            return
        # Load audio samples — mono int16 at sample_rate.  Convert to
        # float32 normalized to [-1, 1] for parity with v1's sox-based
        # measurement (which works on float internally).
        # int16 or IEEE-float WAV (write_period emits float32 by default);
        # the float case also tells compute_noise to apply the level
        # adjustment that wsprdaemon's normalise-then-subtract arithmetic
        # reduces to (see noise._FLOAT_WAV_LEVEL_ADJUST).
        sr, samples = read_wav_mono_float(decoder_wav)
        if samples is None:
            logger.debug(
                "noise: cannot read WAV %s — skipping rms half", decoder_wav.name,
            )
        elif IMPULSES.enabled:
            # Would a noise blanker help this band?  Advice only.
            try:
                IMPULSES.record(str(request.rx_source or radiod_id), request.band_name,
                                measure_impulses(samples, sr))
            except Exception as exc:            # noqa: BLE001
                logger.debug("%s: impulse-noise check failed: %s",
                             request.band_name, exc)
        # The WAV's own format, not the configured one: a float32 writer
        # writes int16 while the decoders cannot read float.
        float_wav = wav_format_tag(decoder_wav) == 3
        # wsprd writes <stem>.c2 next to the input WAV.  Most-recent
        # *.c2 in work_dir is a safe fallback if the naming differs.
        c2_candidate = work_dir / f"{decoder_wav.stem}.c2"
        if not c2_candidate.exists():
            c2_files = sorted(
                work_dir.glob("*.c2"),
                key=lambda p: p.stat().st_mtime,
            )
            c2_candidate = c2_files[-1] if c2_files else None
        overload_count = self._read_cycle_overloads(request, radiod_id)
        self._read_cycle_filter_drops(request, radiod_id)
        try:
            measurement = compute_noise(
                samples=samples,
                sample_rate=sr,
                float_wav=float_wav,
                c2_path=c2_candidate,
                band=request.band_name,   # per-band KA9Q/RX888 noise calibration
                overload_count=overload_count,
                offset_db=self._noise_offset_db(request),
            )
        except Exception as exc:                # noqa: BLE001
            logger.warning(
                "%s: compute_noise raised: %s — skipping",
                request.band_name, exc,
            )
            return
        self.cycle_batcher.add_noise(
            cycle_key, request.band_name, measurement,
            radiod_id=radiod_id,
            rx_source=request.rx_source,
        )
        logger.debug(
            "%s: noise rms=%.1f dBm fft=%.1f dBm → cycle batcher (key=%s)",
            request.band_name,
            measurement.rms_noise_dbm, measurement.fft_noise_dbm,
            cycle_key,
        )

    def _lifetime_refresh_pass(self) -> None:
        """One pass of LIFETIME keep-alive across every (multi, ssrc)
        entry on every configured source.  Per-call failures (radiod
        restart, network blip) are logged but don't propagate — the
        next pass retries.
        """
        if not self.receiver_managers:
            return
        rlf = self.config.processing.radiod_lifetime_frames
        for src_key, rm in self.receiver_managers.items():
            for multi, ssrc in rm._lifetime_entries:
                try:
                    multi.set_channel_lifetime(ssrc, rlf)
                except Exception as exc:
                    logger.warning(
                        "lifetime keepalive failed (source=%s ssrc=%s): %s",
                        src_key, ssrc, exc,
                    )

    async def _lifetime_keepalive_loop(self) -> None:
        """Refresh radiod's LIFETIME on every active SSRC.

        Cadence is (radiod_lifetime_frames / 50 / 4) seconds — 4× safety
        margin against radiod self-destruct if a single refresh is
        missed.  No-op when no channels opted in (lifetime configured
        as 0) or before provisioning completes.  MultiStream's
        drop/restore path re-applies the slot's lifetime on its own.
        """
        if not self.receiver_managers:
            return
        total_entries = sum(
            len(rm._lifetime_entries) for rm in self.receiver_managers.values()
        )
        if total_entries == 0:
            return
        rlf = self.config.processing.radiod_lifetime_frames
        # Floor at 1 s so absurd configs don't busy-loop.
        interval = max(rlf / 50.0 / 4.0, 1.0)
        logger.info(
            "lifetime keepalive: %d channels across %d source(s), "
            "%d frames, refresh every %.1fs",
            total_entries, len(self.receiver_managers), rlf, interval,
        )
        while self._running:
            try:
                await asyncio.sleep(interval)
                self._lifetime_refresh_pass()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Lifetime keepalive loop error: {e}")

    async def _cleanup_loop(self) -> None:
        """Periodically clean up old WAV files."""
        while self._running:
            try:
                await asyncio.sleep(self.CLEANUP_INTERVAL)
                await self._cleanup_once()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Cleanup error: {e}")
    
    async def _cleanup_once(self) -> None:
        """One cleanup tick: WAV age + per-band caps, then the carrier
        archive's purge (only when enabled: a disabled archive costs no
        thread at all)."""
        if self.wav_writer:
            # Remove files older than max age
            self.wav_writer.cleanup_old_files(
                self.config.recorder.max_file_age_minutes
            )
            # Also enforce max files per band as safety net
            self.wav_writer.enforce_max_files_per_band(
                self.config.recorder.max_files_per_band
            )
        cfg = getattr(self.config, "carrier_archive", None)
        if getattr(cfg, "enabled", False) is True:
            # Age + disk-use purge, off the decode path and the event loop.
            await asyncio.to_thread(self._purge_carrier_archive)

    def _executor_backlog(self) -> int:
        """Number of submitted tasks not yet picked up by a worker.

        The priority decode pool exposes ``pending()``; fall back to a
        ThreadPoolExecutor's ``_work_queue.qsize()`` for any context
        still using one.  Returns 0 if introspection fails.
        """
        try:
            pending = getattr(self.executor, "pending", None)
            if callable(pending):
                return pending()
            return self.executor._work_queue.qsize()
        except Exception:
            return 0

    async def _memprofile_loop(self) -> None:
        """Periodically log top tracemalloc allocators vs. baseline.

        Only runs when --memprofile was passed. Baseline is captured once
        after first snapshot so subsequent reports show *growth*, which
        is what we care about for leak hunting.
        """
        if not self._memprofile:
            return
        while self._running:
            try:
                await asyncio.sleep(self.MEMPROFILE_INTERVAL)
                snap = tracemalloc.take_snapshot().filter_traces((
                    tracemalloc.Filter(False, tracemalloc.__file__),
                    tracemalloc.Filter(False, "<frozen importlib._bootstrap>"),
                ))
                current, peak = tracemalloc.get_traced_memory()
                if self._memprofile_baseline is None:
                    self._memprofile_baseline = snap
                    logger.info(
                        "memprofile: baseline captured "
                        f"current={current/1e6:.1f}MB peak={peak/1e6:.1f}MB "
                        f"executor_backlog={self._executor_backlog()}"
                    )
                    continue
                diff = snap.compare_to(self._memprofile_baseline, "lineno")
                lines = [
                    "memprofile: growth since baseline "
                    f"current={current/1e6:.1f}MB peak={peak/1e6:.1f}MB "
                    f"executor_backlog={self._executor_backlog()}"
                ]
                for stat in diff[: self.MEMPROFILE_TOP_N]:
                    lines.append(f"  +{stat.size_diff/1e6:+.2f}MB "
                                 f"({stat.count_diff:+d} blocks) {stat.traceback[0]}")
                logger.info("\n".join(lines))
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"memprofile error: {e}")

    BACKLOG_SAMPLE_INTERVAL = 60

    def _backlog_snapshot(self) -> dict:
        snap = getattr(self.executor, "backlog_snapshot", None)
        if callable(snap):
            try:
                return snap()
            except Exception:
                pass
        return {"queued": self._executor_backlog(), "oldest_wait_s": 0.0, "running": 0,
                "workers": getattr(self.executor, "_max_workers", 0)}

    async def _backlog_loop(self) -> None:
        """Sample the decode pool once a minute and let the monitor judge it."""
        while self._running:
            try:
                await asyncio.sleep(self.BACKLOG_SAMPLE_INTERVAL)
                self._backlog_monitor.observe(self._backlog_snapshot(), time.monotonic())
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Backlog monitor error: {e}")

    async def _status_loop(self) -> None:
        """Periodically write status file."""
        status_path = Path(self.config.recorder.output_dir) / self.config.recorder.status_file
        
        while self._running:
            try:
                await asyncio.sleep(self.STATUS_INTERVAL)
                self._write_status(status_path)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Status write error: {e}")
    
    async def _health_check_loop(self) -> None:
        """Periodically check channel health and take recovery action
        when a source's channels are degraded.

        Task #45: ka9q-python's MultiStream auto-restore covers
        transient stream drops, but on the recurring storm pattern
        (radiod recreates SSRCs at Template defaults with TTL=0
        after a brief outage) MultiStream's per-channel 5 s verify
        times out and the channel stays stale.  Pre-fix, the loop
        just logged "recovery handled by ReceiverManager" — a lie
        operators learned to read as "restart the service".

        Recovery ladder per source:
          0 degraded checks  → no action, all healthy
          1 degraded check   → ``reprovision_stale()`` — re-issue
                               ensure_channel for any non-active
                               channel.  Cheap, reuses RadiodControl.
          2 degraded checks  → ``reprovision_stale()`` again, with
                               escalation warning.
          ≥3 degraded checks → ``full_reset()`` — shutdown +
                               reconnect this ONE source (other
                               sources keep running).  Mirrors what
                               a service restart does, scoped.
        Counter resets the instant a source is back to full health,
        so a single bad check followed by recovery doesn't ratchet
        toward full_reset on a future incident.
        """
        await asyncio.sleep(self.STARTUP_GRACE_PERIOD)

        # Recovery actions (full_reset / reprovision_stale) make blocking,
        # synchronous ensure_channel calls (5 s timeout each) across every
        # channel — on a flaky radiod that can exceed the 3 min systemd
        # watchdog and SIGABRT the process mid-recovery.  Run them in the
        # default executor so the event loop stays free to pet the watchdog
        # (_watchdog_loop) while recovery proceeds on a worker thread.
        loop = asyncio.get_running_loop()

        # source_key -> consecutive degraded-check count
        degraded_count: Dict[str, int] = {}
        # source_key -> front-end rate at which "all above Nyquist" was logged
        allabove_logged: Dict[str, Optional[int]] = {}

        while self._running:
            try:
                await asyncio.sleep(self.HEALTH_CHECK_INTERVAL)

                for src_key, rm in self.receiver_managers.items():
                    if isinstance(rm, KiwiSourceManager):
                        # Never the radiod ladder below (reprovision_stale,
                        # full_reset, diagnose_radiod_side): see
                        # _kiwi_health_check.
                        await self._kiwi_health_check(loop, src_key, rm)
                        continue
                    active = sum(
                        1 for ch in rm.state.channels.values()
                        if ch.is_active
                    )
                    # ``total`` is the CONFIGURED band count, not the
                    # provisioned count.  When initial ``connect()``
                    # partially fails (e.g. 9 of 17 bands timed out at
                    # ensure_channel), pre-fix code computed total =
                    # len(state.channels) = 9 and active = 9 → "healthy
                    # 9/9", silently masking the 8 missing bands for the
                    # service's lifetime.  Comparing against the
                    # configured count means a partial-provision shows
                    # as 9/17 — degraded → ``reprovision_stale`` now
                    # picks up the missing bands.
                    freqs = rm.config.frequencies or []
                    total = len(freqs)
                    # Bands above the ADC Nyquist are skipped by the
                    # manager, which owns producibility.  They never
                    # provision, so they must not count as missing.
                    skipped = rm.unproducible_freqs()
                    total -= len(skipped & set(freqs))
                    provisioned = len(rm.state.channels)
                    if freqs and total == 0:
                        rate = getattr(rm, "_input_samprate_hz", None)
                        if allabove_logged.get(src_key) != rate:
                            allabove_logged[src_key] = rate
                            logger.error(
                                "Channel health (%s): all configured "
                                "bands above the radiod Nyquist at %s Hz "
                                "— nothing to record, skipping recovery",
                                src_key, rate,
                            )
                        continue
                    allabove_logged.pop(src_key, None)
                    if not freqs or provisioned == 0:
                        # Source has NO provisioned channels — startup
                        # connect() failed (radiod was in trouble at
                        # boot, channel SSRCs not verified within 5 s).
                        # This is the WORST case: 0 active, 0 total,
                        # no cycles ever decoded.  ``reprovision_stale``
                        # can't help (it iterates over existing
                        # channels — there are none).  Go straight to
                        # ``full_reset`` which re-runs the full
                        # connect() flow.  Pre-fix this branch was
                        # ``continue`` — treating "never provisioned"
                        # as "still starting up" — and the dead source
                        # silently stayed dead for hours.
                        n = degraded_count.get(src_key, 0) + 1
                        degraded_count[src_key] = n
                        logger.warning(
                            "Channel health (%s): NEVER PROVISIONED "
                            "(0 channels, degraded check #%d) — "
                            "running full_reset to retry connect()",
                            src_key, n,
                        )
                        try:
                            ok = await loop.run_in_executor(
                                None, rm.full_reset
                            )
                            if ok and rm.state.channels:
                                degraded_count[src_key] = 0
                            else:
                                self._surface_radiod_diagnosis(rm)
                        except Exception:
                            logger.exception(
                                "Channel health (%s): full_reset "
                                "raised on zero-channel recovery",
                                src_key,
                            )
                            self._surface_radiod_diagnosis(rm)
                        continue
                    if active == total:
                        # Recovered (or never failed).  Reset ladder.
                        if degraded_count.get(src_key, 0) > 0:
                            logger.info(
                                "Channel health (%s): recovered to "
                                "%d/%d active — clearing degraded "
                                "counter", src_key, active, total,
                            )
                            degraded_count[src_key] = 0
                        continue
                    # Degraded: bump counter and decide what to do.
                    n = degraded_count.get(src_key, 0) + 1
                    degraded_count[src_key] = n
                    logger.warning(
                        "Channel health (%s): %d/%d active "
                        "(degraded check #%d)",
                        src_key, active, total, n,
                    )
                    try:
                        if n >= 3:
                            # Escalation: full source reset.
                            ok = await loop.run_in_executor(
                                None, rm.full_reset
                            )
                            if ok:
                                # Reconnect succeeded — give it a
                                # full check interval before judging
                                # health again.
                                degraded_count[src_key] = 0
                            else:
                                self._surface_radiod_diagnosis(rm)
                        else:
                            # Cheap recovery: re-provision stale channels.
                            await loop.run_in_executor(
                                None, rm.reprovision_stale
                            )
                    except Exception:
                        logger.exception(
                            "Channel health (%s): recovery action "
                            "raised — will retry next check",
                            src_key,
                        )

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Health check error: {e}")

    async def _kiwi_health_check(self, loop, src_key: str,
                                 rm: KiwiSourceManager) -> None:
        """One health tick for a KiwiSDR source.

        The radiod recovery ladder does not apply.  A KiwiSourceManager
        retries refused, dropped and unreachable channels itself, once per
        2-minute cycle (spec §7b.6), and a rejected password only hourly.
        So a CONNECTED manager is left alone even when check_health() is
        False (every channel refused or auth_failed): a shutdown()+connect()
        here would grab Kiwi channels off that cadence and resend a bad
        password.

        The one case handled here: the Kiwi never answered at startup while
        a sibling source did, so _connect_with_backoff moved on without
        starting it and nothing supervises it.  Retry its connect() once per
        health check until it answers, then start its streams.
        """
        if rm.state.connected:
            return
        logger.warning(
            "Channel health (%s): KiwiSDR has not answered since startup "
            "— retrying connect()", src_key)

        def retry() -> bool:
            rm.shutdown()           # drop the unanswered attempt's channels
            if not rm.connect():
                return False
            rm.start_streams()
            return True

        try:
            if await loop.run_in_executor(None, retry):
                logger.info("Channel health (%s): KiwiSDR answered; "
                            "streams started", src_key)
        except Exception:
            logger.exception(
                "Channel health (%s): KiwiSDR reconnect raised — will "
                "retry next check", src_key)

    def _surface_radiod_diagnosis(self, rm: ReceiverManager) -> None:
        """When reset/reconnect fails, log the radiod-side diagnosis.

        Without this the operator sees only "Channel SSRC X not
        verified within 5.0s" — opaque.  ``rm.diagnose_radiod_side()``
        queries the local radiod systemd unit + journal for the
        actual crash reason (e.g. ``No rx888 data for 5 seconds,
        quitting`` + libusb assertion) and we emit it at WARN so it's
        visible by default and reads as a single coherent block:

            WARN: radiod-side problem detected for radiod:B4-100-rx888mk2-status.local
            WARN:   radiod@B4-100-rx888mk2.service: activating (auto-restart)
            WARN:   recent radiod log:
            WARN:     No rx888 data for 5 seconds, quitting
            WARN:     libusb_handle_events_timeout_completed() timed out
            WARN:     radiod: ...usbi_mutex_lock: Assertion failed.
            WARN:   likely cause: RX888 USB front-end stopped delivering data; ...

        ``None`` return = remote source (no local unit) — log a hint
        to check that host.
        """
        try:
            diag = rm.diagnose_radiod_side()
        except Exception:
            logger.exception(
                "diagnose_radiod_side raised for %s", rm.source_key,
            )
            return
        if diag is None:
            logger.warning(
                "radiod-side problem detected for %s (no LOCAL "
                "systemd unit matches; this source is REMOTE — "
                "check radiod / network on the host that serves "
                "%s)",
                rm.source_key, rm._status_address,
            )
            return
        # Log each line as its own WARN so the journal renders them
        # as a clean block instead of one mega-line.
        header = f"radiod-side problem detected for {rm.source_key}"
        logger.warning(header)
        for line in diag.split("\n"):
            logger.warning("  %s", line)

    def _get_status_dict(self) -> Dict:
        """Build status dictionary (used by both file and IPC)."""
        status = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "uptime_seconds": time.time() - self._start_time if self._start_time else 0,
            "running": self._running,
            "config": {
                "radiod_address": self.config.radiod.status_address,
                "port": self.config.radiod.port,
                "frequencies": len(self.config.frequencies),
            },
        }
        
        status["executor_backlog"] = self._executor_backlog()
        status["executor_workers"] = self.executor._max_workers
        status["decode_backlog"] = self._backlog_monitor.as_dict()
        # What the backlog has actually cost: decodes killed by their timeout,
        # decodes that outran their cycle, and cycles never decoded at all.
        status["decode_health"] = DECODE_HEALTH.summary()
        _rfs = getattr(self.wav_writer, "ring_fs", None) if self.wav_writer else None
        if _rfs is not None:
            status["ring_fs"] = _rfs.to_dict()
        status["impulse_noise"] = IMPULSES.summary()
        if self._memprofile:
            current, peak = tracemalloc.get_traced_memory()
            status["tracemalloc"] = {
                "current_mb": round(current / 1e6, 2),
                "peak_mb": round(peak / 1e6, 2),
            }

        if self.receiver_managers:
            # Per-source status sub-dicts.  Single-source deployments
            # get a one-entry dict; multi-source surfaces each radiod's
            # health independently.
            status["sources"] = {
                src_key: rm.get_status()
                for src_key, rm in self.receiver_managers.items()
            }

        if self.timing_service:
            status["timing"] = self.timing_service.get_status()

        # band_recorders dict key is (source_key, ssrc); flatten to
        # "<source_key>/<ssrc>" so the JSON output stays
        # string-keyed (no tuple keys in JSON).
        status["band_recorders"] = {
            f"{source_key}/{ssrc}": recorder.get_stats()
            for (source_key, ssrc), recorder in self.band_recorders.items()
        }
        status["timing_authority_applied"] = self._applied_state()

        return status

    def _applied_state(self) -> Optional[Dict]:
        """The §3 ``timing_authority_applied`` block for this instance —
        the shared rule over every band's correlation anchor (populated
        iff each anchored band is corrected; channel counts attached)."""
        from hamsci_dsp.timing import applied_state_for_anchors
        return applied_state_for_anchors(
            (getattr(r.sync_strategy, "anchor", None)
             for r in self.band_recorders.values()),
            client_radiod=self.config.radiod.status_address,
        )

    def _write_status(self, path: Path) -> None:
        """Write status to JSON file, and the applied-state file beside it
        that ``wspr-recorder inventory --json`` (another process) reads."""
        try:
            status = self._get_status_dict()
            with open(path, 'w') as f:
                json.dump(status, f, indent=2)
        except Exception as e:
            logger.error(f"Failed to write status: {e}")
            return
        from hamsci_dsp.timing import write_applied_state
        write_applied_state(
            path.with_name("timing-authority.json"),
            status.get("timing_authority_applied"),
        )
    
    # -------------------------------------------------------------------------
    # IPC Handlers
    # -------------------------------------------------------------------------
    
    def _ipc_status(self, params: Optional[Dict]) -> Dict:
        """IPC: Get full status."""
        return self._get_status_dict()
    
    def _ipc_timing(self, params: Optional[Dict]) -> Dict:
        """IPC: Get timing information."""
        if not self.timing_service:
            return {"error": "Timing service not initialized"}
        return self.timing_service.get_status()
    
    def _ipc_bands(self, params: Optional[Dict]) -> Dict:
        """IPC: Get configured bands and their status.

        With multiple sources, the same band may be served by more than
        one radiod.  Each (source, band) gets its own entry keyed by
        "<source_key>/<band>" so colliding band names across sources
        don't clobber each other.
        """
        bands = {}
        for (source_key, ssrc), recorder in self.band_recorders.items():
            key = f"{source_key}/{recorder.band_name}"
            bands[key] = {
                "frequency_hz": recorder.frequency_hz,
                "source_key": source_key,
                "band_name": recorder.band_name,
                "ssrc": ssrc,
                "synced": recorder._synced,
                "ring_minutes": recorder._ring.minutes_available,
                "current_minute_samples": recorder._ring.current_minute_sample_count,
                "packets_received": recorder.stats.packets_received,
                "periods_emitted": recorder.stats.periods_emitted,
                "decode_modes": [m.value for m in recorder.current_modes()],
            }
        return {"bands": bands, "count": len(bands)}

    def _ipc_band_status(self, params: Optional[Dict]) -> Dict:
        """IPC: Get status for a specific band.

        Accepts ``band`` plus optional ``source`` to disambiguate when
        multiple sources serve the same band.  Without ``source`` the
        first matching recorder wins (matches the legacy single-source
        behaviour).
        """
        if not params or "band" not in params:
            return {"error": "Missing 'band' parameter"}

        band_name = params["band"]
        want_source = params.get("source")
        for (source_key, ssrc), recorder in self.band_recorders.items():
            if recorder.band_name != band_name:
                continue
            if want_source is not None and source_key != want_source:
                continue
            stats = recorder.get_stats()
            stats["source_key"] = source_key
            stats["ssrc"] = ssrc
            return stats

        return {"error": f"Band not found: {band_name}"}
    
    def _ipc_health(self, params: Optional[Dict]) -> Dict:
        """IPC: Quick health check."""
        healthy = True
        issues = []
        
        if not self._running:
            healthy = False
            issues.append("Not running")
        
        if self.receiver_managers:
            # A source is unhealthy if its check_health() reports so.
            # We surface a per-source breakdown to make multi-source
            # operator-side diagnosis tractable.
            unhealthy = [
                src_key for src_key, rm in self.receiver_managers.items()
                if not rm.check_health()
            ]
            if unhealthy:
                healthy = False
                issues.append(
                    f"No active channels on {len(unhealthy)}/"
                    f"{len(self.receiver_managers)} source(s): "
                    f"{', '.join(unhealthy)}"
                )
        
        active_bands = sum(1 for r in self.band_recorders.values() if r._synced)
        
        backlog = self._executor_backlog()
        # Judge the pool now (a health query must not wait for the minute
        # sampler) with the monitor's stuck/growing rules; the old flat
        # "> 4 x workers" test missed a slow slide and cried at the :00 spike.
        assessment = self._backlog_monitor.assess(self._backlog_snapshot())
        if assessment.level == "warn":
            issues.append(assessment.reason)
        # The backlog monitor says "falling behind now"; these say what was
        # already lost.  A killed decode or a dropped cycle is unhealthy.
        health_issues = DECODE_HEALTH.issues()
        if health_issues:
            issues.extend(health_issues)
            if DECODE_HEALTH.summary(window_s=3600.0)["cycles_missed"]:
                healthy = False

        return {
            "healthy": healthy,
            "issues": issues,
            "active_bands": active_bands,
            "total_bands": len(self.band_recorders),
            "uptime_seconds": time.time() - self._start_time if self._start_time else 0,
            "executor_backlog": backlog,
            "executor_workers": self.executor._max_workers,
            "decode_backlog": assessment.as_dict(),
            "decode_health": DECODE_HEALTH.summary(window_s=3600.0),
            # Advice, not faults: these never make the recorder unhealthy.
            "advisories": IMPULSES.advisories(),
        }
    
    def _ipc_decode_health(self, params: Optional[Dict]) -> Dict:
        """IPC: the decode-health ledger — which cycles the decoders did not
        finish in time.  ``params={"hours": N}`` changes the window (24 h
        default)."""
        hours = 24.0
        if params and "hours" in params:
            try:
                hours = float(params["hours"])
            except (TypeError, ValueError):
                pass
        return DECODE_HEALTH.summary(window_s=hours * 3600.0)

    def _ipc_impulse_noise(self, params: Optional[Dict]) -> Dict:
        """IPC: per-band impulse noise — which bands a noise blanker would help."""
        return IMPULSES.summary()

    def _ipc_config(self, params: Optional[Dict]) -> Dict:
        """IPC: Get configuration summary."""
        return {
            "output_dir": self.config.recorder.output_dir,
            "sample_format": self.config.recorder.sample_format,
            "sample_rate": self.config.channel_defaults.sample_rate,
            "radiod_address": self.config.radiod.status_address,
            "port": self.config.radiod.port,
            "frequencies": self.config.frequencies,
            "max_file_age_minutes": self.config.recorder.max_file_age_minutes,
            "max_files_per_band": self.config.recorder.max_files_per_band,
        }
    
    async def _setup_ipc_server(self) -> None:
        """Initialize and start IPC server."""
        self.ipc_server = IPCServer(
            socket_path=self.config.recorder.ipc_socket,
        )
        
        # Register handlers
        self.ipc_server.register("status", self._ipc_status)
        self.ipc_server.register("timing", self._ipc_timing)
        self.ipc_server.register("bands", self._ipc_bands)
        self.ipc_server.register("band_status", self._ipc_band_status)
        self.ipc_server.register("health", self._ipc_health)
        self.ipc_server.register("decode_health", self._ipc_decode_health)
        self.ipc_server.register("impulse_noise", self._ipc_impulse_noise)
        self.ipc_server.register("config", self._ipc_config)
        
        await self.ipc_server.start()
        logger.info(f"IPC server started: {self.config.recorder.ipc_socket}")
    
    @staticmethod
    def _sd_notify(message: bytes) -> None:
        """Send one datagram to systemd's notify socket (Type=notify).

        No-op when not running under systemd.  Dependency-free — the
        same stdlib-socket pattern psk-recorder / hfdl-recorder use,
        so wspr-recorder needs no `sdnotify`/`systemd` package.
        """
        addr = os.environ.get("NOTIFY_SOCKET")
        if not addr:
            return
        try:
            import socket
            # Abstract-namespace sockets arrive '@'-prefixed in the env.
            if addr.startswith("@"):
                addr = "\0" + addr[1:]
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
                sock.connect(addr)
                sock.sendall(message)
        except Exception:
            logger.debug("sd_notify %r failed (not under systemd?)", message)

    # Delays between connect attempts while no radiod answers; the last
    # value repeats without end.  AC0G-B2, 2026-10-15 and 2026-11-04: the
    # recorder tried the radiod's mDNS name once, exited 0, and systemd's
    # start limit (10 in 300 s) locked the unit out until a person noticed.
    _CONNECT_RETRY_DELAYS = (5, 10, 20, 40, 60)

    async def _wait_interruptible(self, seconds: float) -> bool:
        """Sleep up to ``seconds``; return True if shutdown was requested.

        The episode's _EpisodeGuard thread pets the watchdog meanwhile.
        """
        try:
            await asyncio.wait_for(self._shutdown_event.wait(), timeout=seconds)
            return True
        except asyncio.TimeoutError:
            return False

    async def _connect_with_backoff(self) -> int:
        """Connect every source; while none connects, wait and retry.

        Returns the number of connected sources, or 0 if shutdown arrived
        first.  Sources that connected in a round proceed even if their
        siblings failed (existing behaviour); the retry covers the case
        where no source answered.  Sends READY=1 and a waiting STATUS
        before the first wait so Type=notify's start timeout never fires.
        """
        keys = list(self.receiver_managers.keys())
        waiting_since = None
        attempt = 0
        guard = None
        try:
            while True:
                connect_results = await asyncio.gather(
                    *[
                        asyncio.to_thread(self.receiver_managers[k].connect)
                        for k in keys
                    ],
                    return_exceptions=True,
                )
                n_connected = 0
                failed = []
                for k, res in zip(keys, connect_results):
                    if isinstance(res, Exception):
                        failed.append(k)
                        if attempt == 0:
                            logger.error("Source %s: connect raised: %s", k, res)
                    elif res:
                        n_connected += 1
                    else:
                        failed.append(k)
                        if attempt == 0:
                            logger.error(
                                "Source %s: failed to connect to radiod", k)
                if n_connected:
                    if waiting_since is not None:
                        logger.info(
                            "radiod reachable after %.0f s; resuming startup",
                            time.monotonic() - waiting_since,
                        )
                        self._sd_notify(b"STATUS=running")
                    return n_connected
                addrs = ", ".join(
                    str(getattr(self.receiver_managers[k], "_status_address", k))
                    for k in keys
                )
                for k in failed:  # drop the half-built control/listener
                    try:
                        self.receiver_managers[k].shutdown()
                    except Exception:
                        logger.debug("teardown after failed try", exc_info=True)
                if waiting_since is None:
                    waiting_since = time.monotonic()
                    guard = _EpisodeGuard(
                        lambda m: self._sd_notify(m),
                        ("ka9q.control", "ka9q.utils",
                         "wspr_recorder.receiver_manager"),
                    )
                    guard.start()
                    logger.warning(
                        "radiod unreachable at %s; staying up and retrying "
                        "(5 s, doubling to 60 s, without end)", addrs,
                    )
                    self._sd_notify(
                        b"READY=1\nSTATUS=waiting for radiod " + addrs.encode()
                    )
                    for k in keys:
                        self.receiver_managers[k].quiet_failures = True
                delay = self._CONNECT_RETRY_DELAYS[
                    min(attempt, len(self._CONNECT_RETRY_DELAYS) - 1)
                ]
                attempt += 1
                if await self._wait_interruptible(delay):
                    return 0
        finally:
            if guard is not None:
                guard.stop()
            for k in keys:  # a later full_reset() failure must log at ERROR
                self.receiver_managers[k].quiet_failures = False

    def _kiwi_sources_idle(self) -> bool:
        """True when every source is a KiwiSDR holding no channel right now
        (all refused, auth_failed, unreachable or awaiting reconnect).

        No samples is then expected, not a wedge: each KiwiSourceManager
        retries its channels itself once per 2-minute cycle (and has its
        own stall watchdog), and a systemd restart would only re-grab Kiwi
        channels off that cadence and resend a rejected password (spec
        §7b.6).  A station with any radiod source never qualifies, so the
        radiod ingestion watchdog is unchanged.

        That trust needs someone retrying: each manager's supervisor
        thread must be alive, or (a Kiwi that never answered, so never
        started) the health loop's connect() retry owns it.  A connected
        manager with a dead supervisor does not qualify, so systemd
        restarts the station.  Managers changing under us (shutdown or
        rebuild on another thread) read as not idle.
        """
        try:
            managers = list(self.receiver_managers.values())
            return bool(managers) and all(
                isinstance(rm, KiwiSourceManager)
                and rm.channels_obtained() == 0
                and (rm.supervisor_alive() or not rm.state.connected)
                for rm in managers)
        except Exception:  # noqa: BLE001 — fail safe: no exemption
            return False

    def _total_samples_received(self):
        """Sum of RTP samples ingested across all band recorders.  Advances
        continuously while radiod streams (independent of band activity);
        freezes when ingestion stalls.  None on any error so the watchdog
        fails safe and keeps pinging."""
        try:
            return sum(
                br.stats.samples_received
                for br in self.band_recorders.values()
            )
        except Exception:
            return None

    async def _startup_timeout_feeder(self) -> None:
        """Keep systemd's TimeoutStartSec from firing during a long startup.

        connect()/start_streams run in worker threads (event loop stays
        free), but on a flaky radiod connect() can take minutes — per-channel
        5 s verify timeouts plus the provisioning spacing.  READY=1 is only
        sent after they finish, so without this systemd's TimeoutStartSec
        (3 min) would SIGTERM us mid-connect and loop forever.
        ``EXTEND_TIMEOUT_USEC`` resets that start timer.  The caller cancels
        this task once startup completes, before READY=1 hands off to
        _watchdog_loop.
        """
        try:
            while True:
                self._sd_notify(b"EXTEND_TIMEOUT_USEC=120000000")  # +120 s
                await asyncio.sleep(45)
        except asyncio.CancelledError:
            pass

    async def _watchdog_loop(self) -> None:
        """Pet the systemd watchdog (WATCHDOG=1), but only while RTP ingestion
        is advancing.

        wspr-recorder@.service is Type=notify with WatchdogSec set; systemd
        kills and restarts us if the pings stop.  Pinging unconditionally
        would keep a *wedged* (not crashed) daemon alive forever; instead
        _ProgressGate withholds the ping once no new samples have arrived for
        the stall window (well above any radiod re-provision window), so
        systemd restarts it.  No-op when the unit has no watchdog
        (WATCHDOG_USEC unset).
        """
        watchdog_usec = os.environ.get("WATCHDOG_USEC")
        if not watchdog_usec:
            return
        try:
            interval = max(int(watchdog_usec) / 1_000_000 / 2, 1.0)
        except ValueError:
            return
        # stall_sec < WatchdogSec(180) and >> the ~50 Hz sample cadence and
        # any radiod re-provision window, so only a real ingestion stall
        # withholds the ping.
        gate = _ProgressGate(stall_sec=90.0)
        while self._running:
            progressing = gate.update(self._total_samples_received(),
                                      time.monotonic())
            if progressing or self._kiwi_sources_idle():
                self._sd_notify(b"WATCHDOG=1")
            else:
                logger.error(
                    "no RTP samples ingested across %d band(s) for the stall "
                    "window; withholding systemd watchdog ping so the unit is "
                    "restarted", len(self.band_recorders),
                )
            try:
                await asyncio.sleep(min(interval, 5.0))
            except asyncio.CancelledError:
                break

    async def run(self) -> None:
        """
        Run the WSPR recorder.
        
        This is the main entry point for the asyncio event loop.
        """
        self._running = True
        self._start_time = time.time()
        self._shutdown_event = asyncio.Event()
        self._loop = asyncio.get_running_loop()

        if self._memprofile and not tracemalloc.is_tracing():
            tracemalloc.start(25)
            logger.info("memprofile: tracemalloc started (25-frame traces)")

        logger.info("Starting WSPR recorder")
        logger.info(f"Output directory: {self.config.recorder.output_dir}")
        logger.info(f"Frequencies: {len(self.config.frequencies)}")
        
        # Initialize timing service. Pass our radiod identifier so sidecars
        # can be compared against hf-timestd's governor_radiod for
        # multi-radiod station disambiguation (see METROLOGY.md §4.5.1).
        self.timing_service = TimingService(
            enable_chrony=True,
            enable_hf_timestd=True,
            authority=self.config.timing.authority,
            client_radiod=self.config.radiod.status_address,
        )
        logger.info(f"Timing service initialized: {self.timing_service.get_status()['best_source']}")
        self.timing_service.check_clock_health()
        
        # Initialize components
        self.wav_writer = WavWriter(
            output_dir=Path(self.config.recorder.output_dir),
            sample_rate=self.config.channel_defaults.sample_rate,
            sample_format=self.config.recorder.sample_format,
            timing_service=self.timing_service,
            # float32 only while the selected wsprd/jt9 read it (the
            # ubersdr set); the wsjtx fallback set reads int16 only.
            float_capable=decoders_read_float,
            # Kiwi slots are timed by the host clock (spec §7b.4); decided
            # by the source's kind, so a custom key= still qualifies.
            host_clock_only=self._is_kiwi_source,
        )

        # Pipeline-v2 DB-direct decode bring-up (no-op when
        # WD_DECODE_VIA_DB is unset/0).  Reporter identity comes from
        # wsprdaemon-client's envgen — see resolve_reporter_identity()
        # for the var precedence + fallback.
        rx_call, rx_grid = resolve_reporter_identity()
        self.spot_sink = SpotSink(
            rx_call=rx_call, rx_grid=rx_grid,
            reporter_id=self._reporter_id,
        )
        # Make the decode mode LOUD at startup, and name the cause when it
        # is off — a silently-disabled SpotSink is exactly how a receiver
        # ends up RECORDING WAVs but never DECODING.  Never let that be
        # silent, and never blame the wrong knob (2026-09-10).
        level, verdict = self.spot_sink.startup_verdict()
        getattr(logger, level)(verdict)
        ring_fs = getattr(self, "ring_fs", None)
        if ring_fs is not None:
            if self.spot_sink.enabled:
                # Only the in-process decoders read period WAVs here, so
                # they can be served from the ring (ring_fs.py).
                self.wav_writer.ring_fs = ring_fs
                from . import band_recorder as _br
                _br.RING_FS_LEASE_EARLY = True
            else:
                logger.warning(
                    "ring_fs: mounted but the spot sink is off (an external "
                    "decoder reads the band directories); writing real WAVs")
        if self.spot_sink.enabled:
            # Persist the callsign-hash table to disk so the (call,
            # hash) mappings learned from <call> announcements survive
            # restarts.  Pre-Phase-7 the DB was in-memory only — every
            # restart lost the cumulative cache, so type-3 spots
            # weren't resolved until the same announcement was
            # observed again.  Path is per-station (shared across
            # bands by design; CallsignDB is itself a singleton).
            #
            # Lives under wspr-recorder's own state directory — created
            # automatically by systemd via StateDirectory=wspr-recorder
            # in the canonical unit, which also adds it to the sandbox's
            # ReadWritePaths.  Standalone runs (no systemd) fall through
            # to the OSError branch below and use in-memory mode.
            callsign_path = Path(
                os.environ.get("STATE_DIRECTORY", "/var/lib/wspr-recorder")
            ) / "callhash" / "wspr-callhash.json"
            try:
                callsign_path.parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                logger.warning(
                    "callsign_db: cannot create %s (%s) — running in-memory",
                    callsign_path.parent, exc,
                )
                callsign_path = None
            self.callsign_db = CallsignDB(
                db_path=callsign_path,
                rx_call=rx_call,
            )
            # CycleBatcher collects per-band spots into a single
            # per-cycle wspr.spots write on a dedicated writer
            # thread.  Sidesteps SQLite's thread-affinity check
            # (BandRecorder's executor runs decodes on per-band
            # worker threads, but only this thread touches the DB).
            self.cycle_batcher = CycleBatcher(self.spot_sink,
                                              on_cycle_dt=self._on_cycle_dt)
            logger.info(
                "pipeline-v2 decode pool enabled (rx_call=%r, rx_grid=%r)",
                rx_call, rx_grid,
            )
            # Cross-rx sync: when multiple sources are configured, the
            # CycleBatcher waits until ALL configured rx have committed
            # their per-rx batch before firing the upload wake.  Result
            # is one wsprnet pump per cycle covering all rx — instead
            # of N (which race wsprnet's server-side cross-rx dedup
            # and cause spurious duplicate rejections — task #48
            # background).  Empty / single-source skips cross-rx
            # sync and falls back to per-flush wake.
            if len(self.config.sources) > 1:
                expected = {src.key for src in self.config.sources}
                self.cycle_batcher.set_expected_rx_sources(expected)
                logger.info(
                    "cycle batcher: cross-rx sync enabled for "
                    "%d rx sources: %s",
                    len(expected), sorted(expected),
                )
            # Per-band-period map — lets CycleBatcher pre-populate
            # expected_bands at the FIRST expect_band call for a
            # cycle (rather than growing the set incrementally as
            # bands report in).  Without this, the completion check
            # ``completed >= expected`` could fire after only the
            # fastest 1-2 bands' decodes finished, producing a
            # premature partial-cycle commit followed by a second
            # cycle-commit log line when the slower bands finally
            # reported.
            from .decode_mode import DECODE_MODE_PERIODS
            # Build the {band_name: [periods]} map once from the
            # shared Config.bands list; every source tunes the same
            # bands so they share this map keyed under each source.
            band_periods: dict = {}
            for band_cfg in self.config.bands:
                try:
                    bname = freq_to_band_name(band_cfg.frequency)
                except Exception:
                    continue
                periods: list = []
                for mode_str in band_cfg.modes:
                    try:
                        m = DecodeMode(mode_str)
                    except ValueError:
                        continue
                    p = DECODE_MODE_PERIODS.get(m)
                    if p and p not in periods:
                        periods.append(p)
                if periods:
                    band_periods[bname] = periods
            if band_periods:
                bands_by_source = {}
                for src in self.config.sources:
                    per = band_periods
                    sched = self._scheduled_modes(src.key)
                    if sched:
                        # A schedule's per-window modes add periods.
                        per = {b: list(ps) for b, ps in band_periods.items()}
                        for f, modes in sched.items():
                            ps = per.setdefault(freq_to_band_name(f), [])
                            for m in modes:
                                p = DECODE_MODE_PERIODS.get(DecodeMode(m))
                                if p and p not in ps:
                                    ps.append(p)
                    bands_by_source[src.key] = per
                self.cycle_batcher.set_bands_by_source(bands_by_source)
                logger.info(
                    "cycle batcher: band-period pre-registration "
                    "enabled for %d source(s), %d bands per source",
                    len(bands_by_source),
                    len(band_periods),
                )
        
        # Spawn one ReceiverManager per configured source.  Each runs
        # against its own radiod control plane; band recorders are
        # disambiguated by (source_key, ssrc) so colliding SSRCs from
        # different radiods don't clobber each other.  Single-source
        # configs produce a one-entry dict (legacy behaviour intact).
        # A kind = "kiwisdr" source gets a KiwiSourceManager instead.
        for src in self.config.sources:
            self.receiver_managers[src.key] = self._make_receiver_manager(src)
        logger.info(
            "Configured %d source(s): %s",
            len(self.receiver_managers),
            ", ".join(self.receiver_managers.keys()),
        )

        try:
            # Provision all channels across every source.  Per-source
            # failures are independently logged; the recorder keeps
            # running as long as at least one source connected.
            #
            # Parallel across sources (2026-05-22): each rm.connect()
            # talks to a different radiod (different status_address,
            # different multicast group) so calls are independent.
            # Pre-2026-05-22 this was a serial loop — on B4-100's
            # 3-rx config that meant ~3.6 min of provisioning instead
            # of ~1 min.  The chrony gate inside connect() is
            # process-latched (see receiver_manager) so all 3 rx
            # share the single 10-60 s chrony wait, not 3× it.
            # Extend systemd's start timeout while the (now spaced, possibly
            # slow on a flaky radiod) provisioning runs; cancelled once
            # MultiStreams are up, before READY=1.
            startup_feeder = asyncio.create_task(self._startup_timeout_feeder())
            logger.info("Connecting to radiod (parallel across %d source(s))...",
                        len(self.receiver_managers))
            keys = list(self.receiver_managers.keys())
            n_connected = await self._connect_with_backoff()
            if n_connected == 0:
                # Only reachable on shutdown during the wait.
                startup_feeder.cancel()
                return

            # Start shared-socket MultiStreams (begins sample delivery)
            # for every connected source.  Also parallelized.
            logger.info("Starting MultiStreams (parallel)...")
            await asyncio.gather(
                *[
                    asyncio.to_thread(rm.start_streams)
                    for rm in self.receiver_managers.values()
                    if rm.state.connected
                ],
                return_exceptions=True,
            )

            # Startup provisioning finished — stop extending the start
            # timeout; _watchdog_loop (created below) takes over after READY=1.
            startup_feeder.cancel()

            # Start IPC server
            await self._setup_ipc_server()

            # In-process hs-uploader (v3 Phase A — replaces
            # wd-upload-hs@.service).  start() exits cleanly when
            # WSPR_USE_HS_UPLOADER is unset, when WD_RECEIVER_CALL/GRID
            # are missing, or when hs-uploader isn't installed — none
            # of those should block the recorder itself from running.
            self._start_uploader()
            
            # Start background tasks
            cleanup_task = asyncio.create_task(self._cleanup_loop())
            status_task = asyncio.create_task(self._status_loop())
            health_task = asyncio.create_task(self._health_check_loop())
            memprofile_task = asyncio.create_task(self._memprofile_loop())
            backlog_task = asyncio.create_task(self._backlog_loop())
            lifetime_task = asyncio.create_task(self._lifetime_keepalive_loop())
            watchdog_task = asyncio.create_task(self._watchdog_loop())

            logger.info("WSPR recorder running")

            # Tell systemd start-up succeeded (Type=notify).  Until this
            # READY=1 the unit sits in `activating`; without it systemd
            # times out at TimeoutStartSec and restarts us in a loop.
            self._sd_notify(b"READY=1")
            logger.info("sd_notify READY=1 sent")

            # Wait for shutdown signal
            await self._shutdown_event.wait()

            # Cancel background tasks
            cleanup_task.cancel()
            status_task.cancel()
            health_task.cancel()
            memprofile_task.cancel()
            backlog_task.cancel()
            lifetime_task.cancel()
            watchdog_task.cancel()

            try:
                await asyncio.gather(
                    cleanup_task, status_task, health_task, memprofile_task,
                    backlog_task, lifetime_task,
                    return_exceptions=True,
                )
            except Exception:
                pass
            
        finally:
            await self._shutdown()
    
    def _start_uploader(self) -> None:
        """Construct and start the hs-uploader pump thread.

        Uses ``WsprUploaderHs.from_env()`` so the identity inputs
        (``WD_RECEIVER_CALL``/``WD_RECEIVER_GRID``/``WD_SFTP_SERVERS``)
        come from the same env file ``resolve_reporter_identity``
        already reads.  Construction errors are non-fatal: an
        operator with no callsign configured (or no
        ``WSPR_USE_HS_UPLOADER`` flag) still gets a working recorder
        — they simply ship nothing.
        """
        try:
            self.uploader = WsprUploaderHs.from_env()
        except ValueError as exc:
            logger.info(
                "hs-uploader: env-validation skipped uploader (%s)", exc,
            )
            return
        try:
            self.uploader.start()
        except Exception:
            logger.exception("hs-uploader: failed to start; recorder continues")
            return
        if self.uploader.is_active:
            logger.info("hs-uploader: in-process pump thread active")
            # Wire the cycle batcher's wake hook to the uploader so
            # every committed cycle nudges the pump immediately,
            # cutting decode→ship latency from up to one
            # PUMP_INTERVAL_SEC (60 s) to a few hundred ms.  Replaces
            # the legacy SIGUSR1+pidfile dance retired post-Phase-A.
            if self.cycle_batcher is not None:
                self.cycle_batcher.set_wake_callback(self.uploader.wake)
                logger.info(
                    "hs-uploader: cycle-batcher wake callback wired"
                )

    async def _shutdown(self) -> None:
        """Shutdown the recorder gracefully."""
        logger.info("Shutting down WSPR recorder...")
        self._running = False

        # Stop the hs-uploader pump thread first so it has a chance
        # to flush any in-flight batches before the rest of the
        # service unwinds.  Bounded by hs-uploader's own join timeout
        # (5 s default); failure here is non-fatal.
        if self.uploader is not None:
            try:
                self.uploader.stop()
            except Exception as e:
                logger.error(f"Error stopping hs-uploader: {e}")

        # Flush all band recorders
        for recorder in self.band_recorders.values():
            try:
                recorder.flush()
            except Exception as e:
                logger.error(f"Error flushing recorder: {e}")
        
        # Stop IPC server
        if self.ipc_server:
            await self.ipc_server.stop()

        # Disconnect from every configured radiod (stops all
        # MultiStreams).  Per-source failures don't propagate — we
        # always tear them all down on shutdown.
        for src_key, rm in self.receiver_managers.items():
            try:
                rm.shutdown()
            except Exception as exc:
                logger.error("Source %s: shutdown raised: %s", src_key, exc)
        
        # Shutdown thread pool
        self.executor.shutdown(wait=True, cancel_futures=False)

        # Drain the cycle batcher BEFORE closing the sink — its
        # stop() flushes any pending cycle's spots through to the
        # underlying Writer.  Ordering is critical:
        #   1. executor.shutdown (above) drains in-flight
        #      _on_period_complete jobs; the last spots get
        #      cycle_batcher.add()ed.
        #   2. cycle_batcher.stop() joins the writer thread and
        #      flushes any cycle whose deadline hasn't yet hit.
        #   3. spot_sink.close() then commits + closes the
        #      hs_uploader.sink.Writer.
        if self.cycle_batcher is not None:
            try:
                self.cycle_batcher.stop()
            except Exception as e:
                logger.error(f"Error stopping cycle batcher: {e}")
        # Flush + close the pipeline-v2 sink so any buffered rows
        # land on disk before the process exits.
        if self.spot_sink is not None:
            try:
                self.spot_sink.flush()
                self.spot_sink.close()
            except Exception as e:
                logger.error(f"Error closing spot sink: {e}")

        if self._memprofile and tracemalloc.is_tracing():
            tracemalloc.stop()
        
        # Write final status
        status_path = Path(self.config.recorder.output_dir) / self.config.recorder.status_file
        self._write_status(status_path)
        
        logger.info("WSPR recorder stopped")
    
    def request_shutdown(self) -> None:
        """Request graceful shutdown."""
        if self._shutdown_event:
            loop = getattr(self, "_loop", None)
            if loop is not None and loop.is_running():
                # Event.set() from a signal handler never wakes the selector;
                # a 60 s startup wait then ends only at the next timer.
                loop.call_soon_threadsafe(self._shutdown_event.set)
            else:
                self._shutdown_event.set()


def setup_logging(verbose: bool = False, log_file: Optional[str] = None) -> None:
    """Configure logging."""
    level = logging.DEBUG if verbose else logging.INFO
    
    handlers = [logging.StreamHandler(sys.stdout)]
    
    if log_file:
        handlers.append(logging.FileHandler(log_file))
    
    logging.basicConfig(
        level=level,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        handlers=handlers,
    )
    
    # Reduce noise from libraries
    logging.getLogger("ka9q").setLevel(logging.WARNING)


def main() -> int:
    """Main entry point."""
    parser = argparse.ArgumentParser(
        description="WSPR audio recorder using ka9q-radio RTP streams",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  wspr-recorder -c config.toml
  wspr-recorder -c config.toml -v
  wspr-recorder -c config.toml --output-dir /tmp/wspr
        """,
    )
    
    parser.add_argument(
        "-c", "--config",
        required=False, default=None,
        help="Path to config.toml (overrides --instance resolution)",
    )
    parser.add_argument(
        "--instance", default=None,
        help="Reporter-ID instance (loads /etc/wspr-recorder/<instance>.toml "
             "when present; falls back to shared config otherwise). "
             "See sigmond's MULTI-INSTANCE-ARCHITECTURE.md §6.",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Enable verbose logging",
    )
    parser.add_argument(
        "--log-file",
        help="Log to file in addition to stdout",
    )
    parser.add_argument(
        "--output-dir",
        help="Override output directory from config",
    )
    parser.add_argument(
        "--memprofile",
        action="store_true",
        help="Enable tracemalloc; log top allocators every minute. "
             "Also exposes tracemalloc totals via IPC status.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version="wspr-recorder 0.1.0",
    )
    
    args = parser.parse_args()

    # WD_MEMPROFILE=1 in the env file is equivalent to --memprofile on
    # the command line.  The wd-ka9q-record systemd wrapper has no flag
    # passthrough, so this env-var knob is the way to enable tracemalloc
    # without editing the wrapper.  Unset / 0 / empty / "false" all leave
    # it off.
    if not args.memprofile:
        env_val = os.environ.get("WD_MEMPROFILE", "").strip().lower()
        if env_val in ("1", "true", "yes", "on"):
            args.memprofile = True

    # Setup logging
    setup_logging(verbose=args.verbose, log_file=args.log_file)

    # Disable transparent huge pages (THP) for this process.  Default
    # THP behavior caused RSS to climb ~40 MB/min on a 13-band station
    # because per-cycle numpy slice copies (5.76 MB / 14.4 MB each) get
    # mmap-backed by 2 MB pages that the kernel only releases when the
    # entire 2 MB region is free — fragmentation prevents that.  With
    # THP off, allocations use 4 KiB pages that are returned to the OS
    # individually on munmap.  See _malloc_trim.disable_transparent_hugepages
    # for the full rationale; this is what made the historical
    # `RuntimeMaxSec=45min` restart unnecessary.
    from ._malloc_trim import disable_transparent_hugepages
    if disable_transparent_hugepages():
        logger.info("disabled transparent hugepages for this process "
                    "(prevents RSS growth from per-cycle numpy slice "
                    "fragmentation)")
    
    # Phase-3/4 cutover (sigmond MULTI-INSTANCE-ARCHITECTURE.md §4):
    # prefer per-instance config when --instance is given and the file
    # exists; fall back to legacy shared config with a deprecation
    # warning otherwise.  --config (-c) still wins over both.
    try:
        resolved_config_path = resolve_config_path(
            instance=args.instance,
            explicit_path=Path(args.config) if args.config else None,
        )
    except NoOwnConfig as e:
        logger.error("%s Exiting without restart (EX_CONFIG 78).", e)
        return 78

    # Load configuration
    try:
        config = load_config(str(resolved_config_path))
    except FileNotFoundError as e:
        logger.error(f"Config file not found: {e}")
        return 1
    except ValueError as e:
        logger.error(f"Invalid configuration: {e}")
        return 1

    # Fail FAST (not crash-loop) when the radiod address is the unconfigured
    # sentinel.  sigmond seeds new recorder configs with
    # RADIOD_STATUS_PLACEHOLDER, which can never resolve; without this guard
    # the Type=notify daemon aborts in connect(), systemd Restart=always
    # respawns it, and it hammers ~10 restarts before StartLimit lockout
    # (observed at greenfield bring-up).  Exit EX_CONFIG (78) — listed in the
    # unit's RestartPreventExitStatus — so systemd stops cleanly with a clear
    # message.  A real-but-currently-unreachable radiod is NOT caught here
    # (that stays transient -> keep retrying, which is correct for boot order).
    _placeholders = placeholder_status_addresses(config)
    if _placeholders:
        logger.error(
            "radiod status address is unconfigured (placeholder %r). Run "
            "`wspr-recorder config init` (or `sudo smd bringup`) to set the "
            "real radiod mDNS status name, then start the service. Exiting "
            "without restart (EX_CONFIG 78).",
            RADIOD_STATUS_PLACEHOLDER,
        )
        return 78

    # Per-instance config carries reporter_id in its [instance] block;
    # legacy shared config has None, and we deliberately do NOT fall
    # back to args.instance.  During the cutover, args.instance is the
    # systemd %i which is typically a radiod identifier (e.g.
    # "my-rx888"), not a reporter ID — using it as reporter_id would
    # propagate a misleading value into spot rows.  Leave reporter_id
    # None; spot_to_row's row-construction layer falls back to
    # radiod_id (the existing legacy field's semantic) so the row
    # field is still present, honestly tagged.  Operators set a real
    # reporter_id by populating the [instance] block in the per-
    # instance config (sigmond Phase 8 `smd instance migrate` is the
    # planned interactive setup path).
    reporter_id = extract_reporter_id(resolved_config_path)
    logger.info(
        "wspr-recorder daemon: reporter_id=%s, config=%s",
        reporter_id or "<derived from radiod_id at row time>",
        resolved_config_path,
    )

    # Override output directory if specified
    if args.output_dir:
        config.recorder.output_dir = args.output_dir

    # Create recorder
    recorder = WsprRecorder(
        config, memprofile=args.memprofile, reporter_id=reporter_id,
    )
    
    # Setup signal handlers
    def signal_handler(sig, frame):
        logger.info(f"Received signal {sig}, shutting down...")
        recorder.request_shutdown()
    
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    # ring_fs (opt-in): serve period WAVs from the ring buffers.  Mounted
    # here, on the main thread, because libfuse replaces the SIGINT/SIGTERM/
    # SIGHUP handlers when it starts and RingFS.start puts ours back.
    ring_fs = None
    if os.environ.get("WSPR_RING_FS", "") == "1":
        from .ring_fs import RingFS, inherited_fuse_fd
        # Default outside the trees that cleanup and status tools walk
        # (B3-dev review): systemd's RuntimeDirectory= when the unit sets
        # one ($RUNTIME_DIRECTORY), else <output_dir>/.ringfs.
        rt = (os.environ.get("RUNTIME_DIRECTORY") or "").split(":")[0]
        mnt = os.environ.get("WSPR_RING_FS_DIR") or (
            str(Path(rt) / "ringfs") if rt else
            str(Path(config.recorder.output_dir) / ".ringfs"))
        # An fd from the unit (ring_fs_mount, as root) is served as is: the
        # recorder then needs no privilege to mount.
        candidate = RingFS(Path(mnt), fuse_fd=inherited_fuse_fd())
        if candidate.start():
            ring_fs = candidate
    recorder.ring_fs = ring_fs

    # Run
    try:
        asyncio.run(recorder.run())
        return 0
    except KeyboardInterrupt:
        logger.info("Interrupted")
        return 0
    except Exception as e:
        logger.error(f"Fatal error: {e}", exc_info=True)
        return 1
    finally:
        if ring_fs is not None:
            ring_fs.stop()


if __name__ == "__main__":
    sys.exit(main())
