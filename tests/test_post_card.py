def test_a_long_card_field_with_no_line_break_is_nudged_never_refused() -> None:
    from bridge.cli_board import find_card_line_problem

    wall = "The export moves to a background job. It writes to a bucket. Without it the user gets a 503. " * 2
    assert find_card_line_problem(wall) == f"is one block of {len(wall.strip())} characters"
    assert find_card_line_problem("- The export moves to a job\n- It needs a bucket\n- Else a 503") is None
    assert find_card_line_problem("Short and clear.") is None
    assert find_card_line_problem(None) is None


def test_numbers_in_the_what_and_cost_lines_need_an_origin_word_near_them() -> None:
    from bridge.feed import find_card_number_lines, find_unlabeled_numbers

    lines = [
        "What: 4 tenants send text (measured), and the fix we need to build now is about 0.3 kLOC,"
        " due 2026-12-01, see Q#843 and PR #12 on v1.2.3",
        "Wait cost: 30 days of logs, a guess",
        "Delete cost: about 0.1 kLOC",
    ]
    assert find_unlabeled_numbers(lines) == ["0.3 kLOC", "0.1 kLOC"]
    assert find_card_number_lines("note 5\nWhat: 7 ids\nSkip cost: 9", "2 more", ["3 k"]) == [
        "What: 7 ids", "Skip cost: 9", "2 more", "3 k",
    ]  # fmt: skip
