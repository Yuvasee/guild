import pytest

from bridge.classifier import find_secret_kinds, scrub

COMMIT = "0123456789abcdef0123456789abcdef01234567"


@pytest.mark.parametrize(
    "path",
    [
        "services/scoring/conversations/handlers/rules/engine.py",
        "web/apps/frontend-admin/src/components/ConversationScoringPanelHeader.tsx",
        f"https://github.com/Example-Org/app/blob/{COMMIT}/services/api_core/handlers/scoring_rules.py",
        f"see /tmp/cache/{COMMIT[:9]}/nodemodules/somepackage/dist/index.min.js today",
        "docs/v2/releasenotes/2026/december/knownissues/summary.md",
        "It moved to services/scoring/conversations/handlers/rules/engine.py.",
    ],
)
def test_a_long_path_or_link_is_no_token(path: str) -> None:
    assert find_secret_kinds(path) == []
    assert scrub(path) == path


@pytest.mark.parametrize(
    "token",
    [
        "AbC9xKq3Zt7PwLm2Ns8Rv4Yh6Jd1Fg5Hk0Qe3Wr9Ty",
        "path/to/AbC9xKq3Zt7PwLm2Ns8Rv4Yh6Jd1Fg5Hk0Qe3Wr9Ty",
        "kQ3x9ZpL/Wm2Nb7Vc4Xz8Lk1Jh6Gf5Ds0Aq9Wp3Eo7Ri2Tu",
        "AbCdEfGhIjKl+MnOpQrStUvWx/YzAbCdEfGhIjKlMnOpQr==",
        "keys/" + "9f8e7d6c5b4a" * 5 + "/v1",
        "mQnpVbwFkRsYtZhL/DcSuExAaJgHiKoPeNfUvWxB",
        "mQnpVbwFkRsYtZhL/DcSuExAaJgHiKoPeNfUvWxB/QrTyUiOpAsDfGhJk",
    ],
)
def test_a_token_is_still_found_inside_a_path_or_with_slashes(token: str) -> None:
    assert find_secret_kinds(f"the value is {token} here") == [("line 1", "a long token")]


def test_the_named_token_patterns_still_find_a_token_in_a_path() -> None:
    assert find_secret_kinds("config/ghp_" + "a1B2" * 9 + "/x") == [("line 1", "an API token")]
