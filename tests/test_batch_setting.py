import sqlite3
from pathlib import Path

import pytest

from bridge.cli_guild import cmd_batch, parse_args
from bridge.config import Config, load_config
from bridge.errors import UsageError
from bridge.serve import DashboardState

CONFIG = """# my install
owner_name = "dana"
batch_age_min = 5   # minutes

[[links]]
name = "docs"
url = "https://example.test"
"""


@pytest.fixture
def config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    monkeypatch.setenv("BRIDGE_CONFIG", str(path))
    return path


def run_guild_batch(*argv: str) -> int:
    conn = sqlite3.connect(":memory:")
    return cmd_batch(parse_args(["batch", *argv]), conn, load_config())


def test_off_then_on_brings_back_the_last_minutes(config_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run_guild_batch("set", "--minutes", "2")
    run_guild_batch("off")
    assert load_config().batch_age_min == 0
    assert load_config().batch_on_age_min == 2
    assert "batching off" in capsys.readouterr().out.splitlines()[-2]
    run_guild_batch("on")
    assert load_config().batch_age_min == 2


def test_on_without_a_last_value_uses_the_default(config_file: Path) -> None:
    config_file.write_text(CONFIG.replace("batch_age_min = 5   # minutes\n", ""))
    run_guild_batch("on")
    assert load_config().batch_age_min == Config().batch_age_min


def test_set_changes_either_or_both_and_rest_of_file_stays(config_file: Path) -> None:
    run_guild_batch("set", "--messages", "3")
    assert load_config().batch_count == 3
    assert load_config().batch_age_min == 5
    run_guild_batch("set", "--minutes", "1", "--messages", "5")
    config = load_config()
    assert (config.batch_age_min, config.batch_count) == (1, 5)
    text = config_file.read_text()
    assert text.startswith('# my install\nowner_name = "dana"\nbatch_age_min = 1.0\n')
    assert text.endswith(CONFIG[CONFIG.index("\n[[links]]") :])
    assert text.index("batch_count") < text.index("[[links]]")


def test_set_minutes_zero_is_off_and_keeps_the_last_on_value(config_file: Path) -> None:
    run_guild_batch("set", "--minutes", "0")
    config = load_config()
    assert (config.batch_age_min, config.batch_on_age_min) == (0, 5)


def test_missing_config_file_is_created(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "new.toml"
    monkeypatch.setenv("BRIDGE_CONFIG", str(path))
    run_guild_batch("off")
    assert load_config().batch_age_min == 0


@pytest.mark.parametrize("argv", [["set"], ["set", "--minutes", "-1"], ["set", "--messages", "0"]])
def test_bad_set_changes_nothing(config_file: Path, argv: list[str]) -> None:
    with pytest.raises(UsageError):
        run_guild_batch(*argv)
    assert config_file.read_text() == CONFIG


def test_show_changes_nothing(config_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run_guild_batch()
    assert capsys.readouterr().out == "batching on: 10 messages or 5 min\n"
    assert config_file.read_text() == CONFIG


def test_serve_takes_the_change_without_a_restart(config_file: Path) -> None:
    state = DashboardState(load_config())
    run_guild_batch("set", "--minutes", "1", "--messages", "4")
    state._reload_batch_settings()  # pyright: ignore[reportPrivateUsage]
    assert (state.config.batch_age_min, state.config.batch_count) == (1, 4)
    run_guild_batch("off")
    state._reload_batch_settings()  # pyright: ignore[reportPrivateUsage]
    assert state.config.batch_age_min == 0


def test_serve_keeps_its_settings_when_config_is_unreadable(config_file: Path) -> None:
    state = DashboardState(load_config())
    config_file.write_text("batch_age_min = ")
    state._reload_batch_settings()  # pyright: ignore[reportPrivateUsage]
    assert state.config.batch_age_min == 5
