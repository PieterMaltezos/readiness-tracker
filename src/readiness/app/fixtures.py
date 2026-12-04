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
    _fixture_fatigue(db, aid, acts, power)


def _synthetic_watts(a: dict, season: dict[int, float], seed: int) -> list[float]:
    """A long ride as a 1 s power stream: steady riding with the work of the ride,
    then hard efforts in the last third, a little below the rider's fresh bests
    (more so the later they come)."""
    import random

    rnd = random.Random(seed)
    n = int(a["moving_time"])
    efforts = [(1200, 0.93), (300, 0.9), (60, 0.88), (15, 0.85)]
    hard = [(s, season[s] * f * rnd.uniform(0.94, 1.0)) for s, f in efforts if s in season]
    extra = sum(s * w for s, w in hard)
    base = max(80.0, (a["icu_joules"] - extra) / max(n - sum(s for s, _ in hard), 1))
    w = [base * rnd.uniform(0.85, 1.15) for _ in range(n)]
    at = int(n * rnd.uniform(0.7, 0.8))
    for secs, watts in hard:
        if at + secs >= n:
            break
        w[at : at + secs] = [watts] * secs
        at += secs + 600
    return w


def _fixture_fatigue(db: Database, aid: str, acts: list[dict], power: list[dict]) -> None:
    from readiness.config import FatigueRules

    after_kj = FatigueRules().after_kj
    season = next((c for c in power if c["id"].endswith(FIXTURE_AS_OF.isoformat())), None)
    if season is None:
        return
    fresh = dict(zip(season["secs"], season["watts"], strict=False))
    now = datetime(2026, 11, 29, 6, tzinfo=UTC)
    for i, a in enumerate(acts):
        if "Ride" not in (a.get("type") or "") or (a.get("icu_joules") or 0) < after_kj[0] * 1000:
            continue
        day = date.fromisoformat(a["start_date_local"][:10])
        if day > FIXTURE_AS_OF:
            continue
        watts = _synthetic_watts(a, fresh, seed=i)
        icu.store_fatigue(db, aid, str(a["id"]), day, watts, after_kj, now)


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
    _fixture_weather(db)
    _fixture_equipment(db)
    return db


def _fixture_equipment(db: Database) -> None:
    """Rider B has three set-ups and a few incidents; the others have none."""
    from readiness.model.equipment import Incident, Setup, add_incident, save_setup

    now = datetime(2026, 11, 29, 6, tzinfo=UTC)
    for s in (
        Setup(
            "rider_b",
            0,
            "Race wheels",
            "dry",
            28,
            28,
            7.4,
            hookless=True,
            baseline_front_psi=61,
            baseline_rear_psi=64,
        ),
        Setup("rider_b", 0, "Winter bike", "wet", 30, 30, 8.6, notes="mudguards"),
        Setup("rider_b", 0, "Cross bike", "rough", 33, 33, 8.2),
    ):
        save_setup(db, s, now)
    for d, kind, where, setup, notes in (
        (date(2026, 11, 26), "puncture", "rear", "Winter bike", "flint, sealant did not hold"),
        (date(2026, 11, 8), "puncture", "front", "Race wheels", ""),
        (date(2026, 10, 2), "crash", "–", "Race wheels", "wet corner, no injury"),
    ):
        add_incident(db, Incident("rider_b", 0, d, kind, where, setup, notes), FIXTURE_AS_OF, now)


FIXTURE_HOME = ("51.0,3.7", "Gent, Belgium")  # synthetic places, made-up weather
FIXTURE_RACE_PLACES = {
    "Club race": ("50.8,3.3", "Kortrijk, Belgium"),
    "Cyclocross": ("51.2,4.4", "Antwerpen, Belgium"),
}


def _fixture_weather(db: Database) -> None:
    """Riders A to C train from the same town (you have no home set, to show the
    hint); their club race has its own place. Hourly weather from 20 Nov to 14 Dec:
    a cold front with rain on the fixture day, a windy race day, then dry and mild."""
    import math
    import random

    links = []
    for a in fixture_roster():
        if a.id == "me":
            continue
        links.append({"athlete_id": a.id, "kind": "home", "ref": "", **_place(*FIXTURE_HOME)})
    for r in db.query("SELECT athlete_id, event_id, name FROM intervals_race"):
        if r["name"] in FIXTURE_RACE_PLACES:
            place = _place(*FIXTURE_RACE_PLACES[r["name"]])
            links.append(
                {"athlete_id": r["athlete_id"], "kind": "race", "ref": str(r["event_id"]), **place}
            )
    db.upsert("weather_link", links)
    now = datetime(2026, 11, 29, 6, tzinfo=UTC)
    rows = []
    keys = [FIXTURE_HOME[0]] + [k for k, _ in FIXTURE_RACE_PLACES.values()][:1]
    for n, key in enumerate(keys):
        rnd = random.Random(n)
        t = datetime(2026, 11, 20, tzinfo=UTC)
        while t < datetime(2026, 12, 15, tzinfo=UTC):
            day = (t.date() - FIXTURE_AS_OF).days
            temp = 7 + 4 * math.sin((t.hour - 9) / 24 * 2 * math.pi) + 0.3 * day
            rain = day == 0 and 8 <= t.hour <= 15
            windy = day == 7
            wind = (38 if windy else 15) + rnd.uniform(-4, 4)
            rows.append(
                {
                    "place_key": key,
                    "time": t,
                    "temp_c": round(temp, 1),
                    "feels_c": round(temp - (5 if windy or rain else 2), 1),
                    "humidity": 90.0 if rain else 75.0,
                    "precip_mm": 0.6 if rain else 0.0,
                    "precip_pct": 85.0 if rain else 10.0,
                    "code": 63 if rain else 3 if day % 3 else 1,
                    "wind_kmh": round(wind, 1),
                    "gust_kmh": round(wind * 1.7, 1),
                    "wind_dir": 240.0,
                    "aqi": 25.0 + 10 * (day % 4),
                    "pm2_5": 8.0,
                    "fetched_at": now,
                }
            )
            t += timedelta(hours=1)
    db.upsert("weather_hour", rows)


def _place(key: str, label: str) -> dict:
    return {"place_key": key, "label": label}


def _rem(rid, name, distance=None, used=None, days=None, days_used=None, snooze=None):
    return {
        "id": rid,
        "name": name,
        "distance": distance,
        "distance_used": used,
        "days": days,
        "days_used": days_used,
        "snoozed_until": snooze,
    }


FIXTURE_GEAR = {  # gear.json per athlete, as intervals.icu returns it (synthetic)
    "rider_b": [
        {
            "id": "b-tarmac",
            "type": "Bike",
            "name": "Tarmac SL8",
            "distance": 9_850_000,
            "time": 1_180_000,
            "activities": 310,
            "purchased": "2025-03-01T00:00:00",
            "component_ids": ["c1", "c2", "c3"],
            "reminders": [_rem(1, "Service", days=365, days_used=363)],
        },
        {
            "id": "c1",
            "type": "Chain",
            "name": "KMC X12 #2",
            "component": True,
            "distance": 3_850_000,
            "time": 460_000,
            "activities": 70,
            "purchased": "2026-08-01T00:00:00",
            "reminders": [_rem(2, "Replace", distance=2_500_000, used=3_850_000)],
        },
        {
            "id": "c2",
            "type": "Wheelset",
            "name": "Alpinist CLX",
            "component": True,
            "distance": 9_850_000,
            "activities": 310,
            "purchased": "2025-03-01T00:00:00",
        },
        {
            "id": "c3",
            "type": "Tyre",
            "name": "GP5000 S TR",
            "component": True,
            "distance": 4_650_000,
            "activities": 80,
            "purchased": "2026-06-01T00:00:00",
            "reminders": [_rem(3, "Replace", distance=5_000_000, used=4_650_000)],
        },
        {
            "id": "c0",
            "type": "Chain",
            "name": "KMC X12 #1",
            "component": True,
            "distance": 3_100_000,
            "retired": "2026-08-01T00:00:00",
        },
    ],
    "rider_a": [
        {
            "id": "b-venge",
            "type": "Bike",
            "name": "Venge Pro",
            "distance": 33_320_000,
            "activities": 1200,
            "purchased": "2024-05-01T00:00:00",
            "component_ids": ["v1", "v2", "v3"],
            "reminders": [_rem(4, "Service", days=365, days_used=59)],
        },
        {
            "id": "v1",
            "type": "Chain",
            "name": "Chain",
            "component": True,
            "distance": 2_635_000,
            "activities": 49,
            "purchased": "2026-09-15T00:00:00",
            "reminders": [_rem(5, "Replace", distance=3_000_000, used=2_635_000)],
        },
        {
            "id": "v2",
            "type": "Wheelset",
            "name": "Training wheels",
            "component": True,
            "distance": 20_000_000,
        },
        {
            "id": "v3",
            "type": "Wheelset",
            "name": "Race wheels 60mm",
            "component": True,
            "distance": 4_000_000,
        },
    ],
    "me": [
        {
            "id": "t1",
            "type": "Equipment",
            "name": "Lactate Pro 2 #1",
            "purchased": "2026-03-01T00:00:00",
            "reminders": [_rem(6, "Calibrate", days=180, days_used=273)],
        },
        {
            "id": "t2",
            "type": "Equipment",
            "name": "CORE sensor #3",
            "purchased": "2026-09-01T00:00:00",
        },
        {
            "id": "t3",
            "type": "PowerMeter",
            "name": "Spare Assioma",
            "reminders": [_rem(7, "Battery", days=90, days_used=95, snooze="2026-12-10")],
        },
    ],
}
FIXTURE_TEAM_GEAR_ATHLETE = "me"


def _fixture_gear(db: Database) -> None:
    """The gear lists above, and every synthetic ride on the athlete's bike."""
    gear, reminders = [], []
    for aid, items in FIXTURE_GEAR.items():
        for x in items:
            gear.append(icu.parse_gear(aid, x))
            reminders += [icu.parse_gear_reminder(aid, x["id"], r) for r in x.get("reminders", [])]
    db.upsert("intervals_gear", gear)
    db.upsert("intervals_gear_reminder", reminders)
    bikes = {"rider_b": "b-tarmac", "rider_a": "b-venge"}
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
                "gear_id": bikes[r["athlete_id"]],
                "distance_km": round(hours * 31, 1),
                "moving_h": hours,
            }
        )
    # rider B also rode a gravel bike that is not on their Gear page
    rides += [
        {
            "athlete_id": "rider_b",
            "activity_id": f"gx{i}",
            "date": FIXTURE_AS_OF - timedelta(i),
            "sport": "GravelRide",
            "indoor": False,
            "gear_id": "b-gravel",
            "distance_km": 60.0,
            "moving_h": 2.5,
        }
        for i in (3, 10, 17)
    ]
    db.upsert(
        "intervals_bike", [{"athlete_id": "rider_b", "gear_id": "b-gravel", "name": "Gravel"}]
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
