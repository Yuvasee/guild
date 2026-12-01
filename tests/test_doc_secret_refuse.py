import argparse
import sqlite3
from pathlib import Path

import pytest
from test_doc_screen import CONFIG

from bridge.cli_guild import UsageError, cmd_review_doc
from bridge.review_doc_check import (
    SECRET_SCAN_LIMIT,
    SecretScanError,
    find_secret_files,
    main,
    map_folder_to_secret_refusal,
)


@pytest.mark.parametrize(
    "name",
    [
        "secret/a.json",
        "Secrets/a.txt",
        "credentials-old/a.txt",
        ".secret/a.txt",
        "x/.Secrets/a.txt",
        ".env.local",
        "x/.env.production",
        "deep/Secret/x/y.txt",
        "prod.env",
        ".env",
        "sub/.ENV",
        "Admin-Login.json",
        "x/my_login_v2.json",
        "credentials.txt",
        "Credentials-old",
    ],
)
def test_each_secret_pattern_is_found_nested_or_not(tmp_path: Path, name: str) -> None:
    target = tmp_path / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x")
    found = find_secret_files(str(tmp_path))
    assert found
    assert all(item.startswith(name.split("/")[0]) for item in found)


def test_a_clean_folder_with_images_passes(tmp_path: Path) -> None:
    (tmp_path / "shots").mkdir()
    (tmp_path / "shots" / "page.png").write_bytes(b"png")
    (tmp_path / "doc.html").write_text("<p>x</p>")
    assert find_secret_files(str(tmp_path)) == []


def test_screenshots_named_like_secrets_pass(tmp_path: Path) -> None:
    for name in ("credentials-form.png", "Credentials.JPG", "login-page.png"):
        (tmp_path / name).write_bytes(b"png")
    assert find_secret_files(str(tmp_path)) == []


def test_git_node_modules_and_venv_are_not_walked(tmp_path: Path) -> None:
    for skipped in (".git", "node_modules", ".venv"):
        (tmp_path / skipped / "secret").mkdir(parents=True)
        (tmp_path / skipped / ".env").write_text("x")
    assert find_secret_files(str(tmp_path)) == []


def test_a_folder_over_the_cap_is_refused_as_too_big(tmp_path: Path) -> None:
    for i in range(SECRET_SCAN_LIMIT + 1):
        (tmp_path / f"f{i}.png").write_bytes(b"")
    with pytest.raises(SecretScanError, match="too big to check for secrets"):
        find_secret_files(str(tmp_path))


def test_an_unreadable_folder_is_refused_not_passed(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        assert f"cannot check {locked} for secrets" in map_folder_to_secret_refusal(str(tmp_path))
    finally:
        locked.chmod(0o700)


def test_a_svg_screenshot_named_like_a_secret_passes(tmp_path: Path) -> None:
    (tmp_path / "credentials-form.svg").write_text("<svg/>")
    assert find_secret_files(str(tmp_path)) == []


def test_a_doc_kept_inside_a_secret_folder_is_refused(tmp_path: Path) -> None:
    folder = tmp_path / "Secret"
    folder.mkdir()
    (folder / "doc.html").write_text("<p>x</p>")
    assert "doc.html" in map_folder_to_secret_refusal(str(folder))


def test_the_check_script_names_the_file_and_exits_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "shots" / "secret").mkdir(parents=True)
    (tmp_path / "shots" / "secret" / "pw.json").write_text("{}")
    (tmp_path / "doc.html").write_text("<p>x</p>")
    assert main([str(tmp_path / "doc.html")]) == 1
    assert "shots/secret/pw.json" in capsys.readouterr().err


def test_guild_review_doc_refuses_and_names_the_file(tmp_path: Path) -> None:
    (tmp_path / "staging-login.json").write_text("{}")
    (tmp_path / "doc.html").write_text("<p>x</p>")
    conn = sqlite3.connect(":memory:")
    with pytest.raises(UsageError, match=r"staging-login\.json"):
        cmd_review_doc(argparse.Namespace(pr="Org/app#7", file=str(tmp_path / "doc.html")), conn, CONFIG)
