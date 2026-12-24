import json
import os
import shutil
import subprocess
import threading
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from conftest import ON_MAC, VENV_BIN, BridgeEnv, wait_for

REPO = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(
    not ON_MAC, reason="deploy.sh deploys this Mac's install: macOS lockf, BSD mv -h, launchctl"
)

GIT_ID = ["-c", "user.name=t", "-c", "user.email=t@example.com"]


@dataclass
class Deploy:
    home: Path
    checkout: Path
    env: dict[str, str]
    launchctl_log: Path

    @property
    def root(self) -> Path:
        return self.home / ".local/share/bridge"

    def run(
        self, *args: str, check: str = "--help", typecheck: str = "true", tests: str = "true"
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(self.checkout / "scripts/deploy.sh"), *args],
            # A deploy that runs this suite marks itself as holding the lock; the deploy under test must not inherit it.
            env={
                **{k: v for k, v in self.env.items() if k != "BRIDGE_DEPLOY_LOCKED"},
                "BRIDGE_DEPLOY_CHECK": check,
                "BRIDGE_DEPLOY_TYPECHECK": typecheck,
                "BRIDGE_DEPLOY_TESTS": tests,
            },
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )

    def commit(self, message: str) -> None:
        subprocess.run(["git", *GIT_ID, "commit", "-q", "--allow-empty", "-m", message], cwd=self.checkout, check=True)

    def link(self, name: str) -> Path:
        return Path(os.readlink(self.root / name))


@pytest.fixture
def deploy(bridge_env: BridgeEnv, tmp_path: Path) -> Deploy:
    """This repo's HEAD plus the working copy of deploy.sh, over an install laid out as `uv tool install` leaves it,
    with launchctl stubbed: nothing reaches the live install, service or settings."""
    uv = shutil.which("uv")
    assert uv is not None
    # uv under the temp HOME still builds offline from the real cache, with the real managed Pythons.
    uv_dirs = {
        "UV_CACHE_DIR": subprocess.run([uv, "cache", "dir"], capture_output=True, text=True, check=True).stdout.strip(),
        "UV_PYTHON_INSTALL_DIR": subprocess.run(
            [uv, "python", "dir"], capture_output=True, text=True, check=True
        ).stdout.strip(),
    }
    # The space proves every path deploy.sh builds from the checkout is quoted.
    checkout = tmp_path / "check out"
    subprocess.run(["git", "clone", "-q", str(REPO), str(checkout)], check=True)
    (checkout / "scripts").mkdir(exist_ok=True)
    for script in ("deploy.sh", "host-suite.sh", "prune-old-files.sh"):
        shutil.copy2(REPO / "scripts" / script, checkout / "scripts" / script)
    subprocess.run(["git", "add", "-A"], cwd=checkout, check=True)
    subprocess.run(["git", *GIT_ID, "commit", "-q", "--allow-empty", "-m", "deploy.sh"], cwd=checkout, check=True)

    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    stub_bin = Path(bridge_env.env["PATH"].split(os.pathsep)[0])
    log = tmp_path / "launchctl.log"
    (stub_bin / "launchctl").write_text(f'#!/bin/sh\necho "$@" >> "{log}"\n')
    (stub_bin / "launchctl").chmod(0o755)
    # Homebrew's GNU mv sits before /bin on the owner's PATH and has no -h.
    gnu_mv = 'case "$1" in -*h*) echo "mv: invalid option -- h" >&2; exit 1;; esac\nexec /bin/mv "$@"'
    (stub_bin / "mv").write_text(f"#!/bin/sh\n{gnu_mv}\n")
    (stub_bin / "mv").chmod(0o755)
    # uv's own folder may hold the real npm: no deploy under test fetches the pinpoint build from the network.
    (stub_bin / "npm").write_text("#!/bin/sh\necho 'npm error code ENOTFOUND' >&2\nexit 1\n")
    (stub_bin / "npm").chmod(0o755)
    env = {**bridge_env.env, **uv_dirs, "HOME": str(home), "CLAUDE_PID": str(os.getpid())}
    env["PATH"] = f"{stub_bin}{os.pathsep}{os.path.dirname(uv)}{os.pathsep}/usr/bin:/bin"
    subprocess.run(
        [uv, "tool", "install", "--compile-bytecode", str(checkout)],
        env={**env, "UV_TOOL_DIR": str(home / ".local/share/uv/tools"), "UV_TOOL_BIN_DIR": str(home / ".local/bin")},
        capture_output=True,
        check=True,
    )
    bridge_env.write_session_file(os.getpid(), "deploy-session")
    return Deploy(home=home, checkout=checkout, env=env, launchctl_log=log)


def test_a_first_deploy_moves_the_entry_points_onto_a_release_and_keeps_uvs_venv_to_roll_back_to(
    deploy: Deploy, bridge_env: BridgeEnv
) -> None:
    result = deploy.run()

    assert result.returncode == 0, result.stderr
    assert "stopped at" not in result.stderr
    release = deploy.link("current")
    assert release.parent.parent == deploy.root / "releases"
    assert deploy.link("previous") == deploy.home / ".local/share/uv/tools/bridge"
    for name in ("bridge", "bridge-hook", "guild"):
        assert os.readlink(deploy.home / ".local/bin" / name) == str(deploy.root / "current/bin" / name)
    # A process started through `current` names its release's own interpreter, so a later swap cannot reach it.
    hook_script = (release / "bin/bridge-hook").read_text()
    assert str(release / "bin/python") in hook_script and "/current/" not in hook_script
    settings = json.loads(Path(deploy.env["CLAUDE_CONFIG_DIR"], "settings.json").read_text())
    assert str(deploy.home / ".local/bin/bridge-hook") in json.dumps(settings["hooks"])
    assert "kickstart -k" in deploy.launchctl_log.read_text()
    sha = subprocess.run(
        ["git", "rev-parse", "--short=12", "HEAD"], cwd=deploy.checkout, capture_output=True, text=True, check=True
    ).stdout.strip()
    assert (bridge_env.state_dir / f"backups/bridge-pre-{sha}.db").exists()
    assert (bridge_env.state_dir / f"deploys/{sha}-check-before.txt").exists()
    assert (bridge_env.state_dir / f"deploys/{sha}-check-after.txt").exists()
    assert (bridge_env.state_dir / f"deploys/{sha}-sync-rules.txt").read_text() == "no remotes configured\n"
    with bridge_env.connect() as conn:
        # Each board post wakes every lead; a deploy is no news they act on.
        assert conn.execute("SELECT count(*) FROM messages WHERE board = 1").fetchone()[0] == 0


def test_a_remote_the_rule_sync_cannot_reach_is_a_warning_not_a_failed_deploy(
    deploy: Deploy, bridge_env: BridgeEnv
) -> None:
    config = Path(deploy.env["BRIDGE_CONFIG"])
    config.write_text(
        f'{config.read_text() if config.exists() else ""}\n[[remotes]]\nname = "devbox"\nssh = "devbox"\n'
    )
    stub_bin = Path(deploy.env["PATH"].split(os.pathsep)[0])
    (stub_bin / "ssh").write_text(
        "#!/bin/sh\necho 'ssh: connect to host devbox port 22: Connection refused' >&2\nexit 255\n"
    )
    (stub_bin / "ssh").chmod(0o755)

    result = deploy.run()

    assert result.returncode == 0, result.stderr
    assert "deploy: warning: a remote's skill or overlay is not in step with this Mac" in result.stderr
    [log] = (bridge_env.state_dir / "deploys").glob("*-sync-rules.txt")
    assert (
        "devbox: not synced: ssh to devbox: ssh: connect to host devbox port 22: Connection refused" in log.read_text()
    )


def test_the_pinned_pinpoint_build_goes_into_the_release_once_fetched_and_its_absence_only_warns(
    deploy: Deploy, bridge_env: BridgeEnv
) -> None:
    result = deploy.run()
    assert result.returncode == 0, result.stderr
    assert "deploy: warning: no pinpoint on the pages, its bundle could not be fetched" in result.stderr
    assert not list(deploy.link("current").glob("lib/python*/site-packages/bridge/web/pinpoint.iife.js"))

    stub_bin = Path(deploy.env["PATH"].split(os.pathsep)[0])
    calls = stub_bin.parent / "npm.log"
    (stub_bin / "npm").write_text(
        f'#!/bin/sh\necho "$@" >> "{calls}"\nmkdir -p package/dist\n'
        "echo 'var Pinpoint = {};' > package/dist/pinpoint.iife.js\ntar czf pinpoint-0.1.0.tgz package\n"
    )
    (stub_bin / "npm").chmod(0o755)
    for _ in range(2):
        deploy.commit("again")
        result = deploy.run()
        assert result.returncode == 0, result.stderr
        assert "pinpoint" not in result.stderr
        [bundle] = deploy.link("current").glob("lib/python*/site-packages/bridge/web/pinpoint.iife.js")
        assert bundle.read_text() == "var Pinpoint = {};\n"
    [call] = calls.read_text().splitlines()
    assert call.startswith("pack --silent github:Yuvasee/pinpoint#")


def test_a_second_deploy_installs_the_changed_code_not_uvs_cached_build(deploy: Deploy) -> None:
    assert deploy.run().returncode == 0
    marker = "# changed after the first deploy\n"
    with (deploy.checkout / "src/bridge/db.py").open("a") as source:
        source.write(marker)
    subprocess.run(["git", "add", "-A"], cwd=deploy.checkout, check=True)
    deploy.commit("change db.py")

    assert deploy.run().returncode == 0
    installed = next(deploy.link("current").glob("lib/python*/site-packages/bridge/db.py"))
    assert installed.read_text().endswith(marker)


def test_rollback_swaps_back_to_the_previous_release_and_again_forward(deploy: Deploy) -> None:
    assert deploy.run().returncode == 0
    first = deploy.link("current")
    deploy.commit("second")
    assert deploy.run().returncode == 0
    second = deploy.link("current")
    assert second != first and deploy.link("previous") == first

    back = deploy.run("rollback")

    assert back.returncode == 0, back.stderr
    assert (deploy.link("current"), deploy.link("previous")) == (first, second)
    assert deploy.launchctl_log.read_text().count("kickstart -k") == 3
    assert deploy.run("rollback").returncode == 0
    assert (deploy.link("current"), deploy.link("previous")) == (second, first)


def test_old_releases_are_pruned_to_the_newest_five_but_never_the_current_one(deploy: Deploy) -> None:
    releases = deploy.root / "releases"
    # Named to sort after any real release, so only its being current keeps the one this deploy makes.
    stale = [releases / f"2099010{i}T000000Z-old" for i in range(1, 7)]
    for path in stale:
        (path / "bridge").mkdir(parents=True)

    assert deploy.run().returncode == 0

    kept = {p.name for p in releases.iterdir()}
    assert kept == {p.name for p in stale[1:]} | {deploy.link("current").parent.name}


def test_database_copies_are_pruned_to_the_newest_20_keeping_the_one_this_deploy_made(
    deploy: Deploy, bridge_env: BridgeEnv
) -> None:
    backups = bridge_env.state_dir / "backups"
    backups.mkdir(parents=True)
    old = [backups / f"bridge-pre-old{i:02d}.db" for i in range(25)]
    for age, path in enumerate(reversed(old)):
        path.write_text("x")
        os.utime(path, (1_700_000_000 - age, 1_700_000_000 - age))
    (backups / "settings.json.20261017-202605").write_text("{}")

    assert deploy.run().returncode == 0

    made = next(backups.glob("bridge-pre-[0-9a-f]*.db"))
    kept = {p.name for p in backups.iterdir()}
    assert kept == {made.name, "settings.json.20261017-202605", *(p.name for p in old[-19:])}
    deleted = (bridge_env.state_dir / "deploys/pruned-db-copies.txt").read_text()
    assert [line.split()[2] for line in deleted.splitlines()] == [str(p) for p in reversed(old[:6])]


def test_a_release_a_running_process_was_started_from_is_not_pruned(deploy: Deploy) -> None:
    releases = deploy.root / "releases"
    stale = [releases / f"2099010{i}T000000Z-old" for i in range(1, 7)]
    for path in stale:
        (path / "bridge/bin").mkdir(parents=True)
    # What ps shows for a host tab's loop: the release's own python in its argv.
    loop = subprocess.Popen(["/bin/sh", "-c", "sleep 60; :", str(stale[0] / "bridge/bin/python"), "_host-tab"])
    try:
        assert deploy.run().returncode == 0
    finally:
        loop.kill()
        loop.wait()

    assert stale[0].exists()


def test_a_second_deploy_waits_for_nobody_and_stops_while_one_runs(deploy: Deploy) -> None:
    deploy.root.mkdir(parents=True)
    holder = subprocess.Popen(["lockf", str(deploy.root / "deploy.lock"), "sleep", "60"])
    try:
        # Until the holder has the lock, lockf -t 0 still gets it; wait for that, not for a fixed time.
        lock = str(deploy.root / "deploy.lock")
        held = wait_for(lambda: subprocess.run(["lockf", "-t", "0", lock, "true"], check=False).returncode != 0, 60)
        assert held, "the holder never took the lock"
        result = deploy.run()
    finally:
        holder.kill()
        holder.wait()

    assert result.returncode != 0
    assert "already locked" in result.stderr
    assert not (deploy.root / "current").exists()


def test_a_type_error_stops_the_deploy_before_anything_is_installed(deploy: Deploy, bridge_env: BridgeEnv) -> None:
    result = deploy.run(typecheck="false")

    assert result.returncode == 1
    assert "stopped at 'pyright' (exit 1): type errors: see" in result.stderr
    assert not (deploy.root / "current").exists()
    assert not [*(deploy.root / "releases").iterdir()], "nothing installed"
    assert [*(bridge_env.state_dir / "deploys").glob("*-pyright.txt")]
    with bridge_env.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE board = 1").fetchone()[0] == 0, "nothing announced"


def test_a_failing_test_stops_the_deploy_before_anything_is_installed(deploy: Deploy, bridge_env: BridgeEnv) -> None:
    result = deploy.run(tests="false")

    assert result.returncode == 1
    assert "stopped at 'tests' (exit 1): tests failed: see" in result.stderr
    assert not (deploy.root / "current").exists()
    assert not [*(deploy.root / "releases").iterdir()], "nothing installed"
    assert [*(bridge_env.state_dir / "deploys").glob("*-tests.txt")]


def test_an_unreachable_worker_host_stops_the_deploy_at_tests_and_says_so(deploy: Deploy) -> None:
    deploy.env["GUILD_SUITE_HOST"] = "nohost.invalid"
    result = deploy.run(tests="")

    assert result.returncode == 1
    assert "host-suite: cannot reach the worker host nohost.invalid (ssh failed)" in result.stderr
    assert "stopped at 'tests' (exit 3): tests failed: see" in result.stderr
    assert not [*(deploy.root / "releases").iterdir()], "nothing installed"


def test_a_test_that_passed_only_alone_is_named_and_does_not_stop_the_deploy(deploy: Deploy, tmp_path: Path) -> None:
    suite = tmp_path / "suite.sh"
    suite.write_text(
        "#!/bin/sh\n"
        "echo 'FAILED tests/test_x.py::test_y - timeout'\n"
        "echo 'host-suite: FLAKY: the failures above passed alone'\n"
    )
    suite.chmod(0o755)

    result = deploy.run(tests=str(suite))

    assert result.returncode == 0, result.stderr
    assert "deploy: flaky tests (failed in parallel, passed alone), fix them:" in result.stderr
    assert "FAILED tests/test_x.py::test_y - timeout" in result.stderr


def test_an_entry_point_that_is_no_venvs_is_not_taken_as_the_release_to_roll_back_to(deploy: Deploy) -> None:
    entry = deploy.home / ".local/bin/bridge"
    entry.unlink()
    entry.write_text("#!/bin/sh\nexit 0\n")
    entry.chmod(0o755)

    result = deploy.run()

    assert result.returncode == 1
    assert "stopped at 'find the release to roll back to'" in result.stderr
    assert not list((deploy.root / "releases").iterdir())


def test_a_failing_step_stops_the_deploy_and_names_it_before_anything_is_installed(
    deploy: Deploy, bridge_env: BridgeEnv
) -> None:
    result = deploy.run(check="no-such-command")

    assert result.returncode == 1
    assert "stopped at 'deploy-check before'" in result.stderr
    assert not (deploy.root / "current").exists()
    assert not list((deploy.root / "releases").iterdir())
    with bridge_env.connect() as conn:
        assert conn.execute("SELECT count(*) FROM messages WHERE board = 1").fetchone()[0] == 0


def test_a_dirty_checkout_is_not_deployed(deploy: Deploy) -> None:
    (deploy.checkout / "stray.txt").write_text("x")

    result = deploy.run()

    assert result.returncode == 1
    assert "stopped at 'check the checkout'" in result.stderr
    assert not (deploy.root / "current").exists()


def test_a_deploy_that_would_drop_the_live_commit_stops_unless_told_to_replace_it(deploy: Deploy) -> None:
    deploy.commit("live but never pushed")
    assert deploy.run().returncode == 0
    live = deploy.link("current")
    subprocess.run(["git", "reset", "-q", "--hard", "HEAD~1"], cwd=deploy.checkout, check=True)
    deploy.commit("rebased on a main without it")

    result = deploy.run()

    assert result.returncode == 1
    sha = live.parent.name.partition("-")[2]
    assert f"stopped at 'keep the live commit' (exit 1): the live release is {sha}, which" in result.stderr
    assert "--replace-live" in result.stderr
    assert deploy.link("current") == live
    assert [*(deploy.root / "releases").iterdir()] == [live.parent], "nothing installed"

    replaced = deploy.run("--replace-live")

    assert replaced.returncode == 0, replaced.stderr
    assert deploy.link("current") != live and deploy.link("previous") == live


def test_a_commit_the_pre_push_hook_refuses_stops_the_deploy_before_anything_is_installed(
    deploy: Deploy, bridge_env: BridgeEnv
) -> None:
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=deploy.checkout, check=True)
    hooks = deploy.checkout / ".git/hooks"
    # Refuses as the leak gate does: a word in a commit message the push would send past origin/main.
    (hooks / "pre-push").write_text(
        "#!/bin/sh\nwhile read -r _ local _ remote; do\n"
        '  messages=$(git log --format=%B "$local" "^$remote") || exit 3\n'
        "  case $messages in *private-word*) echo refused; exit 1;; esac\n"
        "done\nexit 0\n"
    )
    (hooks / "pre-push").chmod(0o755)
    assert deploy.run().returncode == 0, "origin/main..HEAD holds no refused word"
    live = deploy.link("current")
    deploy.commit("names a private-word")

    result = deploy.run()

    assert result.returncode == 1
    assert "stopped at 'pre-push hook' (exit 1): the push would be refused: see" in result.stderr
    assert deploy.link("current") == live
    assert [*(deploy.root / "releases").iterdir()] == [live.parent], "nothing installed"
    assert [p.read_text() for p in (bridge_env.state_dir / "deploys").glob("*-pre-push.txt")].count("refused\n") == 1


def test_a_deploy_after_rolling_back_to_uvs_own_venv_has_no_live_commit_to_keep(deploy: Deploy) -> None:
    assert deploy.run().returncode == 0
    assert deploy.run("rollback").returncode == 0
    assert deploy.link("current") == deploy.home / ".local/share/uv/tools/bridge"

    result = deploy.run()

    assert result.returncode == 0, result.stderr
    assert deploy.link("current").parent.parent == deploy.root / "releases"


class _AnswerOk(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def second_guild(deploy: Deploy) -> Iterator[Path]:
    """A home from `guild new`; `deploy` then deploys to it, with a stand-in for the dashboard launchd would start."""
    subprocess.run([VENV_BIN / "guild", "new", "demo"], env=deploy.env, check=True, capture_output=True)
    home = deploy.home / ".guild-demo"
    # As launchctl does, it can restart only a service that was started.
    launchctl = Path(deploy.env["PATH"].split(os.pathsep)[0], "launchctl")
    started = launchctl.with_name("service-started")
    launchctl.write_text(
        f'#!/bin/sh\necho "$@" >> "{deploy.launchctl_log}"\ncase $1 in\n'
        f'  bootstrap) touch "{started}" ;;\n  kickstart) [ -e "{started}" ] || exit 113 ;;\nesac\n'
    )
    for name in ("BRIDGE_STATE_DIR", "BRIDGE_CONFIG", "CLAUDE_CONFIG_DIR"):
        del deploy.env[name]
    deploy.env["GUILD_HOME"] = str(home)
    port = tomllib.loads((home / "config.toml").read_text())["dashboard_port"]
    server = HTTPServer(("127.0.0.1", port), _AnswerOk)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield home
    server.shutdown()
    server.server_close()


def read_checksums(folder: Path, but: Path) -> dict[str, str]:
    return {
        str(path): os.readlink(path) if path.is_symlink() else sha256(path.read_bytes()).hexdigest()
        for path in folder.rglob("*")
        if (path.is_symlink() or path.is_file()) and not path.is_relative_to(but)
    }


def read_sha(deploy: Deploy) -> str:
    return subprocess.run(
        ["git", "rev-parse", "--short=12", "HEAD"], cwd=deploy.checkout, capture_output=True, text=True, check=True
    ).stdout.strip()


def test_a_second_guild_is_deployed_updated_and_rolled_back_without_touching_the_first(
    deploy: Deploy, second_guild: Path
) -> None:
    before = read_checksums(deploy.home, but=second_guild)
    plist = deploy.home / "Library/LaunchAgents/dev.bridge.serve.demo.plist"

    skill = second_guild / "claude/skills/bridge"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("old rules")
    (skill / "house.md").write_text("its owner's rules")

    result = deploy.run(check="no-such-command")

    assert result.returncode == 0, result.stderr
    assert "stopped at" not in result.stderr
    assert "deploy-check not run: log in to this Guild's Claude first" in result.stdout
    assert "rollback" not in result.stdout
    shipped = (deploy.checkout / "agent/skills/bridge/SKILL.md").read_text()
    assert (skill / "SKILL.md").read_text() == shipped.replace("~/.claude/skills", "~/.guild-demo/claude/skills")
    assert (skill / "house.md").read_text() == "its owner's rules"
    first = os.readlink(second_guild / "current")
    assert Path(first).parent.parent == second_guild / "releases"
    assert not (second_guild / "previous").exists()
    for name in ("bridge", "bridge-hook", "guild"):
        assert os.readlink(second_guild / "bin" / name) == f"{second_guild}/current/bin/{name}"
    hooks = json.dumps(json.loads((second_guild / "claude/settings.json").read_text())["hooks"])
    assert f"GUILD_HOME={second_guild}" in hooks and f"{second_guild}/bin/bridge-hook" in hooks
    assert str(second_guild) in plist.read_text()

    deploy.commit("second")
    result = deploy.run()

    assert result.returncode == 0, result.stderr
    sha = read_sha(deploy)
    assert (second_guild / f"state/backups/bridge-pre-{sha}.db").exists()
    assert (second_guild / f"state/deploys/{sha}-check-after.txt").exists()
    assert os.readlink(second_guild / "previous") == first
    assert f"GUILD_HOME={second_guild} " in result.stdout, "the rollback line names the home"

    assert deploy.run("rollback").returncode == 0
    assert os.readlink(second_guild / "current") == first
    calls = deploy.launchctl_log.read_text().splitlines()
    assert calls and all("dev.bridge.serve.demo" in call for call in calls)
    assert sum(call.startswith("bootstrap") for call in calls) == 1, "later deploys restart it"
    after = read_checksums(deploy.home, but=second_guild)
    assert after.pop(str(plist))
    assert after == before


@pytest.mark.parametrize(
    ("log", "reused"),
    [
        ("9 passed in 60.1s\nhost-suite: pyright clean\n", True),
        ("1 failed, 8 passed in 60.1s\n1 passed in 2.0s\nhost-suite: FLAKY: x\nhost-suite: pyright clean\n", True),
        ("1 failed, 8 passed in 60.1s\n1 failed in 2.0s\nhost-suite: pyright clean\n", False),
        ("9 passed in 60.1s\nhost-suite: pyright found type errors\n", False),
        ("", False),
    ],
)
def test_a_second_guilds_deploy_skips_the_suite_only_when_the_first_guilds_log_says_it_passed(
    deploy: Deploy, second_guild: Path, log: str, reused: bool
) -> None:
    path = deploy.home / ".local/state/bridge/deploys" / f"{read_sha(deploy)}-tests.txt"
    path.parent.mkdir(parents=True)
    path.write_text(log)

    # The step after the tests is stopped at, so only the tests' own outcome differs.
    Path(deploy.env["PATH"].split(os.pathsep)[0], "uv").write_text("#!/bin/sh\nexit 1\n")
    Path(deploy.env["PATH"].split(os.pathsep)[0], "uv").chmod(0o755)
    result = deploy.run(tests="false")

    assert ("tests not run again: this commit passed them" in result.stdout) is reused
    assert ("stopped at 'tests'" in result.stderr) is not reused
    assert path.read_text() == log


def test_a_first_deploy_that_failed_after_the_swap_is_retried_without_a_login_and_the_next_one_checks(
    deploy: Deploy, second_guild: Path
) -> None:
    launchctl = Path(deploy.env["PATH"].split(os.pathsep)[0], "launchctl")
    working = launchctl.read_text()
    launchctl.write_text("#!/bin/sh\nexit 1\n")

    failed = deploy.run(check="no-such-command")

    assert "stopped at 'bridge install-service'" in failed.stderr
    assert (second_guild / "current").is_symlink()
    launchctl.write_text(working)
    retried = deploy.run(check="no-such-command")
    assert retried.returncode == 0, retried.stderr
    assert "deploy-check not run" in retried.stdout
    checked = deploy.run(check="no-such-command")
    assert "stopped at 'deploy-check before'" in checked.stderr


@pytest.mark.parametrize("folder", [".guild-typo", "shop", "relative"])
def test_a_guild_home_that_guild_new_did_not_make_is_refused(deploy: Deploy, tmp_path: Path, folder: str) -> None:
    (tmp_path / "shop").mkdir()
    (tmp_path / "shop/config.toml").write_text("")
    deploy.env["GUILD_HOME"] = ".guild-demo" if folder == "relative" else str(tmp_path / folder)

    result = deploy.run()

    assert result.returncode == 1
    assert result.stderr.splitlines() == [
        "deploy: GUILD_HOME must be the full path of a .guild-<name> folder made by guild new, "
        f"not '{deploy.env['GUILD_HOME']}'"
    ]
    assert not (tmp_path / ".guild-typo").exists()
