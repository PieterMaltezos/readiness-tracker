"""Push the morning result to the coach's phone through ntfy.

Publish API (checked against docs.ntfy.sh/publish on 2026-12-05):

- POST https://<server>/<topic>, the message as the body (UTF-8, up to 4,096 bytes).
- Headers: Title (X-Title), Priority (1 min .. 3 default .. 5 max), Tags (comma
  separated; emoji short codes show as emojis), Click (URL opened on tap),
  Authorization: Bearer <access token> for protected topics.
- Topic names: letters, digits, - and _, up to 64 characters. On the public
  ntfy.sh there is no sign-up: the topic is essentially a password.
- ntfy.sh allows 250 messages a day; one run sends one message.
- Not every client handles UTF-8 in headers; any header may be RFC 2047 encoded,
  which is done here for a title with non-ASCII characters.

Privacy: the default message holds only counts per status. With
READINESS_NTFY_DETAIL=names it also holds each athlete's display name and status,
never health numbers. Failure pings say how many steps failed, not what.
"""

from __future__ import annotations

import base64
import logging
import unicodedata
from collections import Counter
from dataclasses import dataclass, field

import httpx

from readiness.config import Settings
from readiness.model.rules import Status

log = logging.getLogger(__name__)

ORDER = [Status.TALK_TO_COACH, Status.CAUTION, Status.INSUFFICIENT, Status.GO]
EMOJI = {
    Status.TALK_TO_COACH: "🔴",
    Status.CAUTION: "🟠",
    Status.INSUFFICIENT: "⚪",
    Status.GO: "🟢",
}
MAX_BYTES = 4096


class NtfyError(RuntimeError):
    pass


@dataclass
class Message:
    title: str
    body: str
    priority: int = 3
    tags: list[str] = field(default_factory=list)


def _header(text: str) -> str:
    """ASCII as is; anything else as RFC 2047 base64, which ntfy decodes."""
    if text.isascii():
        return text
    return "=?UTF-8?B?" + base64.b64encode(text.encode()).decode() + "?="


def _sort_name(name: str) -> str:
    """Accents ignored, so Élise sorts with the E's."""
    return unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()


def morning_message(
    results: list[tuple[str, str | None]], failed_steps: int, detail: str = "summary"
) -> Message:
    """results: (display name, status value or None when the athlete's run failed)."""
    statuses = [Status(s) for _, s in results if s is not None]
    counts = Counter(statuses)
    parts = [f"{counts[s]} {s.value}" for s in ORDER if counts[s]]
    title = "Readiness: " + (", ".join(parts) if parts else "no status")
    lines: list[str] = []
    if detail == "names":
        rank = {s.value: i for i, s in enumerate(ORDER)}
        for name, s in sorted(results, key=lambda r: (rank.get(r[1], -1), _sort_name(r[0]))):
            lines.append(f"{EMOJI[Status(s)]} {name}: {s}" if s else f"✕ {name}: no status")
    else:
        lines.append(" · ".join(f"{EMOJI[s]} {counts[s]} {s.value}" for s in ORDER if counts[s]))
    missing = sum(1 for _, s in results if s is None)
    if missing and detail != "names":
        lines.append(f"{missing} athlete(s) without a status.")
    if failed_steps:
        lines.append(f"{failed_steps} step(s) had problems; see data/logs on the job computer.")
    talk = counts[Status.TALK_TO_COACH]
    return Message(
        title=title,
        body="\n".join(x for x in lines if x) or "No athletes.",
        priority=4 if talk else 3,
        tags=["red_circle"] if talk else (["warning"] if failed_steps else ["sunrise"]),
    )


def failure_message(failed_steps: int) -> Message:
    return Message(
        title="Readiness job failed",
        body=f"{failed_steps} problem(s); see data/logs on the job computer.",
        priority=4,
        tags=["warning"],
    )


def configured(settings: Settings) -> bool:
    return settings.ntfy_topic is not None


def publish(http: httpx.Client, settings: Settings, msg: Message) -> None:
    """Send one message. Raises NtfyError (without the topic or token in the text)."""
    if settings.ntfy_topic is None:
        raise NtfyError("no ntfy topic set (READINESS_NTFY_TOPIC)")
    url = settings.ntfy_server.rstrip("/") + "/" + settings.ntfy_topic.get_secret_value()
    headers = {"Title": _header(msg.title), "Priority": str(msg.priority)}
    if msg.tags:
        headers["Tags"] = ",".join(msg.tags)
    if settings.dashboard_url:
        headers["Click"] = settings.dashboard_url
    if settings.ntfy_token is not None:
        headers["Authorization"] = f"Bearer {settings.ntfy_token.get_secret_value()}"
    body = msg.body.encode()
    if len(body) > MAX_BYTES:  # longer messages turn into attachments
        body = body[: MAX_BYTES - 3].decode(errors="ignore").encode() + b"..."
    try:
        r = http.post(url, content=body, headers=headers, timeout=20)
    except httpx.HTTPError as exc:
        raise NtfyError(f"ntfy: {type(exc).__name__}") from None
    if r.status_code != 200:
        raise NtfyError(f"ntfy: HTTP {r.status_code}")
