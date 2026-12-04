"""Build an in-memory database from the synthetic test fixtures (development only)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from readiness.config import Athlete
from readiness.model.rating import set_rating
from readiness.sources import intervals as icu
from readiness.sources import trainingpeaks as tp
from readiness.sources import whoop
from readiness.storage.db import Database

FIXTURES = Path(__file__).resolve().parents[3] / "tests" / "fixtures"
FIXTURE_AS_OF = date(2026, 11, 29)  # a day inside the synthetic low-HRV block


def fixture_roster() -> list[Athlete]:
    """You (WHOOP + TrainingPeaks) plus the synthetic intervals.icu riders."""
    roster = [
        Athlete(
            id="me",
            display_name="Me",
            recovery_source="whoop",
            plan_source="trainingpeaks_ics",
        )
    ]
    for p in json.loads((FIXTURES / "intervals" / "profiles.json").read_text()):
        roster.append(
            Athlete(
                id=p["name"].lower().replace(" ", "_"),
                display_name=p["name"],
                recovery_source="intervals",
                plan_source="intervals",
                intervals_athlete_id=p["id"],
            )
        )
    return roster


def _load_intervals(db: Database, athlete: Athlete) -> None:
    d = FIXTURES / "intervals"
    aid, icu_id = athlete.id, athlete.intervals_athlete_id
    wellness = json.loads((d / f"wellness_{icu_id}.json").read_text())
    db.upsert("intervals_wellness", [icu.parse_wellness(aid, w) for w in wellness])
    acts = json.loads((d / f"activities_{icu_id}.json").read_text())
    db.upsert("intervals_activity", [icu.parse_activity(aid, a) for a in acts])
    msgs = json.loads((d / f"messages_{icu_id}.json").read_text())
    rows = [icu.parse_message(aid, icu_id, m, m["activity_id"]) for m in msgs]
    db.upsert("intervals_message", rows)
    health = json.loads((d / f"health_{icu_id}.json").read_text())
    db.upsert("intervals_health", [icu.parse_health(aid, e) for e in health])
    evs = json.loads((d / f"events_{icu_id}.json").read_text())
    events = [icu.parse_event(e) for e in evs if not e.get("for_week")]
    now = datetime(2026, 11, 29, 6, tzinfo=UTC)
    span = (date(2026, 11, 24), date(2026, 12, 13))
    tp.store_events(db, aid, icu.SOURCE, events, span, now, FIXTURE_AS_OF, trust_empty=True)
    races = json.loads((d / f"races_{icu_id}.json").read_text())
    races += [e for e in evs if str(e.get("category")).startswith("RACE_")]
    db.upsert("intervals_race", [icu.parse_race(aid, e) for e in races])
    workouts = evs + json.loads((d / f"plan_{icu_id}.json").read_text())
    future = json.loads((d / f"projection_{icu_id}.json").read_text())
    end = date.fromisoformat(future[-1]["id"])
    db.upsert(
        "intervals_projection",
        icu.parse_projection(aid, FIXTURE_AS_OF, end, future, workouts),
    )
    power = json.loads((d / f"power_{icu_id}.json").read_text())["list"]
    periods = icu.power_periods(FIXTURE_AS_OF)
    by_id = {icu.curve_id(lo, hi): name for name, (lo, hi) in periods.items()}
    for c in power:
        name = by_id[c["id"]]
        points, models = icu.parse_power_curve(aid, name, *periods[name], FIXTURE_AS_OF, c)
        db.upsert("intervals_power_curve", points)
        db.upsert("intervals_power_model", models)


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
    for athlete in fixture_roster():
        if athlete.intervals_athlete_id:
            _load_intervals(db, athlete)
    _fixture_ratings(db)
    _fixture_gear(db)
    return db


FIXTURE_GEAR = [  # the Gear tab as the team would fill it in (synthetic)
    ["Item", "Type", "Athlete", "Bike", "Ride name", "Short name", "Since", "Until"]
    + ["Last service", "Start km", "Service km", "Service days", "Serial"],
    ["Tarmac", "bike", "Rider B", "", "Tarmac SL8", "", "2025-03-01", ""]
    + ["2025-12-01", "", "", "365", "WSBC-0001"],
    ["Chain #1", "chain", "Rider B", "Tarmac", "", "", "2025-03-01", "2026-08-01"]
    + ["", "", "3000", "", ""],
    ["Chain #2", "chain", "Rider B", "Tarmac", "", "", "2026-08-01", ""] + ["", "", "2500", "", ""],
    ["Alpinist CLX", "wheels", "Rider B", "Tarmac", "", "", "2025-03-01", ""] + [""] * 5,
    ["GP5000 S TR", "tyres", "Rider B", "Tarmac", "", "", "2026-06-01", ""]
    + ["", "800", "5000", "", ""],
    ["Venge", "bike", "Rider A", "", "Venge Pro", "", "2024-05-01", ""]
    + ["2026-10-01", "", "", "365", ""],
    ["Chain", "chain", "Rider A", "Venge", "", "", "2026-09-15", ""] + ["", "", "3000", "", ""],
    ["Training wheels", "wheels", "Rider A", "Venge", "", "alu", "2024-05-01", ""] + [""] * 5,
    ["Race wheels", "wheels", "Rider A", "Venge", "", "60mm", "2026-04-01", ""] + [""] * 5,
    ["Lactate Pro 2 #1", "lactate meter", "team", "", "", "", "2026-03-01", ""]
    + ["", "", "", "180", "LP2-1043"],
    ["CORE sensor #3", "core sensor", "team", "", "", "", "2026-09-01", ""] + [""] * 4 + ["C-3"],
]


def _fixture_gear(db: Database) -> None:
    """The register above, and every synthetic ride on the athlete's bike."""
    from readiness.model.gear import parse_register, store_register

    items, problems = parse_register(FIXTURE_GEAR, fixture_roster())
    assert not problems, problems
    at = datetime.combine(FIXTURE_AS_OF, time(6), UTC)
    store_register(db, items, at)
    bikes = {"rider_b": ("b-tarmac", "Tarmac SL8"), "rider_a": ("b-venge", "Venge Pro")}
    db.upsert(
        "intervals_bike",
        [{"athlete_id": a, "gear_id": g, "name": n} for a, (g, n) in bikes.items()],
    )
    rides = []
    for r in db.query("SELECT * FROM intervals_activity WHERE moving_min > 0"):
        if r["athlete_id"] not in bikes or "Ride" not in (r["sport"] or ""):
            continue
        hours = r["moving_min"] / 60
        rides.append(
            {
                "athlete_id": r["athlete_id"],
                "activity_id": r["activity_id"],
                "date": r["date"],
                "sport": r["sport"],
                "indoor": r["sport"] == "VirtualRide",
                "gear_id": bikes[r["athlete_id"]][0],
                "distance_km": round(hours * 31, 1),
                "moving_h": hours,
            }
        )
    db.upsert("gear_ride", rides)


FIXTURE_RATINGS = [  # (athlete, week, rating, note)
    ("me", date(2026, 11, 2), "green", None),
    ("me", date(2026, 11, 9), "green", "Good block, sleep consistent."),
    ("me", date(2026, 11, 16), "amber", "HRV drifting down. Keep an eye on it."),
    ("rider_b", date(2026, 11, 16), "amber", "Fatigue building."),
    ("rider_b", date(2026, 11, 23), "red", "Form deep in high risk. Call on Monday."),
    ("rider_c", date(2026, 11, 23), "amber", "Knee: physio Wednesday."),
]


def _fixture_ratings(db: Database) -> None:
    for athlete_id, week, rating, note in FIXTURE_RATINGS:
        at = datetime.combine(week, time(18), UTC) + timedelta(days=4)  # Friday evening
        set_rating(db, athlete_id, week, rating, note, at)
