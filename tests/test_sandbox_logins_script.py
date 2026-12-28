import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).parent.parent / "scripts/sandbox-logins-env.sh"
COMMENT = (
    "**Namespace:** `pr-7`\n- Admin: `ana@example.com` / `first-word`\n- Member: `bo@example.com` / `other-word`\n"
)


def test_the_logins_go_to_a_private_file_and_only_their_names_are_printed(tmp_path: Path) -> None:
    gh = tmp_path / "gh"
    gh.write_text(f"#!/bin/sh\ncat <<'EOF'\n{COMMENT}EOF\n")
    gh.chmod(0o755)
    out = tmp_path / "logins.env"
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    done = subprocess.run([str(SCRIPT), "Org/app", "7", str(out)], capture_output=True, text=True, env=env, check=True)
    assert done.stdout.split() == ["DT_ADMIN_PASSWORD", "DT_ADMIN_USERNAME", "DT_MEMBER_PASSWORD", "DT_MEMBER_USERNAME"]
    assert "word" not in (done.stdout + done.stderr).replace("PASSWORD", "")
    assert "DT_MEMBER_PASSWORD=other-word" in out.read_text().splitlines()
    assert out.stat().st_mode & 0o777 == 0o600


def test_a_comment_without_logins_yet_fails_and_leaves_no_file(tmp_path: Path) -> None:
    gh = tmp_path / "gh"
    gh.write_text("#!/bin/sh\necho '**Namespace:** `pr-7`'\n")
    gh.chmod(0o755)
    out = tmp_path / "logins.env"
    out.write_text("DT_ADMIN_USERNAME=old@example.com\n")
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    done = subprocess.run([str(SCRIPT), "Org/app", "7", str(out)], capture_output=True, text=True, env=env, timeout=30)
    assert done.returncode == 1
    assert "no logins in the Sandbox Ready comment of Org/app#7" in done.stderr
    assert not out.exists()


def test_a_failed_read_keeps_ghs_own_error_and_writes_no_logins(tmp_path: Path) -> None:
    gh = tmp_path / "gh"
    gh.write_text(f"#!/bin/sh\ncat <<'EOF'\n{COMMENT}EOF\necho 'gh: page 2 failed' >&2\nexit 4\n")
    gh.chmod(0o755)
    out = tmp_path / "logins.env"
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    done = subprocess.run([str(SCRIPT), "Org/app", "7", str(out)], capture_output=True, text=True, env=env, timeout=30)
    assert (done.returncode, done.stderr, done.stdout) == (4, "gh: page 2 failed\n", "")
    assert not out.exists()
