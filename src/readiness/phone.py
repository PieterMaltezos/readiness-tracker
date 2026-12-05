"""Open the dashboard to your own phone over Tailscale, never to the internet.

`tailscale serve` (checked against tailscale.com/kb/1242/tailscale-serve and
kb/1312/serve on 2026-12-05):

- `tailscale serve --bg --https=443 http://127.0.0.1:<port>` proxies HTTPS on the
  computer's tailnet name to the local dashboard. Only devices in your tailnet can
  reach it (and access rules apply). --bg keeps it on across reboots until turned off.
- Proxies must point at http://127.0.0.1, which is where the dashboard listens.
- `tailscale serve --https=443 off` turns it off; `tailscale serve status` lists it.
- Serve needs HTTPS certificates in the tailnet; the first run asks for consent in
  the browser when they are not enabled yet.
- This is Serve, not Funnel: `tailscale funnel` would make it public. Never used here.

The tailnet name comes from `tailscale status --json`: Self.DNSName, of the form
"host.<MagicDNS suffix>." (ipnstate.Status in the open source client).
"""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
from collections.abc import Callable
from pathlib import Path

# The CLI inside the Mac app, when `tailscale` is not on the PATH.
MAC_APP_CLI = Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale")

Run = Callable[..., subprocess.CompletedProcess]


class PhoneError(RuntimeError):
    pass


def find_cli(which: Callable[[str], str | None] = shutil.which) -> str:
    found = which("tailscale")
    if found:
        return found
    if MAC_APP_CLI.exists():
        return str(MAC_APP_CLI)
    raise PhoneError(
        "Tailscale is not installed here. Install it on this computer and on your "
        "phone, sign in to the same account on both, then run this again."
    )


def tailnet_name(cli: str, run: Run | None = None) -> str:
    run = run or subprocess.run
    r = run([cli, "status", "--json"], capture_output=True, text=True, timeout=20, check=False)
    if r.returncode != 0:
        raise PhoneError("Tailscale is not running or not signed in: start it, then retry.")
    try:
        name = (json.loads(r.stdout).get("Self") or {}).get("DNSName") or ""
    except ValueError:
        name = ""
    name = name.rstrip(".")
    if not name:
        raise PhoneError("Tailscale gave no name for this computer; is MagicDNS on?")
    return name


def dashboard_listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def serve(cli: str, port: int, run: Run | None = None) -> None:
    run = run or subprocess.run
    # Interactive on purpose: the first time, the CLI may ask to enable HTTPS.
    r = run([cli, "serve", "--bg", "--https=443", f"http://127.0.0.1:{port}"], check=False)
    if r.returncode != 0:
        raise PhoneError("`tailscale serve` failed; see its message above.")


def stop(cli: str, run: Run | None = None) -> None:
    run = run or subprocess.run
    r = run([cli, "serve", "--https=443", "off"], check=False)
    if r.returncode != 0:
        raise PhoneError("`tailscale serve ... off` failed; see its message above.")


def phone_url(name: str) -> str:
    return f"https://{name}/?view=phone"
