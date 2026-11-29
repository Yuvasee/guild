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
