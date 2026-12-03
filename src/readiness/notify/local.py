"""Job-failure alerts on the machine that runs the job (no email in version 1).

Shows a desktop notification where one is available (macOS, Linux desktops) and
always writes data/logs/last_failure.txt. Never contains secrets: callers pass
error texts that already exclude URLs and keys.
"""

from __future__ import annotations

import logging
import platform
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

log = logging.getLogger(__name__)


def _quote_applescript(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def desktop_notification(title: str, message: str) -> bool:
    try:
        if platform.system() == "Darwin" and shutil.which("osascript"):
            script = (
                f"display notification {_quote_applescript(message)} "
                f"with title {_quote_applescript(title)}"
            )
            subprocess.run(["osascript", "-e", script], check=False, timeout=10)
            return True
        if shutil.which("notify-send"):
            subprocess.run(["notify-send", title, message], check=False, timeout=10)
            return True
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("desktop notification failed: %s", exc)
    return False


def alert_failure(data_dir: Path, lines: list[str]) -> None:
    logs = data_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    (logs / "last_failure.txt").write_text(f"{stamp}\n" + "\n".join(lines) + "\n")
    desktop_notification("Readiness job failed", lines[0] if lines else "see data/logs")


def clear_failure(data_dir: Path) -> None:
    (data_dir / "logs" / "last_failure.txt").unlink(missing_ok=True)
