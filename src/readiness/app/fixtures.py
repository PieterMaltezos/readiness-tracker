"""Build an in-memory database from the synthetic test fixtures (development only)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from readiness.sources import trainingpeaks as tp
from readiness.sources import whoop
from readiness.storage.db import Database

FIXTURES = Path(__file__).resolve().parents[3] / "tests" / "fixtures"
FIXTURE_AS_OF = date(2026, 11, 29)  # a day inside the synthetic low-HRV block


def fixture_database(athlete_id: str = "me", tz: ZoneInfo | None = None) -> Database:
    tz = tz or ZoneInfo("Europe/Brussels")
    if not FIXTURES.exists():
        raise FileNotFoundError(f"fixtures not found at {FIXTURES}")
    db = Database()
    for resource in ("cycle", "sleep", "recovery", "workout"):
        i = 0
        while (p := FIXTURES / "whoop" / f"{resource}_page_{i}.json").exists():
            records = json.loads(p.read_text())["records"]
            rows = [whoop._parse(resource, athlete_id, r, tz) for r in records]
            db.upsert(whoop.TABLES[resource], rows)
            i += 1
    for name, now in (
        ("feed_2026-11-30.ics", datetime(2026, 11, 29, 5, tzinfo=UTC)),
        ("feed_2026-12-01.ics", datetime(2026, 11, 29, 6, tzinfo=UTC)),
    ):
        tp.store_feed(db, athlete_id, (FIXTURES / "trainingpeaks" / name).read_bytes(), tz, now=now)
    return db
