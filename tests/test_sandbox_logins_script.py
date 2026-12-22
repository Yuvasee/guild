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
