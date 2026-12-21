import json
import re

import pytest
from test_page_check import browser  # pyright: ignore[reportUnusedImport]  # noqa: F401
from test_page_input_errors import PAGE

from bridge.page_check import render_dom

# In place of the page's script: shows the named sections and writes where each landed.
PLACES = """<script>
const shown = %s;
for (const id of ["needs", "answers"]) {
  const section = document.getElementById(id);
  section.hidden = !shown.includes(id);
  section.querySelector(".body").textContent = "An invented card";
}
const pair = document.getElementById("top-pair").getBoundingClientRect();
const places = {};
for (const id of shown) {
  const box = document.getElementById(id).getBoundingClientRect();
  places[id] = [(box.left - pair.left) / pair.width, box.width / pair.width, box.top - pair.top];
}
document.body.setAttribute("data-places", JSON.stringify(places));
</script>"""


def find_places(chrome: str, shown: list[str], width: int) -> dict[str, list[float]]:
    html = re.sub(r"<script>.*</script>", lambda _: PLACES % json.dumps(shown), PAGE.read_text(), flags=re.S)
    dom, why = render_dom(html.encode(), None, chrome, (width, 900))
    found = re.search(r'data-places="([^"]*)"', dom)
    assert found, why
    return json.loads(found.group(1).replace("&quot;", '"'))


def test_questions_stay_left_and_answers_right_on_a_wide_screen(browser: str) -> None:  # noqa: F811
    places = find_places(browser, ["needs", "answers"], 1440)

    for name, (left, width, top) in places.items():
        assert 0.45 < width < 0.5, name
        assert left == (0 if name == "needs" else pytest.approx(1 - width, abs=0.01)), name
        assert top == 0, name


@pytest.mark.parametrize("shown", [["needs"], ["answers"]])
def test_a_side_alone_takes_the_full_width(browser: str, shown: list[str]) -> None:  # noqa: F811
    places = find_places(browser, shown, 1440)

    assert places[shown[0]] == [0, 1, 0]


@pytest.mark.parametrize("shown", [["needs", "answers"], ["answers"]])
def test_a_narrow_screen_stacks_them_questions_first(browser: str, shown: list[str]) -> None:  # noqa: F811
    places = find_places(browser, shown, 600)

    assert all((left, width) == (0, 1) for left, width, _ in places.values())
    assert places[shown[0]][2] == 0
    assert len(shown) == 1 or places["answers"][2] > places["needs"][2]
