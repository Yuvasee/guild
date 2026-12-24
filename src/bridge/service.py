import os
import plistlib
import shutil
import subprocess
from pathlib import Path

from bridge.config import claude_config_dir, guild_home, map_guild_home_to_name, state_dir

_GUILD_HOME = guild_home()
LABEL = "dev.bridge.serve" + (f".{map_guild_home_to_name(_GUILD_HOME)}" if _GUILD_HOME else "")


def plist_path() -> Path:
    return Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"


def install_service(port: int) -> Path:
    """Runs the dashboard (and its maintenance and enrichment loops) under launchd, restarting it if it dies."""
    executable = shutil.which("bridge")
    if executable is None:
        raise RuntimeError("bridge is not on PATH; install it with `uv tool install` first")
    log = state_dir() / "serve.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    # launchd starts with a bare PATH; gh and agtermctl live in the user's usual places.
    path = os.pathsep.join(
        dict.fromkeys(
            [
                str(Path(executable).parent),
                "/opt/homebrew/bin",
                "/usr/local/bin",
                "/usr/bin",
                "/bin",
                "/usr/sbin",
                "/sbin",
                *os.environ.get("PATH", "").split(os.pathsep),
            ]
        )
    )
    plist = map_port_to_plist(executable, port, log, path)
    target = plist_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    _bootout()
    target.write_bytes(plistlib.dumps(plist))
    subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(target)], check=True, capture_output=True)
    return target


def map_port_to_plist(executable: str, port: int, log: Path, path: str) -> dict[str, object]:
    home = guild_home()
    guild_env = {"GUILD_HOME": str(home)} if home else {}
    if home or os.environ.get("CLAUDE_CONFIG_DIR"):
        guild_env["CLAUDE_CONFIG_DIR"] = str(claude_config_dir())
    return {
        "Label": LABEL,
        "ProgramArguments": [executable, "serve", "--port", str(port)],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        # Without it launchd throttles the job's CPU and I/O, and under load every hook waits on a write lock that a
        # descheduled serve thread still holds.
        "ProcessType": "Interactive",
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
        "EnvironmentVariables": {"PATH": path, "HOME": str(Path.home()), **guild_env},
    }


def uninstall_service() -> None:
    _bootout()
    plist_path().unlink(missing_ok=True)


def restart_service() -> None:
    subprocess.run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{LABEL}"], check=True, capture_output=True)


def _bootout() -> None:
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True, check=False)
