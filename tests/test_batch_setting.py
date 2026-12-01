import sqlite3
from concurrent.futures import ThreadPoolExecutor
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


def test_a_linked_config_stays_a_link_and_its_target_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "kept" / "config.toml"
    target.parent.mkdir()
    target.write_text(CONFIG)
    link = tmp_path / "config.toml"
    link.symlink_to(target)
    monkeypatch.setenv("BRIDGE_CONFIG", str(link))
    run_guild_batch("off")
    assert link.is_symlink() and link.resolve() == target
    assert "batch_age_min = 0\n" in target.read_text()


def test_missing_config_file_is_created(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "new.toml"
    monkeypatch.setenv("BRIDGE_CONFIG", str(path))
    run_guild_batch("off")
    assert load_config().batch_age_min == 0


@pytest.mark.parametrize(
    "argv",
    [
        ["set"],
        ["set", "--minutes", "-1"],
        ["set", "--minutes", "inf"],
        ["set", "--minutes", "nan"],
        ["set", "--minutes", "1441"],
        ["set", "--messages", "0"],
    ],
)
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


def test_config_with_minutes_beyond_a_day_or_not_finite_is_refused(config_file: Path) -> None:
    for text in ("batch_age_min = 1441\n", "batch_age_min = inf\n", "batch_on_age_min = 1e308\n"):
        config_file.write_text(text)
        with pytest.raises(ValueError, match="at most 1440"):
            load_config()


def test_serve_keeps_its_settings_when_config_is_missing(config_file: Path) -> None:
    state = DashboardState(load_config())
    config_file.unlink()
    state._reload_batch_settings()  # pyright: ignore[reportPrivateUsage]
    assert state.config.batch_age_min == 5


def test_concurrent_edits_all_land_and_leave_a_valid_file(config_file: Path) -> None:
    def edit(n: int) -> int:
        return run_guild_batch("set", "--messages", str(n + 1))

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(edit, range(8)))
    assert 1 <= load_config().batch_count <= 8
    assert config_file.read_text().count("batch_count") == 1
    assert [p.name for p in config_file.parent.iterdir() if p.name.endswith(".tmp")] == []


def test_page_data_follows_serve_reload_of_batching(config_file: Path) -> None:
    state = DashboardState(load_config())
    assert state.guild_snapshot()["batching"] == {"on": True, "count": 10, "minutes": 5}
    run_guild_batch("off")
    state._reload_batch_settings()  # pyright: ignore[reportPrivateUsage]
    assert state.guild_snapshot()["batching"] == {"on": False, "count": 10, "minutes": 5}
