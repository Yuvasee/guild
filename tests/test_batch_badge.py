import json
import re
import shutil
import subprocess
from pathlib import Path

from conftest import http_request
from test_status_watchers import PAGE, STUBS

from bridge.batch_setting import map_config_to_batching
from bridge.config import Config


def test_page_data_says_whether_batching_is_on() -> None:
    assert map_config_to_batching(Config(batch_count=10, batch_age_min=1.0)) == {
        "on": True,
        "count": 10,
        "minutes": 1.0,
    }
    off = map_config_to_batching(Config(batch_count=4, batch_age_min=0, batch_on_age_min=2.5))
    assert off == {"on": False, "count": 4, "minutes": 2.5}


def test_the_guild_page_carries_the_live_batch_state(dashboard: str) -> None:
    shown = json.loads(http_request(dashboard + "/api/guild"))["batching"]
    assert shown == {"on": False, "count": Config().batch_count, "minutes": Config().batch_age_min}, (
        "the test config turns it off"
    )


def test_page_badge_words_for_on_and_off(tmp_path: Path) -> None:
    node = shutil.which("node")
    assert node, "node is required to check the page script"
    script = re.search(r"<script>(.*)</script>", PAGE.read_text(), re.S)
    assert script is not None
    checks = """
    const eq = (a, b) => { if (a !== b) throw new Error(JSON.stringify(a) + " !== " + JSON.stringify(b)); };
    eq(mapBatchingToText({ on: true, count: 10, minutes: 1 }), "Batching: on · 10 msgs / 1 min");
    eq(mapBatchingToText({ on: true, count: 3, minutes: 2.5 }), "Batching: on · 3 msgs / 2.5 min");
    eq(mapBatchingToText({ on: false, count: 10, minutes: 5 }), "Batching: off");
    eq(mapBatchingToText(undefined), "");
    const badge = { textContent: "", className: "", title: "" };
    globalThis.document = { getElementById: () => badge };
    state.batching = { on: false, count: 10, minutes: 5 };
    renderBatching();
    eq(badge.className, "batching off");
    state.batching = { on: true, count: 10, minutes: 1 };
    renderBatching();
    eq(badge.className, "batching");
    eq(badge.textContent, "Batching: on · 10 msgs / 1 min");
    """
    path = tmp_path / "guild.js"
    path.write_text(STUBS + script.group(1) + checks)
    done = subprocess.run([node, str(path)], capture_output=True, text=True, timeout=20, check=False)
    assert done.returncode == 0, done.stderr
