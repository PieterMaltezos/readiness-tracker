"""Run the morning job at a fixed time on this computer.

macOS: a launchd agent. If the Mac sleeps through the time, launchd runs the job
when it wakes. Linux: a systemd user timer with Persistent=true (same catch-up).
Nothing runs if the computer is off.
"""

from __future__ import annotations

import os
import platform
import plistlib
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

LABEL = "com.readiness-tracker.morning"


@dataclass
class ScheduleFiles:
    files: dict[Path, str]
    activate: list[list[str]]
    deactivate: list[list[str]]


def _command(repo: Path, uv: str) -> list[str]:
    return [uv, "run", "--project", str(repo), "readiness", "morning"]


def launchd(repo: Path, hour: int, minute: int, uv: str, home: Path) -> ScheduleFiles:
    logs = repo / "data" / "logs"
    plist = {
        "Label": LABEL,
        "ProgramArguments": _command(repo, uv),
        "WorkingDirectory": str(repo),
        "StartCalendarInterval": {"Hour": hour, "Minute": minute},
        "StandardOutPath": str(logs / "launchd.out.log"),
        "StandardErrorPath": str(logs / "launchd.err.log"),
        "EnvironmentVariables": {"PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin"},
    }
    path = home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    domain = f"gui/{os.getuid()}"
    return ScheduleFiles(
        files={path: plistlib.dumps(plist).decode()},
        activate=[["launchctl", "bootstrap", domain, str(path)]],
        deactivate=[["launchctl", "bootout", f"{domain}/{LABEL}"]],
    )


def systemd(repo: Path, hour: int, minute: int, uv: str, home: Path) -> ScheduleFiles:
    unit_dir = home / ".config" / "systemd" / "user"
    cmd = shlex.join(_command(repo, uv))
    service = (
        "[Unit]\nDescription=Readiness tracker morning job\n\n"
        f"[Service]\nType=oneshot\nWorkingDirectory={repo}\nExecStart={cmd}\n"
    )
    timer = (
        "[Unit]\nDescription=Readiness tracker morning job, daily\n\n"
        f"[Timer]\nOnCalendar=*-*-* {hour:02d}:{minute:02d}:00\nPersistent=true\n\n"
        "[Install]\nWantedBy=timers.target\n"
    )
    return ScheduleFiles(
        files={
            unit_dir / "readiness-morning.service": service,
            unit_dir / "readiness-morning.timer": timer,
        },
        activate=[
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", "--now", "readiness-morning.timer"],
        ],
        deactivate=[["systemctl", "--user", "disable", "--now", "readiness-morning.timer"]],
    )


def build(
    repo: Path, at: str, system: str | None = None, uv: str | None = None, home: Path | None = None
) -> ScheduleFiles:
    hour, minute = (int(x) for x in at.split(":"))
    if not (0 <= hour < 24 and 0 <= minute < 60):
        raise ValueError(f"bad time {at!r}; use HH:MM")
    system = system or platform.system()
    uv = uv or shutil.which("uv") or "uv"
    home = home or Path.home()
    if system == "Darwin":
        return launchd(repo, hour, minute, uv, home)
    if system == "Linux":
        return systemd(repo, hour, minute, uv, home)
    raise ValueError(f"scheduling on {system} is not supported; use Task Scheduler by hand")


def install(sf: ScheduleFiles) -> None:
    for path, content in sf.files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    for cmd in sf.deactivate:  # replace an earlier schedule cleanly
        subprocess.run(cmd, check=False, capture_output=True)
    for cmd in sf.activate:
        subprocess.run(cmd, check=True)


def remove(sf: ScheduleFiles) -> None:
    for cmd in sf.deactivate:
        subprocess.run(cmd, check=False, capture_output=True)
    for path in sf.files:
        path.unlink(missing_ok=True)
