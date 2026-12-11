import time
from collections.abc import Generator

import pytest

from bridge.db import map_ms_to_local_time

NOON_UTC_MS = 1_768_478_400_000  # 2026-01-15 12:00 UTC


@pytest.fixture
def india_zone(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    monkeypatch.setenv("TZ", "Asia/Kolkata")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.mark.usefixtures("india_zone")
def test_local_time_carries_its_zone() -> None:
    assert map_ms_to_local_time(NOON_UTC_MS) == "01-15 17:30 IST"
    assert map_ms_to_local_time(NOON_UTC_MS, "%Y-%m-%d %H:%M") == "2026-01-15 17:30 IST"
