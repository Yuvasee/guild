import io

import pytest

from bridge.cli_board import read_dash_text
from bridge.errors import UsageError


class _Stdin(io.StringIO):
    def __init__(self, text: str, tty: bool = False) -> None:
        super().__init__(text)
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


def test_a_dash_reads_the_message_from_stdin_and_refuses_an_empty_or_terminal_stdin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert read_dash_text("plain words") == "plain words"
    monkeypatch.setattr("sys.stdin", _Stdin("line one\nline two\n"))
    assert read_dash_text("-") == "line one\nline two"
    monkeypatch.setattr("sys.stdin", _Stdin("  \n"))
    with pytest.raises(UsageError, match="empty"):
        read_dash_text("-")
    monkeypatch.setattr("sys.stdin", _Stdin("", tty=True))
    with pytest.raises(UsageError, match="terminal"):
        read_dash_text("-")
