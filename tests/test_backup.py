import os
import shutil
import sqlite3
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import ON_MAC

SCRIPT = Path(__file__).resolve().parent.parent / "scripts/backup.sh"
PICK = SCRIPT.with_name("pick-old-backups.awk")
AGE = shutil.which("age") or ""
AGE_KEYGEN = shutil.which("age-keygen") or ""

pytestmark = pytest.mark.skipif(
    not (AGE and AGE_KEYGEN and shutil.which("sqlite3")),
    reason="needs age, age-keygen and the sqlite3 CLI (Debian/Ubuntu: apt install age sqlite3)",
)


@dataclass
class Backup:
    home: Path
    tmp: Path
    identity: str
    env: dict[str, str]
    launchctl_log: Path

    @property
    def backups(self) -> Path:
        return self.home / ".guild/backups"

    def run(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/bash", str(SCRIPT), *args],
            env={**self.env, **extra},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def decrypt(self, archive: Path, into: Path) -> list[str]:
        key = self.tmp.parent / "key.txt"
        key.write_text(self.identity + "\n")
        into.mkdir()
        plain = subprocess.run([AGE, "-d", "-i", str(key), str(archive)], capture_output=True, check=True).stdout
        subprocess.run(["tar", "-x", "-C", str(into)], input=plain, check=True)
        names = subprocess.run(["tar", "-t"], input=plain, capture_output=True, check=True).stdout.decode()
        return names.split()


def today() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


@pytest.fixture
def backup(tmp_path: Path) -> Backup:
    home = tmp_path / "home"
    guild = home / ".guild"
    (guild / "people").mkdir(parents=True)
    (guild / "people/someone.md").write_text("notes\n")
    (guild / "backups").mkdir()
    (guild / "backups/backup.log").write_text("old log\n")
    for cache in ("codex-home/someone/cache", "codex-home/someone/plugins/cache", "work/task/tool/.cache"):
        (guild / cache).mkdir(parents=True)
        (guild / cache / "blob").write_text("rebuilt\n")
    (guild / "work/task/cache").mkdir()
    (guild / "work/task/cache/result.json").write_text("{}\n")
    key = subprocess.run([AGE_KEYGEN], capture_output=True, text=True, check=True).stdout
    identity = next(line for line in key.splitlines() if line.startswith("AGE-SECRET-KEY-"))
    public = subprocess.run([AGE_KEYGEN, "-y"], input=identity, capture_output=True, text=True, check=True).stdout
    (guild / "backup-recipient.txt").write_text(public)
    state = tmp_path / "state"
    state.mkdir()
    db = sqlite3.connect(state / "bridge.db")
    db.execute("create table t (v text)")
    db.execute("insert into t values ('kept')")
    db.commit()
    db.close()
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    log = tmp_path / "launchctl.log"
    (stub_bin / "launchctl").write_text(f'#!/bin/sh\necho "$@" >> "{log}"\n')
    (stub_bin / "launchctl").chmod(0o755)
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    env = {
        "HOME": str(home),
        "USER": "tester",
        "TMPDIR": str(tmp),
        "BRIDGE_STATE_DIR": str(state),
        "PATH": f"{stub_bin}{os.pathsep}{os.path.dirname(AGE)}{os.pathsep}/usr/bin:/bin:/usr/sbin:/sbin",
    }
    return Backup(home=home, tmp=tmp, identity=identity, env=env, launchctl_log=log)


def test_backup_holds_guild_and_db_and_says_once_there_is_no_copy_folder(backup: Backup, tmp_path: Path) -> None:
    result = backup.run()

    assert result.returncode == 0, result.stderr
    assert result.stdout.count("no copy folder configured") == 1
    archives = sorted(p.name for p in backup.backups.glob("*.tar.age"))
    assert archives == [f"{today()}.tar.age"]
    assert (backup.backups / archives[0]).stat().st_mode & 0o077 == 0
    out = tmp_path / "out"
    names = backup.decrypt(backup.backups / archives[0], out)
    assert ".guild/people/someone.md" in names
    assert ".guild/backup-recipient.txt" in names
    assert "bridge.db" in names
    assert not [n for n in names if n.startswith(".guild/backups") or n.endswith("/blob")]
    assert ".guild/work/task/cache/result.json" in names
    assert sqlite3.connect(out / "bridge.db").execute("select v from t").fetchall() == [("kept",)]
    assert list(backup.tmp.iterdir()) == []


def write_old_backups(folder: Path, count: int) -> list[str]:
    """Dated and timed oldest first, as the daily runs leave them."""
    names = [f"2020-01-{day:02d}.tar.age" for day in range(1, count + 1)]
    for day, name in enumerate(names):
        (folder / name).write_text("x")
        at = 1_600_000_000 + day * 86_400
        os.utime(folder / name, (at, at))
    return names


def test_backup_keeps_the_newest_3_here_and_7_in_the_copy_folder(backup: Backup, tmp_path: Path) -> None:
    copy = tmp_path / "Cloud Docs/guild-backup"
    copy.mkdir(parents=True)
    old = write_old_backups(backup.backups, 20)
    write_old_backups(copy, 20)
    (copy / "unrelated.txt").write_text("keep me")
    (copy / "2020-02-01.tar.age.part").write_text("left by a cut copy")

    planned = backup.run("dry-run", GUILD_BACKUP_COPY_DIR=str(copy))

    assert planned.returncode == 0, planned.stderr
    assert planned.stdout.count("would delete") == 18 + 14
    assert f"would delete {backup.backups}/2020-01-18.tar.age (" in planned.stdout
    assert f"would delete {copy}/2020-01-14.tar.age (" in planned.stdout
    assert len(list(backup.backups.glob("*.tar.age"))) == 20

    result = backup.run(GUILD_BACKUP_COPY_DIR=str(copy))

    assert result.returncode == 0, result.stderr
    assert sorted(p.name for p in backup.backups.glob("*.tar.age")) == [*old[-2:], f"{today()}.tar.age"]
    assert sorted(p.name for p in copy.glob("*.tar.age")) == [*old[-6:], f"{today()}.tar.age"]
    assert f"deleted {backup.backups}/2020-01-01.tar.age (" in result.stdout
    assert (copy / "2020-02-01.tar.age.part").exists()
    assert (copy / "unrelated.txt").exists()
    assert (backup.backups / "backup.log").exists()
    assert (copy / f"{today()}.tar.age").read_bytes() == (backup.backups / f"{today()}.tar.age").read_bytes()
    assert "no copy folder" not in result.stdout


def test_copy_folder_from_the_guild_file_expands_the_home_tilde(backup: Backup) -> None:
    (backup.home / ".guild/backup-copy-dir.txt").write_text("# synced by iCloud\n~/Cloud Docs/guild-backup\n")

    result = backup.run()

    assert result.returncode == 0, result.stderr
    assert (backup.home / "Cloud Docs/guild-backup" / f"{today()}.tar.age").exists()


def test_backup_without_a_recipient_fails_and_leaves_no_archive(backup: Backup) -> None:
    (backup.home / ".guild/backup-recipient.txt").unlink()

    result = backup.run()

    assert result.returncode == 1
    assert "backup-recipient.txt" in result.stderr
    assert list(backup.backups.glob("*.tar.age*")) == []


def test_restore_test_decrypts_checks_and_removes_the_plaintext(backup: Backup) -> None:
    assert backup.run().returncode == 0

    result = backup.run("restore-test", GUILD_BACKUP_TEST_IDENTITY=backup.identity)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith(f"restore-test: ok ({today()}.tar.age)")
    assert ".guild/people/someone.md" in result.stdout
    assert list(backup.tmp.iterdir()) == []


def test_restore_test_fails_with_the_wrong_identity_and_still_removes_its_temp_files(backup: Backup) -> None:
    assert backup.run().returncode == 0
    other = subprocess.run([AGE_KEYGEN], capture_output=True, text=True, check=True).stdout
    wrong = next(line for line in other.splitlines() if line.startswith("AGE-SECRET-KEY-"))

    result = backup.run("restore-test", GUILD_BACKUP_TEST_IDENTITY=wrong)

    assert result.returncode == 1
    assert "restore-test: fail at decrypt" in result.stderr
    assert list(backup.tmp.iterdir()) == []


def test_restore_test_without_a_backup_fails(backup: Backup) -> None:
    result = backup.run("restore-test", GUILD_BACKUP_TEST_IDENTITY=backup.identity)

    assert result.returncode == 1
    assert "restore-test: fail: no backup" in result.stderr


@pytest.mark.skipif(not ON_MAC, reason="installs a macOS LaunchAgent, checked with plutil")
def test_install_writes_a_daily_agent_and_uninstall_removes_it(backup: Backup) -> None:
    plist = backup.home / "Library/LaunchAgents/dev.guild.backup.plist"

    result = backup.run("install", GUILD_BACKUP_COPY_DIR="/x/Mobile Documents/guild-backup")

    assert result.returncode == 0, result.stderr
    subprocess.run(["plutil", "-lint", str(plist)], check=True, capture_output=True)
    text = plist.read_text()
    for part in (
        "<string>dev.guild.backup</string>",
        f"<string>{SCRIPT}</string>",
        "<key>Hour</key><integer>3</integer><key>Minute</key><integer>30</integer>",
        f"<string>{backup.env['BRIDGE_STATE_DIR']}</string>",
        "<string>/x/Mobile Documents/guild-backup</string>",
        os.path.dirname(AGE),
    ):
        assert part in text
    uid = os.getuid()
    assert f"bootstrap gui/{uid} {plist}" in backup.launchctl_log.read_text()

    result = backup.run("uninstall")

    assert result.returncode == 0, result.stderr
    assert not plist.exists()
    assert backup.launchctl_log.read_text().splitlines()[-1] == f"bootout gui/{uid}/dev.guild.backup"


def pick(keep: int, cap: int, backups: list[tuple[str, bool]]) -> list[str]:
    lines = "".join(f"{name} {'off-mac' if safe else 'only-here'}\n" for name, safe in backups)
    done = subprocess.run(
        ["awk", "-v", f"keep={keep}", "-v", f"cap={cap}", "-f", str(PICK)],
        input=lines,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.splitlines()


@pytest.mark.parametrize(
    ("safe", "picked"),
    [
        ("111111111", ["delete d6", "delete d5", "delete d4", "delete d3", "delete d2", "delete d1"]),
        ("000000000", ["lost d2", "lost d1"]),
        ("000101000", ["delete d6", "delete d4"]),
        ("000000011", ["delete d2", "delete d1"]),
        ("111000000", ["lost d2", "lost d1"]),
    ],
)
def test_past_the_newest_3_a_backup_goes_once_it_has_an_off_mac_copy_and_past_7_anyway(
    safe: str, picked: list[str]
) -> None:
    newest_first = [(f"d{9 - i}", flag == "1") for i, flag in enumerate(safe)]

    assert pick(3, 7, newest_first) == picked


def test_a_backup_waits_here_until_icloud_has_uploaded_it_and_the_rest_is_logged(backup: Backup) -> None:
    copy = backup.home / "Library/Mobile Documents/com~apple~CloudDocs/guild-backup"
    copy.mkdir(parents=True)
    old = write_old_backups(backup.backups, 9)
    write_old_backups(copy, 9)
    stub_bin = Path(backup.env["PATH"].split(os.pathsep)[0])
    (stub_bin / "osascript").write_text(
        "#!/bin/sh\ncat >/dev/null\nshift 3\n"
        'for p in "$@"; do case " $UPLOADED " in *" ${p##*/} "*) echo "$p";; esac; done\n'
    )
    (stub_bin / "brctl").write_text(f'#!/bin/sh\necho "$@" >> "{backup.tmp.parent}/brctl.log"\n')
    for name in ("osascript", "brctl"):
        (stub_bin / name).chmod(0o755)
    uploaded = f"{old[4]} {old[1]}"

    planned = backup.run("dry-run", GUILD_BACKUP_COPY_DIR=str(copy), UPLOADED=uploaded)

    assert planned.returncode == 0, planned.stderr
    assert planned.stdout.splitlines() == [
        f"would delete {backup.backups}/{old[4]} (1 bytes)",
        f"would delete {backup.backups}/{old[1]} (1 bytes)",
        f"would delete {backup.backups}/{old[0]} (1 bytes), no off-Mac copy",
        f"would delete {copy}/{old[2]} (1 bytes)",
        f"would delete {copy}/{old[1]} (1 bytes)",
        f"would delete {copy}/{old[0]} (1 bytes), no off-Mac copy",
    ]

    result = backup.run(GUILD_BACKUP_COPY_DIR=str(copy), UPLOADED=uploaded)

    assert result.returncode == 0, result.stderr
    here = [old[2], old[3], *old[5:], f"{today()}.tar.age"]
    assert sorted(p.name for p in backup.backups.glob("*.tar.age")) == here
    assert sorted(p.name for p in copy.glob("*.tar.age")) == [*old[3:], f"{today()}.tar.age"]
    assert f"backup: deleted from {backup.backups} with no off-Mac copy: {old[0]}" in result.stdout
    assert f"backup: deleted from {copy} with no off-Mac copy: {old[0]}" in result.stdout
    assert (backup.tmp.parent / "brctl.log").read_text() == f"evict {copy}/{old[4]}\n"
    waiting = " ".join([*old[3:4], *old[5:]])
    assert f"backup: not uploaded to iCloud yet, so also kept on this disk: {waiting}" in result.stdout


def test_when_icloud_cannot_be_asked_no_copy_counts_as_uploaded(backup: Backup) -> None:
    copy = backup.home / "Library/Mobile Documents/com~apple~CloudDocs/guild-backup"
    copy.mkdir(parents=True)
    old = write_old_backups(backup.backups, 8)
    write_old_backups(copy, 8)
    stub_bin = Path(backup.env["PATH"].split(os.pathsep)[0])
    (stub_bin / "osascript").write_text("#!/bin/sh\necho /x/" + old[0] + "\nexit 1\n")
    (stub_bin / "osascript").chmod(0o755)

    result = backup.run(GUILD_BACKUP_COPY_DIR=str(copy))

    assert result.returncode == 0, result.stderr
    assert "could not ask iCloud what it has uploaded" in result.stderr
    assert sorted(p.name for p in backup.backups.glob("*.tar.age")) == [*old[2:], f"{today()}.tar.age"]
    assert f"backup: deleted from {backup.backups} with no off-Mac copy: {old[1]} {old[0]}" in result.stdout
