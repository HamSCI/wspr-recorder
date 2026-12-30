"""An instance without a config of its own, beside instances that have theirs.

SIGMA, 2026-12-29: wspr-recorder@AC0G-B1B had no config, fell back to the shared
one, recorded SIGMA's own radio a second time and uploaded it as AC0G/B1B.
"""
import warnings
from pathlib import Path

import pytest

from wspr_recorder import config


@pytest.fixture
def etc(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PER_INSTANCE_CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "DEFAULT_CONFIG_PATH", tmp_path / config.DEFAULT_CONFIG_PATH.name)
    monkeypatch.delenv("WSPR_RECORDER_CONFIG", raising=False)
    config.DEFAULT_CONFIG_PATH.write_text("[station]\n")
    return tmp_path


def own(etc, name):
    (etc / f"{name}.toml").write_text(f'[instance]\nreporter_id = "{name}"\n')


def resolve(name):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        return config.resolve_config_path(instance=name)


def test_refuses_when_another_instance_has_its_own(etc):
    own(etc, "AC0G-S")
    with pytest.raises(config.NoOwnConfig) as e:
        resolve("AC0G-B1B")
    assert "AC0G-B1B.toml" in str(e.value) and "AC0G-S" in str(e.value)


def test_the_instance_with_its_own_still_starts(etc):
    own(etc, "AC0G-S")
    assert resolve("AC0G-S") == etc / "AC0G-S.toml"


def test_an_old_spelling_of_the_name_finds_its_own_config(etc):
    # A unit named AC0G=B4 before the file was AC0G-B4.toml: the same receiver.
    own(etc, "AC0G-B4")
    assert resolve("AC0G=B4") == etc / "AC0G-B4.toml"


def test_a_station_with_only_the_shared_file_still_uses_it(etc):
    assert resolve("my-rx888") == config.DEFAULT_CONFIG_PATH


def test_a_stray_toml_that_is_no_instance_does_not_count(etc):
    (etc / "notes.toml").write_text("[other]\n")
    assert resolve("my-rx888") == config.DEFAULT_CONFIG_PATH


def test_a_named_config_wins_as_before(etc):
    own(etc, "AC0G-S")
    assert config.resolve_config_path(instance="AC0G-B1B", explicit_path=Path("/x.toml")) == Path("/x.toml")


def test_the_daemon_exits_78_and_systemd_leaves_it_stopped(etc, monkeypatch):
    from wspr_recorder import __main__ as daemon
    own(etc, "AC0G-S")
    monkeypatch.setattr("sys.argv", ["wspr-recorder", "--instance", "AC0G-B1B"])
    assert daemon.main() == 78
    unit = Path(__file__).parents[1] / "systemd" / "wspr-recorder@.service"
    assert "RestartPreventExitStatus=78" in unit.read_text()
