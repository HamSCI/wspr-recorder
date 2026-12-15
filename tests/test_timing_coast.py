"""An A0 coast in the WAV sidecar (hamsci-dsp 0.19.0).

A station without a GPSDO that loses its last time source keeps the offset
hf-timestd last held: no tier, clock_state "holdover", the coast's
time_method, a growing U (time_uncertainty_ns, k = 2) and a coast block.
The sidecar names the coast as a coast, never a tier, and carries its U."""
from datetime import datetime, timezone

import pytest

from wspr_recorder.timing_service import TimingQuality, TimingService

COAST_METHOD = "hamsci:internal-oscillator-coast"


def _snap(*, tier=None, u_ns=14_400_000, sigma_ns=None, coast=True):
    from hamsci_dsp.timing import AuthoritySnapshot, STANDARD_TIMING_KEYS
    std = dict.fromkeys(STANDARD_TIMING_KEYS)
    std.update(time_uncertainty_ns=u_ns, time_coverage_factor=2)
    if coast:
        std.update(time_source="INTERNAL_OSCILLATOR", clock_state="holdover",
                   time_method=COAST_METHOD)
    return AuthoritySnapshot(
        utc_published=datetime.now(timezone.utc), a_level="A0",
        t_level_active=tier, t_level_available=[tier] if tier else [],
        t_level_witnesses=[], rtp_to_utc_offset_ns=2_000_000, sigma_ns=sigma_ns,
        stations_contributing=[], last_transition_utc=None, disagreement_flags=[],
        governor_radiod="rx-status.local", standard=std,
        coast=({"from_tier": "T3", "since_utc": "2026-12-15T00:00:00Z",
                "elapsed_s": 3600.0, "rate_ppm": 2.0, "rate_source": "unmeasured"}
               if coast else None))


def _metadata(monkeypatch, snap):
    import hamsci_dsp.timing as hdt

    class FakeReader:
        def read(self):
            return snap

    monkeypatch.setattr(hdt, "AuthorityReader", FakeReader)
    ts = TimingService(client_radiod="rx-status.local")
    monkeypatch.setattr(ts, "get_chrony_status", lambda: None)
    monkeypatch.setattr(ts, "get_hf_status", lambda: None)
    t0 = datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc)
    return ts.get_timing_metadata(wallclock_start=t0, wallclock_end=t0)


def test_a_coast_is_named_as_a_coast_never_a_tier(monkeypatch):
    m = _metadata(monkeypatch, _snap())
    assert m.timing_source == "HF_TIMESTD_COAST"
    assert m.system_clock_source == "hf-timestd_authority_coast"
    assert m.quality_tier == TimingQuality.D
    assert m.system_clock_offset_ms == pytest.approx(2.0)


def test_a_coast_carries_its_expanded_u_as_uncertainty_ms(monkeypatch):
    """U (k = 2) in ms, not U / 2: the field holds bound-like values."""
    m = _metadata(monkeypatch, _snap(u_ns=14_400_000))
    assert m.uncertainty_ms == pytest.approx(14.4)


def test_a_coast_without_a_u_keeps_the_default(monkeypatch):
    m = _metadata(monkeypatch, _snap(u_ns=None))
    assert m.timing_source == "HF_TIMESTD_COAST"
    assert m.uncertainty_ms == 1000.0


def test_the_sidecar_authority_block_carries_the_coast_and_its_u(monkeypatch):
    d = _metadata(monkeypatch, _snap()).to_dict()
    ta = d["timing_authority"]
    assert ta["t_level_active"] is None
    assert ta["time_uncertainty_ns"] == 14_400_000
    assert ta["time_coverage_factor"] == 2
    assert ta["clock_state"] == "holdover"
    assert ta["time_method"] == COAST_METHOD
    assert ta["coast"]["from_tier"] == "T3"
    assert d["timing_source"] == "HF_TIMESTD_COAST"


def test_a_tier_keeps_its_label_and_sigma(monkeypatch):
    m = _metadata(monkeypatch, _snap(tier="T4", sigma_ns=3_000_000, coast=False))
    assert m.timing_source == "HF_TIMESTD_T4"
    assert m.system_clock_source == "hf-timestd_authority_T4"
    assert m.uncertainty_ms == pytest.approx(3.0)
