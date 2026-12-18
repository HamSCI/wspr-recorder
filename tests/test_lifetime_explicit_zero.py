"""A configured radiod_lifetime_frames of 0 sends an explicit LIFETIME 0.

ka9q-radio PR #316 gives a dynamic channel created without a LIFETIME
tag a 20 s default.  wspr-recorder's default (0) used to map to
``lifetime=None``, so ka9q-python sent no tag and every channel would
have died 20 s after creation.  0 must reach ka9q-python as the integer
0 (radiod's "never expires"), and it must not register a keep-alive.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from wspr_recorder.config import Config, ProcessingConfig
from wspr_recorder.receiver_manager import ReceiverManager

_F_40M = 7_038_600


def _manager(lifetime_frames: int):
    cfg = Config()
    cfg.processing = ProcessingConfig(radiod_lifetime_frames=lifetime_frames)
    rm = ReceiverManager(cfg, lambda *a: MagicMock(),
                         status_address="x.local", port=5006,
                         source_key="radiod:x")
    rm._control = MagicMock()
    rm._input_samprate_hz = 129_600_000
    info = MagicMock(ssrc=7038, multicast_address="239.1.2.3", port=5004)
    rm._control.ensure_channel.return_value = info
    return rm


def _provision(rm):
    with patch("wspr_recorder.receiver_manager.MultiStream") as ms_cls:
        multi = MagicMock()
        multi.prune_frequency.return_value = []
        ms_cls.return_value = multi
        assert rm._provision(_F_40M) is True
    return multi


def test_zero_sends_explicit_lifetime_zero():
    rm = _manager(0)
    multi = _provision(rm)
    assert rm._control.ensure_channel.call_args.kwargs["lifetime"] == 0
    assert multi.add_channel.call_args.kwargs["lifetime"] == 0


def test_zero_registers_no_keepalive():
    rm = _manager(0)
    _provision(rm)
    assert rm._lifetime_entries == []


def test_finite_lifetime_still_registers_keepalive():
    rm = _manager(6000)
    multi = _provision(rm)
    assert rm._control.ensure_channel.call_args.kwargs["lifetime"] == 6000
    assert multi.add_channel.call_args.kwargs["lifetime"] == 6000
    assert rm._lifetime_entries == [(multi, 7038)]


def test_verify_and_retry_reissues_with_lifetime_zero():
    rm = _manager(0)
    state = MagicMock(ssrc=7038, frequency_hz=_F_40M, band_name="40")
    rm.state.channels = {7038: state}
    with patch("wspr_recorder.receiver_manager.time.sleep"), \
         patch("ka9q.discovery.discover_channels", return_value={}):
        rm._verify_and_retry_provisioned(max_passes=1)
    assert rm._control.ensure_channel.call_args.kwargs["lifetime"] == 0
