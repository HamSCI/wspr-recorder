"""
Configuration parsing and validation for wspr-recorder.

Reads config.toml and provides validated configuration objects.
"""

import os
import sys
import re
import logging
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, List, Optional

if TYPE_CHECKING:
    from .kiwi_schedule import KiwiSchedule

from .decode_mode import VALID_MODE_STRINGS

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

logger = logging.getLogger(__name__)


# Per-instance config layout — sigmond MULTI-INSTANCE-ARCHITECTURE.md §4.
DEFAULT_CONFIG_PATH = Path(
    os.environ.get("WSPR_RECORDER_CONFIG", "/etc/wspr-recorder/config.toml"),
)
PER_INSTANCE_CONFIG_DIR = Path("/etc/wspr-recorder")


class NoOwnConfig(Exception):
    """This instance has no config of its own on a station whose other
    instances have theirs."""


def _instances_with_own_config() -> list:
    """The instances whose /etc/wspr-recorder/<instance>.toml carries an
    [instance] block, by name."""
    out = []
    try:
        files = sorted(PER_INSTANCE_CONFIG_DIR.glob("*.toml"))
    except OSError:
        return out
    for f in files:
        if f.name == DEFAULT_CONFIG_PATH.name:
            continue
        try:
            text = f.read_text(errors="replace")
        except OSError:
            continue
        if any(line.strip().startswith("[instance]") for line in text.splitlines()):
            out.append(f.stem)
    return out


def resolve_config_path(
    instance: Optional[str] = None,
    explicit_path: Optional[Path] = None,
) -> Path:
    """Resolve which config file to load for this invocation.

    Resolution order (most → least specific):
      1. `explicit_path` (operator passed --config / -c) — always wins.
      2. `$WSPR_RECORDER_CONFIG` env var — explicit override.
      3. `/etc/wspr-recorder/<instance>.toml` when `instance` is given
         and the file exists — the per-instance v0.8 world (sigmond's
         MULTI-INSTANCE-ARCHITECTURE.md §4).
      4. `/etc/wspr-recorder/config.toml` (legacy shared) — emits a
         DeprecationWarning when `instance` was given but the
         per-instance file does not exist (operator hasn't run
         `sudo smd instance migrate` yet).  When other instances here do
         have their own file, raises NoOwnConfig instead.
      5. `/etc/wspr-recorder/config.toml` (legacy shared) silently
         when no instance was given (pre-instance world).
    """
    if explicit_path is not None:
        return Path(explicit_path)
    env_override = os.environ.get("WSPR_RECORDER_CONFIG")
    if env_override:
        return Path(env_override)
    if instance:
        per_instance = PER_INSTANCE_CONFIG_DIR / f"{instance}.toml"
        if per_instance.exists():
            return per_instance
        # A unit may still carry the older spelling, AC0G=B4 for AC0G-B4.toml.
        from ._reporter_id import to_key
        try:
            same_receiver = PER_INSTANCE_CONFIG_DIR / f"{to_key(instance)}.toml"
        except ValueError:
            same_receiver = per_instance
        if same_receiver.exists():
            return same_receiver
        # The shared file is for a station that never moved to per-instance
        # configs.  Where other instances have theirs, it holds somebody
        # else's settings: on SIGMA (2026-12-29) an instance without a config
        # recorded SIGMA's own radio a second time and uploaded it under
        # another receiver's name.
        others = _instances_with_own_config()
        if others:
            raise NoOwnConfig(
                f"wspr-recorder@{instance} has no config of its own: {per_instance} "
                f"is missing, while {', '.join(others)} on this station "
                f"{'has one' if len(others) == 1 else 'have theirs'}. Create it, or "
                f"stop this instance:  sudo systemctl disable --now "
                f"'wspr-recorder@{instance}'"
            )
        warnings.warn(
            f"per-instance config {per_instance} not found; falling "
            f"back to legacy shared config {DEFAULT_CONFIG_PATH}. "
            f"Migrate this host with `sudo smd instance migrate` "
            f"(MULTI-INSTANCE-ARCHITECTURE.md §6) — the legacy path "
            f"will be removed after the deprecation window.",
            DeprecationWarning,
            stacklevel=2,
        )
    return DEFAULT_CONFIG_PATH


def extract_reporter_id(config_or_path) -> Optional[str]:
    """Read the reporter ID from the per-instance `[instance]` block.

    Accepts either a raw TOML dict (already parsed) or a Path to a
    TOML file (reads it).  The `[instance]` block is sigmond's
    addition and isn't part of wspr-recorder's `Config` dataclass —
    `load_config()` ignores it — so this helper walks the raw TOML
    independently.

    Returns None when the config has no `[instance]` block (legacy
    shared-config world).  Callers fall back to a derived identifier
    (e.g. the systemd instance name or radiod_id) so every spot row
    still carries a meaningful reporter_id during the deprecation
    window.
    """
    if isinstance(config_or_path, dict):
        raw = config_or_path
    else:
        path = Path(config_or_path)
        if not path.exists():
            return None
        try:
            with open(path, "rb") as f:
                raw = tomllib.load(f)
        except (OSError, tomllib.TOMLDecodeError):
            return None
    inst = raw.get("instance")
    if not isinstance(inst, dict):
        return None
    rid = inst.get("reporter_id")
    if not isinstance(rid, str) or not rid:
        return None
    return rid


# WSPR frequency bands with wsprdaemon-compatible directory names
WSPR_BANDS = {
    136000: "2200",
    474200: "630",
    1836600: "160",
    3568600: "80",
    3592600: "80eu",
    5287200: "60",
    5364700: "60eu",
    7038600: "40",
    10138700: "30",
    13553900: "22",
    14095600: "20",
    18104600: "17",
    21094600: "15",
    24924600: "12",
    28124600: "10",
    40680000: "8",
    50293000: "6",
}


def parse_frequency(freq_str: str) -> int:
    """
    Parse frequency string to Hz.
    
    Supports formats:
    - "14095600" (plain Hz)
    - "14m095600" (MHz with 'm' separator)
    - "474k200" (kHz with 'k' separator)
    - "14.0956e6" (scientific notation)
    
    Args:
        freq_str: Frequency string
        
    Returns:
        Frequency in Hz as integer
        
    Raises:
        ValueError: If format is invalid
    """
    freq_str = freq_str.strip().lower()
    
    # Handle MHz format: "14m095600" -> 14095600
    if 'm' in freq_str and not 'e' in freq_str:
        match = re.match(r'^(\d+)m(\d+)$', freq_str)
        if match:
            mhz = int(match.group(1))
            remainder = int(match.group(2))
            # Pad remainder to 6 digits (Hz within MHz)
            remainder_str = match.group(2).ljust(6, '0')[:6]
            return mhz * 1_000_000 + int(remainder_str)
    
    # Handle kHz format: "474k200" -> 474200
    if 'k' in freq_str:
        match = re.match(r'^(\d+)k(\d+)$', freq_str)
        if match:
            khz = int(match.group(1))
            remainder = int(match.group(2))
            # Pad remainder to 3 digits (Hz within kHz)
            remainder_str = match.group(2).ljust(3, '0')[:3]
            return khz * 1_000 + int(remainder_str)
    
    # Handle scientific notation or plain integer
    try:
        return int(float(freq_str))
    except ValueError:
        raise ValueError(f"Invalid frequency format: {freq_str}")


def freq_to_band_name(freq_hz: int) -> str:
    """
    Get band name for a frequency.
    
    Args:
        freq_hz: Frequency in Hz
        
    Returns:
        Band name (e.g., "20m") or frequency string if unknown
    """
    return WSPR_BANDS.get(freq_hz, f"{freq_hz}Hz")


@dataclass
class ChannelDefaults:
    """Default settings for channels."""
    sample_rate: int = 12000
    mode: str = "usb"
    encoding: str = "f32"
    agc: bool = False
    gain: float = 0.0
    low: int = 1300
    high: int = 1700

    @classmethod
    def from_dict(cls, data: dict) -> 'ChannelDefaults':
        return cls(
            sample_rate=data.get("sample_rate", 12000),
            mode=data.get("mode", "usb"),
            encoding=data.get("encoding", "f32"),
            # Policy 2026-10-23: no per-channel AGC, fixed 0 dB.  The keys
            # are read for old configs but never honored.
            agc=False,
            gain=0.0,
            low=data.get("low", 1300),
            high=data.get("high", 1700),
        )


@dataclass
class RadiodConfig:
    """Radiod connection settings (legacy single-source shape).

    Retained as a *fallback* — when ``Config.sources`` is empty, the
    bootstrap code in ``__main__`` synthesises one :class:`SourceConfig`
    from this section so existing single-radiod deployments continue
    to work unchanged.
    """
    status_address: str = "hf.local"
    port: int = 5004


@dataclass
class SourceConfig:
    """One SDR source feeding this recorder.

    Today a "source" is always a radiod control plane; ``key`` is the
    operator-facing stable identifier (matches sigmond.sources.SourceKey
    string form, e.g. ``radiod:bee1-status.local``) and is what spots
    will carry as their ``rx_source`` tag once the spot-payload change
    lands (phase 3b).  ``status_address`` is the mDNS hostname the
    ReceiverManager dials; ``label`` is the operator-friendly display
    name (free-form, may be edited without invalidating selections).

    When the recorder is configured with multiple sources, one
    ReceiverManager is instantiated per entry — each with its own
    radiod control connection, its own multicast group(s), and its
    own ssrc registry.  Per-source band_recorders all share a single
    output_dir / wav_writer / spot_sink so the downstream pipeline
    (CycleBatcher → hs-uploader) sees one aggregate stream.
    """
    key: str                  # "radiod:<host>" — matches sigmond.sources
    status_address: str       # radiod mDNS status name
    label: str = ""           # operator-friendly display name (optional)
    port: int = 5004          # ka9q-radio RTP port; rarely overridden
    # KiwiSDR sources (Phase 4c): ``kind == "kiwisdr"`` sources are
    # reached over HTTP/WebSocket at host:http_port, not via radiod;
    # ``status_address`` stays "" and ``key`` is kiwisdr:<host>:<port>.
    kind: str = "radiod"      # "radiod" | "kiwisdr"
    host: str = ""            # kiwisdr only
    http_port: int = 8073     # kiwisdr only
    channels: int = 0         # kiwisdr only: concurrent audio channels
    password: str = ""        # kiwisdr only: optional user password
    # kiwisdr only: dB added to the noise row's levels (calibration against
    # wsprdaemon on the same Kiwi); 0.0 until measured.
    noise_offset_db: float = 0.0
    # kiwisdr only: the band schedule ([[source.schedule]]); None means the
    # fixed [[band]] list.  schedule_errors holds parse errors for validate().
    schedule: Optional["KiwiSchedule"] = None
    schedule_errors: List[str] = field(default_factory=list)


def _derive_radiod_id(status_address: str) -> str:
    """Strip common trailing pieces from the mDNS status name.

    Mirrors contract._instance_id so env-override lookups use the same key
    that inventory --json reports as `radiod_id`.
    """
    base = (status_address or "").strip()
    for suffix in ("-status.local", ".local"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    return base or "default"


def resolve_radiod_status(config: "Config") -> None:
    """No-op kept for back-compat with internal callers.

    Phase 6 cutover (RADIOD-IDENTIFICATION.md §3.1) removed the
    RADIOD_<ID>_STATUS env override.  The TOML `[radiod] status`
    field is the only source of truth for the mDNS multicast name;
    operators who used the env override should edit the TOML.
    """
    return None


@dataclass
class TimingConfig:
    """Timing source configuration."""
    authority: str = "auto"  # "rtp", "fusion", "auto"


@dataclass
class ProcessingConfig:
    """Processing-side options that don't fit channel/recorder/timing.

    radiod_lifetime_frames opts every channel into ka9q-radio's LIFETIME
    self-destruct timer (ka9q-python ≥3.13.0, radiod ≥0f8b622).  Channels
    auto-destruct after this many radiod main-loop frames (~50 Hz at the
    default 20 ms blocktime, so 6000 ≈ 2 min).  The recorder refreshes
    lifetime on every active SSRC every (frames / 4) seconds while
    running.

    **Default is 0 (infinite — an explicit LIFETIME 0, no keep-alive)**.
    The recorder always sends the tag: radiod gives a dynamic channel
    created without one its default lifetime, which ka9q-radio PR #316
    sets to 20 s.  A finite value is off by default to avoid a
    keepalive-vs-expiry race in radiod that wedges channels:

      * Under load with multiple sources, the keepalive thread can slip
        past the channel idle window.
      * When a finite-lifetime channel expires before its keepalive
        arrives, `set_channel_lifetime` sends an 18-byte packet with
        only OUTPUT_SSRC + COMMAND_TAG + LIFETIME + EOL — no freq /
        samprate / dest TLVs.
      * Radiod's `radio_status.c` new-SSRC branch (lookup_chan returns
        NULL for the destroyed channel) calls `create_chan` to clone
        from Template defaults, then runs `decode_radio_commands` on
        the bare packet — which has nothing but LIFETIME to apply.
      * The channel sticks at Template defaults forever
        (samprate=24000, freq=0, default advertised data group).

    Use a positive value only on hosts where the trade-off is worth it:
    if the recorder crashes hard, finite-lifetime channels self-clean
    within ~2 min, while infinite-lifetime channels need manual
    `tune` or radiod restart to clear.  Verified on a 3-source host
    (B4-100 + bee1 + bee2, 51 channels): default 6000 wedged the
    local 17 channels within ~6 min; switching to 0 cleared the wedge
    and held all 51 channels synced.
    """
    radiod_lifetime_frames: int = 0

@dataclass
class BandConfig:
    """Per-band configuration with decode modes."""
    frequency: int  # Hz
    modes: List[str] = field(default_factory=lambda: ["W2"])

    def validate(self) -> List[str]:
        errors = []
        if not self.modes:
            errors.append(f"Band {self.frequency}: no modes configured")
        for m in self.modes:
            if m not in VALID_MODE_STRINGS:
                errors.append(
                    f"Band {self.frequency}: invalid mode {m!r}, "
                    f"must be one of {sorted(VALID_MODE_STRINGS)}"
                )
        return errors


@dataclass
class RecorderConfig:
    """General recorder configuration."""
    output_dir: str = "/tmp/wspr-recorder"
    ipc_socket: str = "/tmp/wspr-recorder/control.sock"
    status_file: str = "status.json"
    max_file_age_minutes: int = 60
    max_files_per_band: int = 35
    sample_format: str = "float32"  # "int16" or "float32"

    @classmethod
    def from_dict(cls, data: dict) -> 'RecorderConfig':
        return cls(
            output_dir=data["output_dir"],
            ipc_socket=data.get("ipc_socket", "/tmp/wspr-recorder/control.sock"),
            status_file=data.get("status_file", "status.json"),
            max_file_age_minutes=data.get("max_file_age_minutes", 60),
            max_files_per_band=data.get("max_files_per_band", 35),
            sample_format=data.get("sample_format", "float32"),
        )


# The carrier archive lives on disk under the recorder's systemd
# StateDirectory (/var/lib/wspr-recorder, already in the unit's sandbox
# ReadWritePaths), NOT under recorder.output_dir, which is /dev/shm (RAM).
DEFAULT_CARRIER_ARCHIVE_ROOT = "/var/lib/wspr-recorder/carrier-archive"
# During the beta only WW0WWV's carriers are kept: the browser compares them
# with WWV's (docs/CARRIER-ARCHIVE.md).  [] or ["*"] keeps every call.
DEFAULT_CARRIER_ARCHIVE_CALLS = ("WW0WWV",)
_CALL_RE = re.compile(r"^[A-Za-z0-9]+(?:/[A-Za-z0-9]+)*$")


@dataclass
class CarrierArchiveConfig:
    """``[carrier_archive]``: keep each WSPR/FST4W spot's carrier .wav.

    Off by default.  When enabled, the ubersdr decoders' ``wsprd -I DIR``
    and ``jt9 --fst4w --carrier-dir DIR`` write each decode's carrier (its
    modulation removed, 15 Hz 2-channel float IQ) and the recorder files it
    as ``root/YYYYMMDD/RECEIVER/BAND/HHMM_MODE_CALL_RFHZ.wav``.  Day
    directories older than ``max_age_days`` (whole UTC days, today
    included) are deleted, then the oldest days while the file system
    holding ``root`` is fuller than ``max_disk_pct``.  Only the carriers
    of ``calls`` are kept (base call, any case: ``WW0WWV/P`` counts);
    ``[]`` or ``["*"]`` keeps every call.  See docs/CARRIER-ARCHIVE.md.
    """
    enabled: bool = False
    root: str = DEFAULT_CARRIER_ARCHIVE_ROOT
    max_age_days: int = 3
    max_disk_pct: float = 90
    calls: list = field(
        default_factory=lambda: list(DEFAULT_CARRIER_ARCHIVE_CALLS))

    @classmethod
    def from_dict(cls, data: dict) -> 'CarrierArchiveConfig':
        d = cls()
        return cls(
            enabled=data.get("enabled", d.enabled),
            root=data.get("root", d.root),
            max_age_days=data.get("max_age_days", d.max_age_days),
            max_disk_pct=data.get("max_disk_pct", d.max_disk_pct),
            calls=data.get("calls", d.calls),
        )

    # Directories the archive root may be neither equal to nor a parent of
    # (purge deletes YYYYMMDD dirs under root).  Config.validate adds the
    # recorder's output_dir, inside which the root may not be either.
    protected_paths: tuple = ("/var/lib/sigmond", "/var/lib/wspr-recorder")

    @staticmethod
    def validate_root(root: str, protected, inside_forbidden=()) -> List[str]:
        import posixpath
        def norm(p: str) -> str:
            return posixpath.normpath("/" + p.lstrip("/"))
        r = norm(root)
        if r == "/":
            return [f"carrier_archive.root must not be / (got {root!r})"]
        errors = []
        for prot in list(protected) + list(inside_forbidden):
            n = norm(prot)
            if n == r or n.startswith(r + "/"):
                errors.append(
                    f"carrier_archive.root {root!r} is or contains {prot}; "
                    f"give the archive a directory of its own")
        for prot in inside_forbidden:
            n = norm(prot)
            if r.startswith(n + "/"):
                errors.append(
                    f"carrier_archive.root {root!r} is inside {prot} (the "
                    f"WAV output, cleaned by age and often RAM)")
        return errors

    def validate(self) -> List[str]:
        errors = []
        if not isinstance(self.enabled, bool):
            errors.append(
                f"carrier_archive.enabled must be true or false; "
                f"got {self.enabled!r}")
        if not isinstance(self.root, str) or not self.root.startswith("/"):
            errors.append(
                f"carrier_archive.root must be an absolute path; "
                f"got {self.root!r}")
        else:
            errors.extend(self.validate_root(self.root, self.protected_paths))
        if (isinstance(self.max_age_days, bool)
                or not isinstance(self.max_age_days, int)
                or self.max_age_days < 1):
            errors.append(
                f"carrier_archive.max_age_days must be a whole number of "
                f"days >= 1; got {self.max_age_days!r}")
        if (isinstance(self.max_disk_pct, bool)
                or not isinstance(self.max_disk_pct, (int, float))
                or not 0 < self.max_disk_pct <= 100):
            errors.append(
                f"carrier_archive.max_disk_pct must be a number in "
                f"(0, 100]; got {self.max_disk_pct!r}")
        if not isinstance(self.calls, list):
            errors.append(
                f"carrier_archive.calls must be a list of callsigns "
                f"(e.g. [\"WW0WWV\"]; [] or [\"*\"] for all); "
                f"got {self.calls!r}")
        else:
            for c in self.calls:
                if not isinstance(c, str) or not (
                        c.strip() == "*" or _CALL_RE.match(c.strip())):
                    errors.append(
                        f"carrier_archive.calls: {c!r} is not a callsign "
                        f"(letters, digits and /) or \"*\"")
        return errors


@dataclass
class Config:
    """Complete wspr-recorder configuration.

    ``sources`` is the new multi-source list (phase 3 of the multi-RX888
    plan; see ``sigmond/tasks/plan-multi-rx888-sources.md``).  When
    empty, ``ensure_sources()`` synthesises a single SourceConfig from
    the legacy ``radiod`` section so existing single-radiod configs
    keep working without edits.  The bootstrap path in
    ``wspr_recorder.__main__`` always iterates ``sources`` — never
    ``radiod`` directly — so the rest of the code is multi-source
    aware uniformly.
    """
    recorder: RecorderConfig = field(default_factory=RecorderConfig)
    timing: TimingConfig = field(default_factory=TimingConfig)
    radiod: RadiodConfig = field(default_factory=RadiodConfig)
    processing: ProcessingConfig = field(default_factory=ProcessingConfig)
    channel_defaults: ChannelDefaults = field(default_factory=ChannelDefaults)
    frequencies: List[int] = field(default_factory=list)
    bands: List[BandConfig] = field(default_factory=list)
    sources: List[SourceConfig] = field(default_factory=list)
    carrier_archive: CarrierArchiveConfig = field(
        default_factory=CarrierArchiveConfig)

    def ensure_sources(self) -> None:
        """Backfill ``sources`` from the legacy ``radiod`` section.

        Called once after parsing.  No-op if ``sources`` is already
        populated.  The synthesised key is
        ``radiod:<status_address>`` so it matches what
        :mod:`sigmond.sources` would discover via mDNS for the same
        host — letting an operator transition from the legacy
        single-section config to the multi-source ``[[source]]`` form
        without a key-format mismatch.
        """
        if self.sources:
            return
        addr = (self.radiod.status_address or "").strip()
        if not addr:
            return
        self.sources.append(SourceConfig(
            key=f"radiod:{addr}",
            status_address=addr,
            label="",
            port=self.radiod.port,
        ))

    def validate(self) -> List[str]:
        """
        Validate configuration.
        
        Returns:
            List of validation error messages (empty if valid)
        """
        errors = []
        
        # Validate sample format
        if self.recorder.sample_format not in ("int16", "float32"):
            errors.append(f"Invalid sample_format: {self.recorder.sample_format}")
        
        # Validate frequencies
        if not self.frequencies:
            errors.append("No frequencies configured")
        
        for freq in self.frequencies:
            if freq < 100_000 or freq > 100_000_000:
                errors.append(f"Frequency out of range: {freq} Hz")
        
        # Validate port
        if not (1024 <= self.radiod.port <= 65535):
            errors.append(f"Port out of range: {self.radiod.port}")
        
        # Validate channel defaults
        if self.channel_defaults.sample_rate not in (8000, 12000, 16000, 20000, 24000, 48000):
            errors.append(f"Unusual sample rate: {self.channel_defaults.sample_rate}")
        
        if self.channel_defaults.low >= self.channel_defaults.high:
            errors.append(f"Filter low ({self.channel_defaults.low}) must be < high ({self.channel_defaults.high})")

        # Validate timing authority
        valid_authorities = ("rtp", "fusion", "auto")
        if self.timing.authority not in valid_authorities:
            errors.append(
                f"Invalid timing authority: {self.timing.authority!r}, "
                f"must be one of {valid_authorities}"
            )

        # Validate radiod lifetime frames
        rlf = self.processing.radiod_lifetime_frames
        if not isinstance(rlf, int) or rlf < 0:
            errors.append(
                f"processing.radiod_lifetime_frames must be a non-negative "
                f"int (frames; ~50 Hz at default blocktime); got {rlf!r}"
            )

        # Validate band configs
        for bc in self.bands:
            errors.extend(bc.validate())

        # Validated even when disabled: a typo shows now, not the day
        # someone flips enabled = true.
        errors.extend(self.carrier_archive.validate())
        ca_root = self.carrier_archive.root
        if isinstance(ca_root, str) and ca_root.startswith("/") and ca_root.strip("/"):
            errors.extend(CarrierArchiveConfig.validate_root(
                ca_root, (), (self.recorder.output_dir,)))

        # Validate sources.  Either ``sources`` must be populated
        # (post-ensure_sources()) or the legacy ``radiod.status_address``
        # must be non-empty — ensure_sources() will backfill at load
        # time when only the legacy field is set.  Construction via
        # ``Config()`` directly (tests, REPL) is also accepted because
        # RadiodConfig defaults status_address to a non-empty fallback.
        if not self.sources and not (self.radiod.status_address or "").strip():
            errors.append(
                "no sources configured: add at least one [[source]] entry "
                "or a [radiod] status_address"
            )
        for src in self.sources:
            if src.kind != "kiwisdr" and src.schedule_errors:
                errors.extend(f"source {src.key!r}: {e}"
                              for e in src.schedule_errors)
            if src.kind == "kiwisdr":
                errors.extend(f"source {src.key!r}: {e}"
                              for e in src.schedule_errors)
                band_freqs = {bc.frequency for bc in self.bands}
                if src.schedule is not None:
                    from . import kiwi_schedule
                    if not kiwi_schedule.SCHEDULER_READY:
                        errors.append(
                            f"source {src.key!r}: band schedules are read "
                            f"but not acted on yet in this version; remove "
                            f"[[source.schedule]]")
                    two_min = {"W2", "F2"}
                    for e in src.schedule.entries:
                        for b in e.bands:
                            eff = (b.modes if b.modes is not None else next(
                                (bc.modes for bc in self.bands
                                 if bc.frequency == b.freq_hz), ["W2"]))
                            if not two_min & set(eff):
                                errors.append(
                                    f"source {src.key!r}: schedule entry "
                                    f"{e.at!r}: {freq_to_band_name(b.freq_hz)} "
                                    f"needs W2 or F2 among its modes (the "
                                    f"upload batcher expects a scheduled "
                                    f"band every 2-minute cycle)")
                        for f in e.freqs:
                            if f not in band_freqs:
                                errors.append(
                                    f"source {src.key!r}: schedule entry "
                                    f"{e.at!r} names {freq_to_band_name(f)} "
                                    f"({f} Hz), which has no [[band]] block")
                if src.channels <= 0:
                    errors.append(
                        f"source {src.key!r}: kiwisdr source needs channels "
                        f"(a positive integer)"
                    )
                elif src.schedule is not None:
                    if src.schedule.max_bands > src.channels:
                        errors.append(
                            f"source {src.key!r}: a schedule entry names "
                            f"{src.schedule.max_bands} bands > "
                            f"{src.channels} channels")
                elif src.schedule_errors:
                    pass
                elif len(self.bands) > src.channels:
                    errors.append(
                        f"source {src.key!r}: {len(self.bands)} bands > "
                        f"{src.channels} channels"
                    )
                if not (1 <= src.http_port <= 65535):
                    errors.append(
                        f"source {src.key!r}: http_port out of range "
                        f"({src.http_port})"
                    )
                # Every mode the DecodeMode table knows is WSPR/FST4W;
                # anything else (FT4/FT8) is rejected on a Kiwi.
                for bc in self.bands:
                    for m in bc.modes:
                        if m not in VALID_MODE_STRINGS:
                            errors.append(
                                f"source {src.key!r}: kiwisdr is WSPR only; "
                                f"band {bc.frequency} has mode {m!r}"
                            )
                continue
            if not src.status_address:
                errors.append(f"source {src.key!r}: status_address is empty")
            if not (1024 <= src.port <= 65535):
                errors.append(
                    f"source {src.key!r}: port out of range ({src.port})"
                )
        # Duplicate keys are an operator typo — flag rather than
        # silently second-instance.
        seen = set()
        for src in self.sources:
            if src.key in seen:
                errors.append(f"duplicate source key: {src.key!r}")
            seen.add(src.key)

        return errors
    
    def get_band_name(self, freq_hz: int) -> str:
        """Get band name for a frequency."""
        return freq_to_band_name(freq_hz)
    
    def get_output_path(self) -> Path:
        """Get output directory as Path."""
        return Path(self.recorder.output_dir)
    
    def get_band_dir(self, freq_hz: int) -> Path:
        """Get output directory for a specific band."""
        band_name = self.get_band_name(freq_hz)
        return self.get_output_path() / band_name

    def get_band_config(self, freq_hz: int) -> BandConfig:
        """Get BandConfig for a frequency. Returns default (W2 only) if not found."""
        for bc in self.bands:
            if bc.frequency == freq_hz:
                return bc
        return BandConfig(frequency=freq_hz)


# Unconfigured-radiod sentinel.  sigmond bring-up seeds a freshly-created
# recorder config with this placeholder in place of the radiod mDNS status
# name (mirrors sigmond.harmonize._RADIOD_STATUS_PLACEHOLDER).  It can never
# resolve, so a daemon started against it would crash-loop forever — callers
# use placeholder_status_addresses() to fail fast / flag it in `validate`.
RADIOD_STATUS_PLACEHOLDER = "<configure-via-config-init>"


def placeholder_status_addresses(config: "Config") -> list:
    """Status addresses still carrying the unconfigured RADIOD_STATUS_PLACEHOLDER.

    Returns the offending address strings (empty list when configured).  Checks
    each [[source]] when present, else the legacy [radiod] status_address.
    Deliberately NOT part of Config.validate() so load_config() does not treat
    it as a hard ValueError — the daemon handles it with a fail-fast,
    non-restart exit instead.
    """
    srcs = getattr(config, "sources", None) or []
    candidates = [s.status_address for s in srcs] if srcs else [config.radiod.status_address]
    return [a for a in candidates if (a or "").strip() == RADIOD_STATUS_PLACEHOLDER]


def load_config(config_path: str) -> Config:
    """
    Load configuration from TOML file.
    
    Args:
        config_path: Path to config.toml
        
    Returns:
        Validated Config object
        
    Raises:
        FileNotFoundError: If config file doesn't exist
        ValueError: If configuration is invalid
    """
    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")
    
    with open(path, "rb") as f:
        data = tomllib.load(f)
    
    config = Config()
    
    # Parse recorder section
    if "recorder" in data:
        rec = data["recorder"]
        config.recorder = RecorderConfig(
            output_dir=rec.get("output_dir", config.recorder.output_dir),
            sample_format=rec.get("sample_format", config.recorder.sample_format),
            max_file_age_minutes=rec.get("max_file_age_minutes", config.recorder.max_file_age_minutes),
            max_files_per_band=rec.get("max_files_per_band", config.recorder.max_files_per_band),
            status_file=rec.get("status_file", config.recorder.status_file),
            ipc_socket=rec.get("ipc_socket", config.recorder.ipc_socket),
        )
    
    # Parse radiod section (legacy single-source shape).  Kept for
    # backward compat; the synthesised SourceConfig below mirrors this
    # when no [[source]] entries are present.
    if "radiod" in data:
        rad = data["radiod"]
        # RADIOD-IDENTIFICATION.md §3.1 — `status` is the only accepted
        # field name for the mDNS multicast (Phase 6 cutover removed
        # legacy `status_address` acceptance).
        status_value = rad.get("status")
        if status_value is None:
            raise ValueError(
                "[radiod] block has no `status` field.  Run "
                "`sudo smd radiod migrate --yes` if this config still "
                "uses the legacy `status_address` field."
            )
        config.radiod = RadiodConfig(
            status_address=status_value,
            port=rad.get("port", config.radiod.port),
        )

    # Parse [[source]] array-of-tables (multi-RX888 plan, phase 3a).
    # Each entry yields one SourceConfig; downstream code iterates
    # ``config.sources`` rather than ``config.radiod``.  Operators
    # transitioning from the legacy single-radiod config can leave
    # [radiod] in place and add [[source]] entries — but if any
    # [[source]] is present, the legacy [radiod] is ignored
    # (explicit beats implicit).
    if "source" in data:
        for src_entry in data["source"]:
            # RADIOD-IDENTIFICATION.md §3.1 — Phase 6 cutover: the
            # canonical field is `status`, matching the singleton
            # [radiod] block and the rest of the suite.
            if "kiwisdr" in src_entry:
                spec = str(src_entry["kiwisdr"]).strip()
                host, sep, port_s = spec.rpartition(":")
                if not sep:
                    host, port_s = spec, ""
                http_port = int(port_s) if port_s else 8073
                config.sources.append(SourceConfig(
                    key=src_entry.get("key") or f"kiwisdr:{host}:{http_port}",
                    status_address="",
                    label=src_entry.get("label", ""),
                    kind="kiwisdr",
                    host=host,
                    http_port=http_port,
                    channels=int(src_entry.get("channels", 0)),
                    password=src_entry.get("password", ""),
                    noise_offset_db=float(src_entry.get("noise_offset_db", 0.0)),
                ))
                if "schedule" in src_entry:
                    from .kiwi_schedule import parse_schedule
                    sched, errs = parse_schedule(
                        src_entry["schedule"],
                        timezone=src_entry.get("timezone", ""),
                        grid=src_entry.get("grid", ""))
                    config.sources[-1].schedule = sched
                    config.sources[-1].schedule_errors = errs
                continue
            try:
                addr = src_entry["status"]
            except KeyError:
                logger.warning(
                    "Skipping [[source]] entry without `status` field: %s",
                    src_entry,
                )
                continue
            key = src_entry.get("key") or f"radiod:{addr}"
            config.sources.append(SourceConfig(
                key=key,
                status_address=addr,
                label=src_entry.get("label", ""),
                port=src_entry.get("port", 5004),
            ))
            if "schedule" in src_entry:
                config.sources[-1].schedule_errors = [
                    "schedule is for kiwisdr sources only"]

    # Parse timing section
    if "timing" in data:
        tim = data["timing"]
        config.timing = TimingConfig(
            authority=tim.get("authority", config.timing.authority),
        )

    # Parse processing section
    if "processing" in data:
        proc = data["processing"]
        config.processing = ProcessingConfig(
            radiod_lifetime_frames=proc.get(
                "radiod_lifetime_frames",
                config.processing.radiod_lifetime_frames,
            ),
        )
    
    
    # Parse channel_defaults section
    if "channel_defaults" in data:
        ch = data["channel_defaults"]
        config.channel_defaults = ChannelDefaults(
            sample_rate=ch.get("sample_rate", config.channel_defaults.sample_rate),
            mode=ch.get("mode", config.channel_defaults.mode),
            encoding=ch.get("encoding", config.channel_defaults.encoding),
            agc=False,   # policy 2026-10-23: never per-channel AGC
            gain=0.0,    # fixed 0 dB
            low=ch.get("low", config.channel_defaults.low),
            high=ch.get("high", config.channel_defaults.high),
        )
    
    # Parse [carrier_archive] (optional; off when absent)
    if "carrier_archive" in data:
        config.carrier_archive = CarrierArchiveConfig.from_dict(
            data["carrier_archive"])

    # Parse band configurations — new [[band]] format takes precedence
    if "band" in data:
        for band_entry in data["band"]:
            try:
                freq_hz = parse_frequency(str(band_entry["frequency"]))
                modes = band_entry.get("modes", ["W2"])
                config.bands.append(BandConfig(frequency=freq_hz, modes=modes))
                config.frequencies.append(freq_hz)
            except (ValueError, KeyError) as e:
                logger.warning(f"Skipping invalid band entry: {e}")

    # Fall back to old [frequencies] format if no [[band]] sections
    if not config.bands and "frequencies" in data:
        freq_data = data["frequencies"]
        if "bands" in freq_data:
            for freq_str in freq_data["bands"]:
                try:
                    freq_hz = parse_frequency(str(freq_str))
                    config.frequencies.append(freq_hz)
                    config.bands.append(BandConfig(frequency=freq_hz))
                except ValueError as e:
                    logger.warning(f"Skipping invalid frequency: {e}")

    # Apply sigmond RADIOD_<ID>_STATUS override before validation so the
    # resolved status_address is what validate() and callers observe.
    resolve_radiod_status(config)

    # Backfill ``sources`` from the legacy ``[radiod]`` section if no
    # ``[[source]]`` entries were declared.  After this call,
    # ``config.sources`` is guaranteed non-empty for any valid config
    # (validation catches both "no radiod" and "no sources" cases).
    config.ensure_sources()

    # Validate
    errors = config.validate()
    if errors:
        raise ValueError(f"Configuration errors: {'; '.join(errors)}")

    logger.info(
        "Loaded config with %d frequencies, %d bands, %d source(s)",
        len(config.frequencies), len(config.bands), len(config.sources),
    )
    return config
