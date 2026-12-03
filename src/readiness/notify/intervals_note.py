"""Daily readiness note in the intervals.icu calendar.

Verified against the intervals.icu OpenAPI spec (https://intervals.icu/api/v1/docs)
on 2026-12-03:
- auth: HTTP Basic, username "API_KEY", password = the athlete's or coach's key
- GET  /api/v1/athlete/{id}/events?oldest=&newest=&category=NOTE
- POST /api/v1/athlete/{id}/events                (create)
- PUT  /api/v1/athlete/{id}/events/{eventId}      (update)
- event fields used: category=NOTE, start_date_local, name, description, external_id
- upsert by external_id only applies to events made by the same OAuth app, so it
  does not help with an API key. This module keeps its own mapping instead.

Rules: one note per athlete and day; never duplicate; only ever modify notes that
carry this tool's external_id. The tool writes nothing else to intervals.icu.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import UTC, date, datetime

import httpx

from readiness.notify.base import DailyNote
from readiness.sources.intervals import IntervalsApi, IntervalsError

__all__ = ["IntervalsError", "IntervalsNoteNotifier", "external_id", "render"]
from readiness.storage.db import Database

log = logging.getLogger(__name__)

NAME = "intervals_note"

TITLE_ICON = {"go": "🟢", "caution": "🟠", "talk to coach": "🔴", "insufficient data": "⚪"}
TITLE_LABEL = {
    "go": "Go",
    "caution": "Caution",
    "talk to coach": "Talk to coach",
    "insufficient data": "Insufficient data",
}


def external_id(athlete_id: str, day: date) -> str:
    return f"readiness:{athlete_id}:{day.isoformat()}"


def render(note: DailyNote) -> tuple[str, str]:
    """Title with the status, body with short reasons (flags first)."""
    title = (
        f"{TITLE_ICON.get(note.status, '')} Readiness: {TITLE_LABEL.get(note.status, note.status)}"
    )
    lines = [f"- {r}" for r in note.reasons]
    lines += ["", f"Advisory only · rules {note.rule_version}"]
    return title.strip(), "\n".join(lines)


class IntervalsNoteNotifier:
    name = NAME

    def __init__(
        self,
        db: Database,
        api_key: str,
        intervals_athlete_id: str,
        http: httpx.Client,
        attempts: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.db = db
        self.intervals_id = intervals_athlete_id
        self.api = IntervalsApi(api_key, http, attempts, sleep)

    def _call(self, method: str, path: str, **kw) -> httpx.Response:
        return self.api.request(method, f"/athlete/{self.intervals_id}{path}", **kw)

    _ok = staticmethod(IntervalsApi.ok)

    # --- lookup ---------------------------------------------------------------------

    def _ours(self, event: dict, xid: str) -> bool:
        return event.get("category") == "NOTE" and event.get("external_id") == xid

    def find_existing(self, athlete_id: str, day: date) -> dict | None:
        """Our note for this day: the remembered event if it still exists, else a
        calendar search for our external_id (survives a lost database)."""
        xid = external_id(athlete_id, day)
        row = self.db.query(
            "SELECT event_id FROM intervals_note WHERE athlete_id = ? AND date = ?",
            [athlete_id, day],
        )
        if row:
            r = self._call("GET", f"/events/{row[0]['event_id']}")
            if r.status_code != 404:
                ev = self._ok(r, "read note")
                if self._ours(ev, xid):
                    return ev
        r = self._call(
            "GET",
            "/events",
            params={"oldest": day.isoformat(), "newest": day.isoformat(), "category": "NOTE"},
        )
        events = self._ok(r, "list notes")
        ours = [e for e in events if self._ours(e, xid)]
        if len(ours) > 1:
            log.warning("%d readiness notes found for %s; updating the first", len(ours), day)
        return ours[0] if ours else None

    # --- publish -----------------------------------------------------------------------

    def publish(self, note: DailyNote) -> int:
        """Create or update the single note for (athlete, date). Returns its event id."""
        title, body = render(note)
        payload = {
            "category": "NOTE",
            "start_date_local": f"{note.date.isoformat()}T00:00:00",
            "name": title,
            "description": body,
            "external_id": external_id(note.athlete_id, note.date),
        }
        existing = self.find_existing(note.athlete_id, note.date)
        if existing is None:
            ev = self._ok(self._call("POST", "/events", json=payload), "create note")
            action = "created"
        elif existing.get("name") == title and existing.get("description") == body:
            ev, action = existing, "unchanged"
        else:
            ev = self._ok(
                self._call("PUT", f"/events/{existing['id']}", json=payload), "update note"
            )
            action = "updated"
        self.db.upsert(
            "intervals_note",
            [
                {
                    "athlete_id": note.athlete_id,
                    "date": note.date,
                    "event_id": int(ev["id"]),
                    "status": note.status,
                    "published_at": datetime.now(UTC),
                }
            ],
        )
        log.info("intervals.icu note %s for %s (%s)", action, note.date, note.status)
        return int(ev["id"])
