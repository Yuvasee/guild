from bridge.hooks import _list_rule_lines, find_codex_stdin_refusal  # pyright: ignore[reportPrivateUsage]


def test_an_unbalanced_quote_after_a_redirection_leaves_the_codex_and_rule_checks_nothing_to_read() -> None:
    command = 'cat < notes.txt; echo "unclosed'
    assert find_codex_stdin_refusal(command) is None
    assert _list_rule_lines(command) == []
