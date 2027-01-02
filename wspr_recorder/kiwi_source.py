"""KiwiSourceManager: one KiwiSDR feeding BandRecorders, one channel per band.

The ReceiverManager counterpart for a ``kind = "kiwisdr"`` ``[[source]]``.
Each configured band gets its own Kiwi WebSocket audio channel
(:class:`KiwiChannel`); its ~12000 Hz audio is resampled to exactly 12000 Hz
(:class:`StreamResampler`, a passthrough for an external-clock Kiwi) and
handed to the band's sink with a :class:`KiwiStreamQuality`, whose sample
counter stands in for the RTP timestamp.

Channel policy (spec §7b.6, never fight web listeners for channels):

* a refused (``too_busy``, a non-password ``badp``) or unreachable channel
  is retried once per 2-minute WSPR cycle, never in a tight loop;
* a rejected password (``badp=1``) is a configuration fault: logged as
  one and retried only every ``AUTH_RETRY_S``;
* a channel that drops mid-cycle (or goes silent for ``stall_timeout_s``)
  is reported to the sink as dropped and reconnected for the next cycle.
  On reconnect the sink's ``on_stream_restored`` resets the recorder so no
  stale samples are stitched across the outage.  The outage is NOT put in
  ``batch_gaps`` (the fresh timeline would charge it to the next, whole
  cycle); it is logged and counted (``outage_count``,
  ``outage_missing_s`` in ``get_status()``).

Every retry is for one cycle, the one starting at the next even minute,
and opens ``RECONNECT_LEAD_S`` before that boundary so its first audio
anchors on it; a band gets at most one attempt per cycle.  A band is
unproducible (the cycle batcher stops waiting for it) from the moment it
loses its channel, and producible again from the minute boundary its
first post-reconnect audio anchors on, never for the cycle it joined.

Every cycle the manager logs ``kiwisdr:<host>:<port>: N of M channels
obtained``; ``get_status()`` carries the same two numbers.

Locking: each band has its own ``band.lock``; the sink callbacks
(``on_samples``, ``on_stream_dropped``/``restored``) and
``on_band_producible`` run under it, so the lock order is band.lock ->
whatever those callbacks take (BandRecorder, the cycle batcher's lock).
Nothing here takes band.lock while holding a lock of the callee's.  The
manager lock ``_lock`` guards the cycle check-and-set and the ``_closed``
flag; it is never held while a band lock is taken.  ``KiwiChannel.stop()``
joins the channel's threads, so it is only called with no lock held.

KiwiChannel objects are single-use: every connection attempt builds a new
one through ``channel_factory``.  ``clock`` (wall-clock seconds) and
``channel_factory`` are injectable so tests run on fake time.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

import numpy as np

from . import __version__
from .config import Config, SourceConfig, freq_to_band_name
from .decode_mode import DecodeMode
from .kiwi_channel import KiwiChannel
from .kiwi_schedule import (active_entry, active_modes, effective_boundary,
                            next_change, schedule_zone, stopping_modes)
from .kiwi_resample import StreamResampler
from .kiwi_status import fetch_kiwi_status, status_int
from .receiver_manager import ChannelSink, ChannelState

logger = logging.getLogger(__name__)

OUT_RATE = 12000
CYCLE_S = 120
# A connected channel with no audio for this long is treated as dropped
# (KiwiChannel has no watchdog of its own; a Kiwi frame is ~43 ms).
STALL_TIMEOUT_S = 10.0
# How long connect() waits for every channel's first answer, and how long
# after a cycle boundary the "N of M" line waits for retries to settle.
CONNECT_TIMEOUT_S = 10.0
SUPERVISOR_PERIOD_S = 1.0
# A due band is (re)opened this long before the next even minute, so its
# first audio arrives before the boundary and the recorder anchors on it
# (a channel opened just after the boundary anchors a minute late and
# loses that cycle too).
RECONNECT_LEAD_S = 10.0
# A rejected password (badp=1) is retried this rarely: it is a config
# fault, but the operator may fix the Kiwi's password without a restart.
AUTH_RETRY_S = 3600
# Band schedule: a channel moving to another band is retuned this long
# before the boundary.  The arriving band's recorder syncs on that boundary
# (its first audio comes before it); the audio still in flight on the old
# frequency, up to ~latency, lands before the boundary and is discarded.
# The leaving band's last seconds are padded (pad_to_minute_end): a WSPR or
# FST4W-120 transmission ends ~111.6 s into the cycle, so they are silence.
HANDOVER_LEAD_S = 3.0

USER_AGENT = f"wspr-recorder_v{__version__}"

# Band states.
_CONNECTING = "connecting"
_CONNECTED = "connected"
_REFUSED = "refused"          # too_busy / down / redirect: retry next cycle
_UNREACHABLE = "unreachable"  # never connected: retry next cycle
_BAD_RATE = "bad_rate"        # rate outside 11990..12010: retry next cycle
_DROPPED = "dropped"          # lost after connecting: reconnect next cycle
_AUTH_FAILED = "auth_failed"  # wrong password: retried every AUTH_RETRY_S
_STOPPED = "stopped"
_IDLE = "idle"                # not in the schedule's active entry

_RETRY_STATES = (_REFUSED, _UNREACHABLE, _BAD_RATE, _DROPPED, _AUTH_FAILED)
# Waiting for a channel the Kiwi has none of right now: a lower-priority
# band may hand over its channel (band schedule, _rebalance).
_WANTS_SLOT = (_REFUSED, _UNREACHABLE, _DROPPED)
_AUTH_RETRY_CYCLES = max(1, AUTH_RETRY_S // CYCLE_S)


@dataclass
class KiwiGap:
    """A stretch of audio the Kiwi never delivered (BandRecorder reads
    ``duration_samples``; it caps the value itself)."""
    duration_samples: int
    start_time: float = 0.0


@dataclass
class KiwiStreamQuality:
    """The StreamQuality attributes BandRecorder.on_samples reads.

    ``first_rtp_timestamp + total_samples_delivered`` is the synthetic RTP
    timestamp: a count of 12000 Hz samples delivered, monotonic for the
    life of the band.  ``batch_gaps`` holds only the current batch's gaps.
    """
    first_rtp_timestamp: int = 0
    total_samples_delivered: int = 0
    batch_gaps: List[KiwiGap] = field(default_factory=list)
    sample_rate: int = OUT_RATE
    total_samples_expected: int = 0
    total_gaps_filled: int = 0
    rtp_packets_received: int = 0
    rtp_packets_expected: int = 0
    rtp_packets_lost: int = 0
    rtp_packets_late: int = 0
    rtp_packets_duplicate: int = 0
    rtp_packets_resequenced: int = 0


@dataclass
class _Band:
    freq_hz: int
    band_name: str
    ssrc: int
    channel_state: ChannelState
    sink: ChannelSink
    quality: KiwiStreamQuality = field(default_factory=KiwiStreamQuality)
    lock: threading.RLock = field(default_factory=threading.RLock)
    status: str = _STOPPED
    channel: Optional[KiwiChannel] = None
    generation: int = 0
    resampler: Optional[StreamResampler] = None
    last_audio_t: Optional[float] = None
    gap_from: Optional[float] = None      # last audio before an outage
    outage_count: int = 0                 # reconnects after an outage
    outage_missing_s: float = 0.0         # wall-clock seconds those lost
    awaiting_restore: bool = False        # an outage happened; reset on reconnect
    retry_cycle: Optional[int] = None     # next cycle to attempt (see tick)
    attempt_cycle: Optional[int] = None   # the cycle the last _open was for
    awaiting_producible: bool = False     # connected; producible on 1st audio
    opened_at: Optional[float] = None     # when the current attempt started
    producible: Optional[bool] = None
    detail: str = ""
    active: bool = True                   # in the schedule's active entry
    pad_due: Optional[float] = None       # pad the minute once past this
    fed: bool = False                     # its recorder has had audio


class _KiwiManagerState:
    def __init__(self, key: str, host: str, port: int):
        self.connected = False
        self.radiod_address = key
        self.port = port
        self.host = host
        self.channels: Dict[int, ChannelState] = {}


class KiwiSourceManager:
    """Opens one Kiwi channel per configured band and feeds its sink."""

    quiet_failures = False

    def __init__(
        self,
        config: Config,
        sink_factory: Callable[[int, ChannelState], ChannelSink],
        source: SourceConfig,
        on_band_producible: Optional[Callable[[str, str, bool], None]] = None,
        *,
        clock: Callable[[], float] = time.time,
        channel_factory: Callable[..., KiwiChannel] = KiwiChannel,
        status_fetcher: Callable[..., Optional[dict]] = fetch_kiwi_status,
        stall_timeout_s: float = STALL_TIMEOUT_S,
        connect_timeout_s: float = CONNECT_TIMEOUT_S,
        reconnect_lead_s: float = RECONNECT_LEAD_S,
        start_supervisor: bool = True,
    ):
        self.config = config
        self.sink_factory = sink_factory
        self.source = source
        self.source_key = source.key
        self._on_band_producible = on_band_producible
        self._clock = clock
        self._channel_factory = channel_factory
        self._status_fetcher = status_fetcher
        # /status cache: one fetch per cycle per source (failures included).
        # _status_lock is a leaf lock; the fetch never runs under band.lock.
        self._status_lock = threading.Lock()
        self._status_cycle: Optional[int] = None
        self._status_cache: Optional[dict] = None
        self._stall_timeout_s = stall_timeout_s
        self._connect_timeout_s = connect_timeout_s
        self._reconnect_lead_s = reconnect_lead_s
        self._start_supervisor = start_supervisor
        self.state = _KiwiManagerState(source.key, source.host,
                                       source.http_port)
        self._bands: Dict[int, _Band] = {}
        self._lifetime_entries: list = []   # radiod-only; kept for __main__
        self._streaming = False
        self._auth_logged_at: Optional[float] = None
        self._cycle: Optional[int] = None
        self._log_pending_since: Optional[float] = None
        self._settled = threading.Condition()
        self._supervisor: Optional[threading.Thread] = None
        self._stop_supervisor = threading.Event()   # the current supervisor's
        self._lock = threading.Lock()
        self._closed = False   # set by shutdown(): _open starts nothing
        # Band schedule (kiwi_schedule); None = every band all the time.
        self._schedule = source.schedule
        self._sched_tz = (schedule_zone(self._schedule)
                          if self._schedule is not None else None)
        self._band_defaults = {bc.frequency: tuple(bc.modes)
                               for bc in getattr(config, "bands", ())}
        self._applied_idx: Optional[int] = None
        self._applied_modes: Dict[int, tuple] = {}
        self._active_order: List[int] = []     # priority order
        self._pending: Optional[dict] = None
        self._rebalanced_for: Optional[int] = None

    # ---- ReceiverManager surface ---------------------------------------

    def connect(self) -> bool:
        """Open a channel per band; True once the Kiwi has answered.

        Waits (up to ``connect_timeout_s``) for every channel's first
        answer.  Returns False only when no channel got any answer from the
        Kiwi (unreachable): the caller then shuts down and retries.  A Kiwi
        that answers but refuses every channel is connected; its bands are
        retried here, once per cycle.
        """
        now = self._clock()
        with self._lock:
            self._closed = False
            self._cycle = int(now // CYCLE_S)
        for freq_hz in self.config.frequencies:
            if freq_hz in self._bands:
                continue
            band_name = freq_to_band_name(freq_hz)
            cs = ChannelState(frequency_hz=freq_hz, band_name=band_name,
                              ssrc=freq_hz, created_at=now)
            self.state.channels[freq_hz] = cs
            self._bands[freq_hz] = _Band(
                freq_hz=freq_hz, band_name=band_name, ssrc=freq_hz,
                channel_state=cs, sink=self.sink_factory(freq_hz, cs))
        if self._schedule is not None:
            self._apply_initial_entry(now)
            if not self._active_order:
                # An empty window: nothing to open, nothing to wait for.
                self.state.connected = True
                self._log_counts()
                return True
        for band in self._bands.values():
            if band.status == _STOPPED:   # a repeated connect() opens nothing twice
                self._open(band)

        deadline = time.monotonic() + self._connect_timeout_s
        with self._settled:
            while any(b.status == _CONNECTING for b in self._bands.values()):
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self._settled.wait(left)

        answered = any(b.status in (_CONNECTED, _REFUSED, _AUTH_FAILED,
                                    _BAD_RATE)
                       for b in self._bands.values())
        self.state.connected = answered
        if answered:
            self.quiet_failures = False
            self._log_counts()
        else:
            (logger.debug if self.quiet_failures else logger.error)(
                "%s: KiwiSDR unreachable (%s)", self.source_key,
                "; ".join(f"{b.band_name}: {b.detail}"
                          for b in self._bands.values()))
        return answered

    def start_streams(self) -> None:
        """Begin delivering audio to the sinks and start the supervisor."""
        self._streaming = True
        if not self._start_supervisor:
            return
        if self._supervisor is None or not self._supervisor.is_alive():
            # Each supervisor gets its own stop Event, so one that outlived
            # a stop_streams() join timeout still exits and never runs
            # alongside its successor.
            stop = threading.Event()
            self._stop_supervisor = stop
            self._supervisor = threading.Thread(
                target=self._supervise, args=(stop,),
                name=f"kiwi-supervisor-{self.source_key}", daemon=True)
            self._supervisor.start()

    def stop_streams(self) -> None:
        self._streaming = False
        self._stop_supervisor.set()
        sup = self._supervisor
        if sup is not None and sup is not threading.current_thread():
            sup.join(timeout=5)
        if sup is None or not sup.is_alive():
            self._supervisor = None

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
        self.stop_streams()
        for band in list(self._bands.values()):
            with band.lock:
                ch = band.channel
                band.channel = None
                band.generation += 1
                band.status = _STOPPED
            if ch is not None:
                ch.stop()
        self._bands.clear()
        self.state.channels.clear()
        self.state.connected = False

    def supervisor_alive(self) -> bool:
        """True while the supervisor thread (the retries, the stall
        watchdog) is running."""
        sup = self._supervisor
        return sup is not None and sup.is_alive()

    def check_health(self) -> bool:
        # Lock-free reads of per-band fields: each is a single attribute
        # read (atomic under the GIL); a momentarily stale answer is fine.
        now = self._clock()
        if self._schedule is not None and not self._active_order:
            return True                    # an empty window is healthy
        return any(
            b.status == _CONNECTED and b.last_audio_t is not None
            and now - b.last_audio_t < self._stall_timeout_s
            for b in self._bands.values())

    def channels_obtained(self) -> int:
        return sum(1 for b in self._bands.values() if b.status == _CONNECTED)

    def get_status(self) -> dict:
        # Lock-free snapshot, as in check_health(): fields may be from
        # adjacent moments, which a status report tolerates.
        now = self._clock()
        channels = {}
        active = 0
        for ssrc, b in self._bands.items():
            cs = b.channel_state
            is_active = (b.status == _CONNECTED and b.last_audio_t is not None
                         and now - b.last_audio_t < self._stall_timeout_s)
            active += is_active
            channels[ssrc] = {
                "frequency_hz": b.freq_hz,
                "band_name": b.band_name,
                "state": b.status,
                "detail": b.detail,
                "is_active": is_active,
                "samples_received": cs.samples_received,
                "drop_count": cs.drop_count,
                "restore_count": cs.restore_count,
                "outage_count": b.outage_count,
                "outage_missing_s": round(b.outage_missing_s, 3),
                "kiwi_sample_rate": (b.resampler.in_rate
                                     if b.resampler is not None else None),
            }
        return {
            "kind": "kiwisdr",
            "connected": self.state.connected,
            "source_key": self.source_key,
            "host": self.source.host,
            "port": self.source.http_port,
            "channels_obtained": self.channels_obtained(),
            "channels_wanted": self._channels_wanted(),
            "channel_count": len(self._bands),
            "active_channels": active,
            "channels": channels,
            # Whether the Kiwi's own GPS has a fix.  A status field only,
            # never a timing tier: USB-mode audio is timed by the host
            # clock (spec §7b.4).
            # From the cached /status (fixes_min > 0: a fix in the last
            # minute); never fetches here, so False until the first poll.
            "kiwi_gps_fix": (status_int(self._status_cache, "fixes_min")
                             or 0) > 0,
            "schedule": self._schedule_status(now),
        }

    def record_samples(self, ssrc: int, count: int) -> None:
        cs = self.state.channels.get(ssrc)
        if cs is not None:
            cs.last_sample_time = self._clock()
            cs.samples_received += count

    def unproducible_freqs(self) -> set:
        return {f for f, b in self._bands.items() if b.producible is False}

    def read_frontend_ad_over(self, ssrc: int) -> Optional[int]:
        """Kiwi ADC overload count: ``adc_ov`` from /status.

        Kiwi-wide, so every band's ``ssrc`` gets the same value.  Cumulative
        since Kiwi boot (it can reset on a Kiwi restart; the caller's
        overload_delta handles that).  None, never 0, when the Kiwi is
        unreachable or the key is missing.
        """
        return status_int(self._cycle_status(), "adc_ov")

    def _cycle_status(self) -> Optional[dict]:
        """The Kiwi's /status, fetched at most once per 2-minute cycle (an
        unreachable Kiwi is cached as None for the cycle too).  Callers
        must hold no band.lock: the fetch is slow."""
        cycle = int(self._clock() // CYCLE_S)
        with self._status_lock:
            if self._status_cycle != cycle:
                self._status_cache = self._status_fetcher(
                    self.source.host, self.source.http_port)
                self._status_cycle = cycle
            return self._status_cache

    def read_channel_filter_drops(self, ssrc: int) -> Optional[int]:
        return None

    # ---- supervision ---------------------------------------------------

    def _supervise(self, stop: threading.Event) -> None:
        while not stop.wait(SUPERVISOR_PERIOD_S):
            try:
                self.tick()
            except Exception:
                logger.exception("%s: supervisor tick failed", self.source_key)

    def tick(self) -> None:
        """One supervision pass: stall watchdog, pre-boundary retries and
        the per-cycle "N of M" line.  Called every second by the supervisor
        thread (and directly by tests on fake time)."""
        now = self._clock()
        cycle = int(now // CYCLE_S)

        if self._schedule is not None:
            self._schedule_tick(now)
        bands = list(self._bands.values())
        for band in bands:
            if band.pad_due is not None and now >= band.pad_due:
                self._pad(band)
        for band in bands:
            self._check_connecting(band, now)
        if self._streaming:
            for band in bands:
                self._check_stall(band, now)

        with self._lock:
            new_cycle = self._cycle is None or cycle != self._cycle
            if new_cycle:
                self._cycle = cycle
                self._log_pending_since = now
        if self._schedule is not None:
            self._rebalance(now)
        target = self._target_cycle(now)
        pending = self._pending
        for band in bands:
            if pending is not None and band.freq_hz not in pending["order"]:
                continue         # leaving at the pending change: no retry
            with band.lock:
                due = (band.status in _RETRY_STATES
                       and band.retry_cycle is not None
                       and band.retry_cycle <= target)
            if due:
                self._open(band)

        if self._log_pending_since is not None:
            settling = any(b.status == _CONNECTING
                           for b in self._bands.values())
            if (not settling
                    or now - self._log_pending_since >= self._connect_timeout_s):
                self._log_counts()

    def _target_cycle(self, now: float) -> int:
        """The cycle an attempt opened at ``now`` is for: the current one
        until ``reconnect_lead_s`` before its end, then the next."""
        return int((now + self._reconnect_lead_s) // CYCLE_S)

    def _next_retry_cycle(self, band: _Band, now: float) -> int:
        """The cycle to retry ``band`` for after a failure or drop at
        ``now``: the next one, unless this band already had its attempt
        for that cycle (one attempt per cycle).  Caller holds band.lock."""
        nxt = int(now // CYCLE_S) + 1
        if band.attempt_cycle is not None:
            nxt = max(nxt, band.attempt_cycle + 1)
        return nxt

    def _log_counts(self) -> None:
        self._log_pending_since = None
        logger.info("%s: %d of %d channels obtained", self.source_key,
                    self.channels_obtained(), self._channels_wanted())

    def _check_connecting(self, band: _Band, now: float) -> None:
        """A channel that opened but never finished its handshake (no
        sample_rate/audio_init, no terminal state) is abandoned after
        connect_timeout_s and retried next cycle."""
        with band.lock:
            if (band.status != _CONNECTING or band.opened_at is None
                    or now - band.opened_at <= self._connect_timeout_s):
                return
            ch = band.channel
            band.generation += 1
            band.channel = None
            band.status = _UNREACHABLE
            band.detail = (f"no handshake within "
                           f"{self._connect_timeout_s:g} s")
            band.retry_cycle = self._next_retry_cycle(band, now)
            logger.warning("%s %s: %s; retrying next cycle", self.source_key,
                           band.band_name, band.detail)
            self._set_producible(band, False)
        if ch is not None:
            ch.stop()

    def _check_stall(self, band: _Band, now: float) -> None:
        with band.lock:
            if (band.status != _CONNECTED or band.last_audio_t is None
                    or now - band.last_audio_t < self._stall_timeout_s):
                return
            ch = band.channel
            silent = now - band.last_audio_t
            self._mark_dropped(band, f"no audio for {silent:.0f} s", now)
        if ch is not None:
            ch.stop()

    # ---- channel lifecycle ---------------------------------------------

    def _open(self, band: _Band) -> None:
        # start() runs under band.lock so shutdown(), which stops channels
        # under the same lock after setting _closed, either sees this
        # channel already started or makes us see _closed: no leaked slot.
        # (A real start() only spawns its thread; a callback from it waits
        # for the lock.)
        with band.lock:
            if self._closed:
                return
            band.generation += 1
            gen = band.generation
            band.status = _CONNECTING
            band.retry_cycle = None
            band.attempt_cycle = self._target_cycle(self._clock())
            band.awaiting_producible = False
            ch = self._channel_factory(
                self.source.host, self.source.http_port, band.freq_hz,
                password=self.source.password, user=USER_AGENT,
                on_audio=lambda s, t: self._on_audio(band, gen, s),
                on_state=lambda st, d: self._on_state(band, gen, st, d))
            band.channel = ch
            band.opened_at = self._clock()
            ch.start()

    def _on_state(self, band: _Band, gen: int, state: str, detail: str) -> None:
        now = self._clock()
        with band.lock:
            if gen != band.generation:
                return
            band.detail = detail
            was = band.status
            if state == "connected":
                band.status = _CONNECTED
                band.last_audio_t = now
                band.resampler = StreamResampler(self._rate_of(band))
                logger.info("%s %s (%d Hz): channel obtained, %s",
                            self.source_key, band.band_name, band.freq_hz,
                            detail)
                if band.awaiting_restore:
                    band.awaiting_restore = False
                    band.sink.on_stream_restored(None)
                # Producible once audio flows: see _on_audio.
                band.awaiting_producible = True
            elif state == "auth_failed":
                band.status = _AUTH_FAILED
                band.channel = None
                band.retry_cycle = int(now // CYCLE_S) + _AUTH_RETRY_CYCLES
                # One line per retry round, however many bands failed.
                if (self._auth_logged_at is None
                        or now - self._auth_logged_at >= AUTH_RETRY_S / 2):
                    self._auth_logged_at = now
                    logger.error(
                        "%s: the KiwiSDR rejected the password (%s); check "
                        "password in the [[source]] entry. Retrying in "
                        "%d min.", self.source_key, detail,
                        AUTH_RETRY_S // 60)
                self._set_producible(band, False)
            elif was == _CONNECTED:
                # Any end of a streaming channel is an outage: the recorder
                # must be reset on reconnect and the gap recorded.
                self._mark_dropped(band, f"{state} {detail}".strip(), now)
                if state == "refused":
                    band.status = _REFUSED
                    self._set_producible(band, False)
                elif state == "bad_rate":
                    band.status = _BAD_RATE
                    logger.error("%s %s: Kiwi audio rate %s Hz is not "
                                 "~12000 Hz; channel refused", self.source_key,
                                 band.band_name, detail)
                    self._set_producible(band, False)
            else:
                # refused, bad_rate, or a drop before we ever connected.
                band.status = {"refused": _REFUSED,
                               "bad_rate": _BAD_RATE}.get(state, _UNREACHABLE)
                band.channel = None
                band.retry_cycle = self._next_retry_cycle(band, now)
                log = logger.error if state == "bad_rate" else logger.warning
                if state == "bad_rate":
                    msg = "Kiwi audio rate %s Hz is not ~12000 Hz; channel refused"
                elif state == "refused":
                    msg = "no channel (%s); retrying next cycle"
                else:
                    msg = "Kiwi not reachable (%s); retrying next cycle"
                log("%s %s: " + msg, self.source_key, band.band_name, detail)
                self._set_producible(band, False)
        with self._settled:
            self._settled.notify_all()

    def _mark_dropped(self, band: _Band, reason: str, now: float) -> None:
        """Caller holds band.lock."""
        band.generation += 1          # ignore anything the old channel sends
        band.channel = None
        band.status = _DROPPED
        band.retry_cycle = self._next_retry_cycle(band, now)
        if band.gap_from is None:
            band.gap_from = band.last_audio_t
        band.awaiting_restore = True
        band.awaiting_producible = False
        logger.warning("%s %s: channel dropped (%s); reconnecting before the "
                       "next even minute", self.source_key, band.band_name,
                       reason)
        band.sink.on_stream_dropped(reason)
        # The cycle in progress is lost (the recorder resets on reconnect).
        self._set_producible(band, False)

    def _on_audio(self, band: _Band, gen: int, samples: np.ndarray) -> None:
        now = self._clock()
        with band.lock:
            if gen != band.generation or band.status != _CONNECTED:
                return
            band.last_audio_t = now
            if not self._streaming:
                return
            rs = band.resampler
            rate = self._rate_of(band)
            if rate != rs.in_rate:
                rs.set_in_rate(rate)
            if band.gap_from is not None:
                # The outage is a stats/log item only: on_stream_restored
                # already reset the recorder onto a fresh timeline, so a
                # gap in batch_gaps would be charged to a whole new cycle.
                missing_s = max(0.0, (now - band.gap_from) - len(samples) / rate)
                band.outage_count += 1
                band.outage_missing_s += missing_s
                logger.info("%s %s: audio resumed after an outage of "
                            "%.1f s", self.source_key, band.band_name,
                            missing_s)
                band.gap_from = None
            out = rs.process(samples)
            q = band.quality
            q.batch_gaps = []
            if len(out) == 0:
                return
            q.total_samples_delivered += len(out)
            band.fed = True
            band.sink.on_samples(out, q)
            if band.awaiting_producible:
                # The recorder anchors this first audio on the next minute
                # boundary; the band produces cycles from there on.
                band.awaiting_producible = False
                self._set_producible(band, True,
                                     from_epoch=math.ceil(now / 60.0) * 60.0)

    def _rate_of(self, band: _Band) -> float:
        rate = band.channel.sample_rate if band.channel is not None else None
        return float(rate) if rate else float(OUT_RATE)

    # ---- band schedule -------------------------------------------------

    def _channels_wanted(self) -> int:
        if self._schedule is None:
            return len(self.config.frequencies)
        return len(self._active_order)

    def _entry_plan(self, idx: Optional[int]):
        """(priority order, {freq: modes}) of schedule entry ``idx``."""
        if idx is None:
            return [], {}
        entry = self._schedule.entries[idx]
        return list(entry.freqs), active_modes(entry, self._band_defaults)

    def _set_modes(self, band: _Band, modes, from_epoch: float) -> None:
        setter = getattr(band.sink, "set_modes", None)
        if setter is None:
            return
        try:
            setter([DecodeMode(m) for m in modes], from_epoch)
        except Exception:  # noqa: BLE001
            logger.exception("%s %s: set_modes failed", self.source_key,
                             band.band_name)

    def _apply_initial_entry(self, now: float) -> None:
        """At connect: the entry in force now decides which bands open."""
        ae = active_entry(self._schedule, now, self._sched_tz)
        idx = ae[1] if ae else None
        order, modes = self._entry_plan(idx)
        self._applied_idx, self._applied_modes = idx, modes
        self._active_order = order
        self._pending = None
        for f, band in self._bands.items():
            with band.lock:
                band.active = f in modes
                if band.active:
                    self._set_modes(band, modes[f], 0.0)
                elif band.status == _STOPPED:
                    band.status = _IDLE
                    band.detail = "not in the schedule's active entry"
                    self._set_producible(band, False)
        logger.info("%s: schedule entry %s in force: %s", self.source_key,
                    repr(self._schedule.entries[idx].at) if idx is not None
                    else "(none)",
                    " ".join(freq_to_band_name(f) for f in order) or "no bands")

    def _schedule_tick(self, now: float) -> None:
        p = self._pending
        if p is None:
            # The entry in force now (a change found late: at startup's
            # edge, after a clock step), else the next one, taken up early
            # enough to open channels reconnect_lead_s before its boundary.
            ae = active_entry(self._schedule, now, self._sched_tz)
            idx = ae[1] if ae else None
            late = idx != self._applied_idx
            if not late:
                ae = next_change(self._schedule, now, self._sched_tz)
                if ae is None:
                    return
                idx = ae[1]
            order, modes = self._entry_plan(idx)
            if order == self._active_order and modes == self._applied_modes:
                if late:
                    self._applied_idx = idx      # same bands, same modes
                return
            stop = stopping_modes(self._applied_modes, modes)
            resolved = ae[0]
            if late:
                b = effective_boundary(
                    max(resolved, now + HANDOVER_LEAD_S + 1.0), stop)
            else:
                b = effective_boundary(resolved, stop)
                if now < b - self._reconnect_lead_s - 1.0:
                    return                       # not yet
            p = self._pending = {"idx": idx, "boundary": b, "order": order,
                                 "modes": modes, "opened": False,
                                 "handed": False, "retune_to": []}
            old = self._active_order
            logger.info(
                "%s: schedule entry %s (at %s) takes effect at %s: %s",
                self.source_key,
                repr(self._schedule.entries[idx].at) if idx is not None
                else "(none)",
                time.strftime("%H:%MZ", time.gmtime(resolved)),
                time.strftime("%H:%MZ", time.gmtime(b)),
                " ".join([f"+{freq_to_band_name(f)}" for f in order
                          if f not in old]
                         + [f"-{freq_to_band_name(f)}" for f in old
                            if f not in order]) or "modes only")
        b = p["boundary"]
        if not p["opened"] and now >= b - self._reconnect_lead_s:
            p["opened"] = True
            self._pre_open(p)
        if not p["handed"] and now >= b - HANDOVER_LEAD_S:
            p["handed"] = True
            self._hand_over(p, now)
        if p["handed"] and now >= b:
            self._finish_change(p, now)
            self._pending = None

    def _pre_open(self, p: dict) -> None:
        """At boundary - reconnect_lead_s: arriving bands no leaving
        band's channel can be retuned to get new connections now, so their
        first audio anchors on the boundary.  The highest-priority arriving
        bands get the retunes: a slot we hold is surer than a new one."""
        old, new = self._active_order, p["order"]
        arriving = [f for f in new if f not in old]
        donors = [f for f in old if f not in new
                  and self._bands[f].status == _CONNECTED]
        n_retune = min(len(arriving), len(donors))
        p["retune_to"] = arriving[:n_retune]
        for f in arriving[n_retune:]:
            self._activate(self._bands[f], p)
            self._open(self._bands[f])

    def _activate(self, band: _Band, p: dict) -> None:
        with band.lock:
            band.active = True
            band.retry_cycle = None
            self._set_modes(band, p["modes"][band.freq_hz], p["boundary"])

    def _hand_over(self, p: dict, now: float) -> None:
        """At boundary - HANDOVER_LEAD_S: retune leaving bands' channels to
        arriving bands, and set the new modes of bands that stay."""
        old, new, b = self._active_order, p["order"], p["boundary"]
        for f in new:
            if f in old and tuple(p["modes"][f]) != tuple(self._applied_modes.get(f, ())):
                with self._bands[f].lock:
                    self._set_modes(self._bands[f], p["modes"][f], b)
        receivers = [f for f in p["retune_to"]
                     if self._bands[f].status in (_IDLE, _STOPPED)]
        donors = [f for f in old if f not in new
                  and self._bands[f].status == _CONNECTED]
        for out_f, in_f in zip(donors, receivers):
            self._activate(self._bands[in_f], p)
            self._retune(self._bands[out_f], self._bands[in_f], b, now,
                         leaving=True)
        for in_f in receivers[len(donors):]:     # a donor dropped meanwhile
            self._activate(self._bands[in_f], p)
            self._open(self._bands[in_f])

    def _retune(self, out: _Band, inn: _Band, boundary: float, now: float,
                *, leaving: bool) -> bool:
        """Move ``out``'s open channel to ``inn``: same Kiwi slot, new
        frequency.  ``out`` stops receiving now and is padded at the
        boundary.  ``leaving``: ``out`` left the schedule (idle); otherwise
        it waits for a channel like a refused band.  False when the retune
        failed and ``inn`` was opened afresh instead."""
        first, second = sorted((out, inn), key=lambda x: x.freq_hz)
        stale = None
        with first.lock, second.lock:
            ch = out.channel
            if self._closed or ch is None or out.status != _CONNECTED:
                ok = False
            else:
                out.generation += 1
                out.channel = None
                out.awaiting_producible = False
                out.pad_due = boundary
                out.retry_cycle = None
                if leaving:
                    out.status = _IDLE
                    out.active = False
                    out.detail = f"retuned to {inn.band_name}"
                else:
                    out.status = _REFUSED
                    out.detail = f"gave its channel to {inn.band_name}"
                    out.retry_cycle = int(boundary // CYCLE_S) + 1
                inn.generation += 1
                gen = inn.generation
                ch.rebind(
                    on_audio=lambda smp, t: self._on_audio(inn, gen, smp),
                    on_state=lambda st, d: self._on_state(inn, gen, st, d))
                ok = ch.retune(inn.freq_hz)
                if ok:
                    inn.channel = ch
                    inn.status = _CONNECTED
                    inn.detail = f"retuned from {out.band_name}"
                    inn.retry_cycle = None
                    inn.attempt_cycle = int(boundary // CYCLE_S)
                    inn.opened_at = now
                    inn.last_audio_t = now
                    inn.resampler = StreamResampler(self._rate_of(inn))
                    if inn.awaiting_restore:
                        inn.awaiting_restore = False
                        inn.sink.on_stream_restored(None)
                    inn.awaiting_producible = True
                    logger.info("%s: channel retuned %s -> %s for %s",
                                self.source_key, out.band_name, inn.band_name,
                                time.strftime("%H:%MZ", time.gmtime(boundary)))
                else:
                    stale = ch
        if stale is not None:
            stale.stop()
        if not ok:
            logger.warning("%s: retune %s -> %s failed; opening a channel "
                           "for %s instead", self.source_key, out.band_name,
                           inn.band_name, inn.band_name)
            self._open(inn)
        return ok

    def _finish_change(self, p: dict, now: float) -> None:
        """At the boundary: leaving bands close (if they still hold a
        channel), are padded and stop counting from this boundary on."""
        old, new, b = self._active_order, p["order"], p["boundary"]
        for f in old:
            if f in new:
                continue
            band = self._bands[f]
            ch = None
            with band.lock:
                if band.status != _IDLE:
                    ch = band.channel
                    band.channel = None
                    band.generation += 1
                    band.status = _IDLE
                    band.detail = "not in the schedule's active entry"
                    band.retry_cycle = None
                    band.awaiting_producible = False
                band.active = False
                band.pad_due = b
            if ch is not None:
                ch.stop()
            self._pad(band)
            with band.lock:
                self._set_producible(band, False, from_epoch=b)
        self._active_order = list(new)
        self._applied_modes = dict(p["modes"])
        self._applied_idx = p["idx"]
        self._log_counts()

    def _pad(self, band: _Band) -> None:
        """Finish the band's minute in progress (its audio stopped on
        purpose before the boundary) and mark its recorder stale."""
        with band.lock:
            if band.pad_due is None:
                return
            band.pad_due = None
            band.awaiting_restore = band.fed
            try:
                n = band.sink.pad_to_minute_end()
            except Exception:  # noqa: BLE001
                logger.exception("%s %s: pad failed", self.source_key,
                                 band.band_name)
                return
            if n:
                logger.info("%s %s: last %.1f s of the cycle padded",
                            self.source_key, band.band_name, n / OUT_RATE)

    def _rebalance(self, now: float) -> None:
        """Just before a cycle boundary: a higher-priority band waiting for
        a channel takes the channel of the lowest-priority band that has
        one (spec §4.5).  Web listeners are never touched: only our own
        channels move.  Once per cycle."""
        b = (int(now // CYCLE_S) + 1) * CYCLE_S
        if now < b - HANDOVER_LEAD_S or self._rebalanced_for == b:
            return
        if self._pending is not None and self._pending["boundary"] == b:
            return                      # the schedule change owns this boundary
        self._rebalanced_for = b
        order = self._active_order
        rank = {f: i for i, f in enumerate(order)}
        waiting = [f for f in order if self._bands[f].status in _WANTS_SLOT]
        holding = [f for f in order if self._bands[f].status == _CONNECTED]
        while waiting and holding and rank[waiting[0]] < rank[holding[-1]]:
            hi, lo = waiting.pop(0), holding.pop()
            logger.info("%s: %s waits for a channel; %s (lower priority) "
                        "gives up its own", self.source_key,
                        self._bands[hi].band_name, self._bands[lo].band_name)
            self._retune(self._bands[lo], self._bands[hi], b, now,
                         leaving=False)
            with self._bands[lo].lock:
                self._set_producible(self._bands[lo], False, from_epoch=b)

    def _schedule_status(self, now: float) -> Optional[dict]:
        if self._schedule is None:
            return None
        idx = self._applied_idx
        nc = next_change(self._schedule, now, self._sched_tz)
        by = lambda pred: [b.band_name for f, b in self._bands.items()
                           if pred(f, b)]
        return {
            "entry": (self._schedule.entries[idx].at
                      if idx is not None else None),
            "entry_index": idx,
            "timezone": self._schedule.timezone or "host",
            "next_change_at": (time.strftime("%Y-%m-%dT%H:%MZ",
                                             time.gmtime(nc[0]))
                               if nc else None),
            "pending_boundary": (time.strftime(
                "%Y-%m-%dT%H:%MZ", time.gmtime(self._pending["boundary"]))
                if self._pending else None),
            "active": [freq_to_band_name(f) for f in self._active_order],
            "idle": by(lambda f, b: not b.active),
            "waiting": by(lambda f, b: b.active and b.status in _RETRY_STATES),
        }

    def _set_producible(self, band: _Band, producible: bool,
                        from_epoch: Optional[float] = None) -> None:
        if band.producible is producible:
            return
        band.producible = producible
        cb = self._on_band_producible
        if cb is None:
            return
        try:
            if from_epoch is None:
                cb(self.source_key, band.band_name, producible)
            else:
                cb(self.source_key, band.band_name, producible,
                   from_epoch=from_epoch)
        except Exception:  # noqa: BLE001
            logger.exception("on_band_producible callback failed")
