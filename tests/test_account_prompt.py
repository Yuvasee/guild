import pytest

from bridge import watcher
from bridge.compaction import map_screen_to_account_prompt
from bridge.config import Config
from bridge.watcher import answer_account_prompt

ACCOUNT_PROMPT = (
    "\n  Continue this session as b@example.com?\n\n"
    "  Continuing this conversation in a new account shares its history, including the files that Claude read, "
    "with that account. You won't be\n"
    "  asked again about sessions started as a@example.com while you're logged in as b@example.com.\n\n"
    "    Continue\n"
    "  \u276f Go Back\n"
)

SAFEGUARD_PROMPT = (
    "\n  Switch to Opus 4.8?\n\n  This request may need a different model.\n\n"
    "  \u276f 1. Switch to Opus 4.8\n    2. Keep current model\n"
)


def test_matches_the_captured_account_prompt() -> None:
    assert map_screen_to_account_prompt(ACCOUNT_PROMPT)
    assert map_screen_to_account_prompt("older output\n" * 30 + ACCOUNT_PROMPT)


@pytest.mark.parametrize(
    "screen",
    [
        SAFEGUARD_PROMPT,
        "",
        "  Continue this session as b@example.com?\n\n    Continue\n    Go Back\n",
        "  Continue this session as b@example.com?\n\n  \u276f Continue\n    Go Back\n",
        ACCOUNT_PROMPT + "\n" + "later output\n" * 20,
        ACCOUNT_PROMPT + SAFEGUARD_PROMPT,
        "    Continue\n  \u276f Go Back\n",
        "  \u276f Go Back\n    Continue\n  Continue this session as b@example.com?\n",
    ],
)
def test_ignores_everything_but_the_account_prompt(screen: str) -> None:
    assert not map_screen_to_account_prompt(screen)


def test_ignores_a_quote_of_the_prompt_in_scrollback() -> None:
    assert not map_screen_to_account_prompt(ACCOUNT_PROMPT + "\n\u23fa Done.\n" * 8 + "\u276f \n")


class Typed:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[list[str]] = []
        self.fail = fail

    def __call__(self, config: object, args: list[str]) -> str | None:
        self.calls.append(args)
        return None if self.fail else ""


def test_answers_with_up_then_enter_once_per_appearance(monkeypatch: pytest.MonkeyPatch) -> None:
    typed = Typed()
    monkeypatch.setattr(watcher, "run_agterm", typed)
    answered: dict[str, int] = {}
    config = Config()
    assert answer_account_prompt(config, "s1", "tab", ACCOUNT_PROMPT, answered, 0)
    assert [call[-1] for call in typed.calls] == ["\x1b[A", "\r"]
    assert not answer_account_prompt(config, "s1", "tab", ACCOUNT_PROMPT, answered, 10_000)
    assert len(typed.calls) == 2
    assert answer_account_prompt(config, "s1", "tab", ACCOUNT_PROMPT, answered, 61_000)
    assert len(typed.calls) == 4


def test_a_gone_prompt_lets_the_next_one_be_answered_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    typed = Typed()
    monkeypatch.setattr(watcher, "run_agterm", typed)
    answered: dict[str, int] = {}
    config = Config()
    answer_account_prompt(config, "s1", "tab", ACCOUNT_PROMPT, answered, 0)
    answer_account_prompt(config, "s1", "tab", "\u23fa Done.\n", answered, 5_000)
    assert answer_account_prompt(config, "s1", "tab", ACCOUNT_PROMPT, answered, 10_000)


def test_sends_nothing_for_other_dialogs(monkeypatch: pytest.MonkeyPatch) -> None:
    typed = Typed()
    monkeypatch.setattr(watcher, "run_agterm", typed)
    assert not answer_account_prompt(Config(), "s1", "tab", SAFEGUARD_PROMPT, {}, 0)
    assert typed.calls == []


def test_logs_each_answer(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(watcher, "run_agterm", Typed())
    answer_account_prompt(Config(), "s1", "my tab", ACCOUNT_PROMPT, {}, 0)
    assert "account prompt answered Continue in s1 (my tab)" in capsys.readouterr().out
