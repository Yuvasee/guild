import fcntl
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import conftest
import pytest


def test_auto_workers_take_half_the_cores_and_never_more_than_four(monkeypatch: pytest.MonkeyPatch) -> None:
    counts = {}
    for cores in (1, 2, 8, 16, 64):
        monkeypatch.setattr(conftest.os, "cpu_count", lambda c=cores: c)
        counts[cores] = conftest.pytest_xdist_auto_num_workers(cast(pytest.Config, None))
    assert counts == {1: 1, 2: 1, 8: 4, 16: 4, 64: 4}


def test_a_second_parallel_run_waits_for_the_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock = tmp_path / "suite.lock"
    monkeypatch.setattr(conftest, "SUITE_LOCK", lock)
    held = lock.open("a")
    fcntl.flock(held, fcntl.LOCK_EX)
    config: Any = SimpleNamespace(option=SimpleNamespace(numprocesses=4), stash={})
    second = threading.Thread(target=conftest.take_suite_lock, args=(config,), daemon=True)

    second.start()
    second.join(0.5)
    waited = second.is_alive()
    fcntl.flock(held, fcntl.LOCK_UN)
    second.join(5)

    assert waited, "the second run went ahead while the first held the lock"
    assert not second.is_alive()
    serial: Any = SimpleNamespace(option=SimpleNamespace(numprocesses=None), stash={})
    conftest.take_suite_lock(serial)
    assert serial.stash == {}, "a serial run takes no lock"


def test_on_a_mac_a_parallel_or_whole_suite_run_refuses_and_a_named_file_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(conftest.SUITE_ON_MAC_ENV, raising=False)
    monkeypatch.setattr(conftest, "ON_MAC", True)
    named, rootdir = pytest.Config.ArgsSource.ARGS, pytest.Config.ArgsSource.INVOCATION_DIR
    test_file = tmp_path / "test_x.py"
    test_file.touch()

    def run(numprocesses: int | None, source: pytest.Config.ArgsSource, *args: str) -> str:
        config: Any = SimpleNamespace(option=SimpleNamespace(numprocesses=numprocesses), args_source=source, args=args)
        try:
            conftest.refuse_suite_on_mac(config)
        except pytest.UsageError as exc:
            assert "scripts/host-suite.sh" in str(exc)
            return "refused"
        return "runs"

    assert run(None, named, str(test_file)) == "runs"
    assert run(None, named, f"{test_file}::test_y") == "runs"
    assert run(4, named, str(test_file)) == "refused"
    assert run(None, rootdir) == "refused"
    assert run(None, named, str(tmp_path)) == "refused"
    monkeypatch.setenv(conftest.SUITE_ON_MAC_ENV, "1")
    assert run(4, rootdir) == "runs"
    monkeypatch.delenv(conftest.SUITE_ON_MAC_ENV)
    monkeypatch.setattr(conftest, "ON_MAC", False)
    assert run(4, rootdir) == "runs"
