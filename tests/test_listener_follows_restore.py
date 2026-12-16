"""After a radiod restart the status listener must refresh the ChannelInfo the
band now holds, not the one it held before."""
from types import SimpleNamespace
from unittest import mock

from wspr_recorder import receiver_manager as rm
from wspr_recorder.config import ChannelDefaults


def _restored_callback(listener):
    mgr = rm.ReceiverManager.__new__(rm.ReceiverManager)
    mgr.config = SimpleNamespace(channel_defaults=ChannelDefaults(),
                                 processing=SimpleNamespace(radiod_lifetime_frames=0))
    mgr._control = mock.Mock()
    mgr._control.ensure_channel.return_value = SimpleNamespace(
        ssrc=5, multicast_address="239.1.1.1", port=5004)
    mgr._input_samprate_hz = 64_800_000
    mgr.state = SimpleNamespace(channels={})
    mgr._status_listener = listener
    mgr.sink_factory = mock.Mock()
    mgr._multi_by_group, mgr._lifetime_entries = {}, []
    multi = mock.MagicMock()
    multi.prune_frequency.return_value = []
    with mock.patch.object(rm, "MultiStream", return_value=multi):
        mgr._provision(14_095_600)
    return mgr.sink_factory.return_value, multi.add_channel.call_args.kwargs["on_stream_restored"]


def test_the_listener_takes_the_restored_channel():
    listener = mock.Mock()
    sink, restored = _restored_callback(listener)
    listener.reset_mock()
    new = SimpleNamespace(ssrc=5)
    restored(new)
    listener.register_channel.assert_called_once_with(new)
    sink.on_stream_restored.assert_called_once_with(new)


def test_a_listener_fault_never_blocks_recovery():
    listener = mock.Mock()
    sink, restored = _restored_callback(listener)
    listener.register_channel.side_effect = RuntimeError("boom")
    restored(SimpleNamespace(ssrc=5))
    sink.on_stream_restored.assert_called_once()


def test_a_kiwi_restore_passes_none_and_registers_nothing():
    listener = mock.Mock()
    sink, restored = _restored_callback(listener)
    listener.reset_mock()
    restored(None)
    listener.register_channel.assert_not_called()
    sink.on_stream_restored.assert_called_once_with(None)
