"""Phase 7: coached athletes through intervals.icu, training load, team view."""

import json
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
import yaml
from fake_intervals import FakeIntervals

from readiness.app.data import load_team
from readiness.app.fixtures import FIXTURE_AS_OF, FIXTURES, fixture_database, fixture_roster
from readiness.config import Athlete, Settings, load_rules
from readiness.jobs.morning import MorningJob
from readiness.model.load import form_zone, load_summary
from readiness.model.rules import Status
from readiness.sources import trainingpeaks as tp
from readiness.sources.base import Intensity
from readiness.sources.intervals import (
    IntervalsApi,
    IntervalsIngest,
    IntervalsRecoverySource,
    parse_event,
    parse_wellness,
)
from readiness.storage.db import Database

TZ = ZoneInfo("Europe/Brussels")
RIDER = "i900002"


def fixture_json(name):
    return json.loads((FIXTURES / "intervals" / name).read_text())


@pytest.fixture
def icu():
    f = FakeIntervals()
    for p in fixture_json("profiles.json"):
        f.add_athlete(p["id"], p["name"])
        f.wellness[p["id"]] = fixture_json(f"wellness_{p['id']}.json")
        f.activities[p["id"]] = fixture_json(f"activities_{p['id']}.json")
        for ev in fixture_json(f"events_{p['id']}.json") + fixture_json(f"health_{p['id']}.json"):
            f.calendars[p["id"]][ev["id"]] = ev
        for m in fixture_json(f"messages_{p['id']}.json"):
            f.messages.setdefault(m["activity_id"], []).append(m)
        f.power[p["id"]] = fixture_json(f"power_{p['id']}.json")["list"]
    return f


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def ingest(icu, db, clock, icu_id=RIDER, athlete="rider_b"):
    api = IntervalsApi(
        icu.key, httpx.Client(transport=httpx.MockTransport(icu.handler)), sleep=lambda s: None
    )
    return IntervalsIngest(db, api, athlete, icu_id, TZ, now=clock)


# --- parsing --------------------------------------------------------------------------


def test_parse_wellness_units_and_gaps():
    row = parse_wellness(
        "a",
        {
            "id": "2026-11-29",
            "hrv": 61.5,
            "restingHR": 48,
            "sleepSecs": 27000,
            "ctl": 55.2,
            "atl": 61.0,
        },
    )
    assert row["date"] == date(2026, 11, 29)
    assert row["sleep_min"] == 450 and row["resting_hr_bpm"] == 48.0
    assert row["ctl"] == 55.2 and row["readiness"] is None


@pytest.mark.parametrize(
    ("ev", "expected"),
    [
        ({"name": "Club race", "category": "RACE_B"}, Intensity.HARD),
        ({"name": "VO2 max 5x4'", "description": "- 5x 4m 115% 4m 55%"}, Intensity.HARD),
        ({"name": "Sweet spot 3x15'", "description": "- 3x 15m 90% 5m 60%"}, Intensity.MODERATE),
        ({"name": "Endurance", "description": "- 2h Z2"}, Intensity.EASY),
        ({"name": "Something", "icu_intensity": 92}, Intensity.HARD),  # only IF to go on
        ({"name": "Something", "icu_intensity": 70}, Intensity.EASY),
        ({"name": "Something"}, Intensity.UNKNOWN),
    ],
)
def test_event_intensity(ev, expected):
    full = {"id": 1, "start_date_local": "2026-11-29T00:00:00", "category": "WORKOUT", **ev}
    assert parse_event(full).intensity_est is expected


def test_event_fields_and_heat_tag():
    e = parse_event(
        {
            "id": 7,
            "start_date_local": "2026-12-02T00:00:00",
            "category": "WORKOUT",
            "type": "Ride",
            "name": "Heat session",
            "moving_time": 3600,
            "icu_training_load": 45,
        }
    )
    assert (e.uid, e.date, e.duration_min, e.planned_tss, e.sport) == (
        "icu-7",
        date(2026, 12, 2),
        60,
        45.0,
        "Ride",
    )
    assert e.tags == ["heat"]


# --- ingest ---------------------------------------------------------------------------


def test_wellness_backfill_then_overlap(icu):
    db, clock = Database(), Clock(datetime(2026, 11, 29, 6, tzinfo=UTC))
    ing = ingest(icu, db, clock)
    assert ing.sync_wellness(backfill_days=30) == 31
    icu.calls.clear()
    clock.t += timedelta(days=1)
    ing.sync_wellness()  # second run: last 7 days only
    assert db.count("intervals_wellness") == 32
    days = IntervalsRecoverySource(db).fetch("rider_b", date(2026, 11, 1), date(2026, 11, 30))
    assert all(d.scored for d in days)


def test_pending_day_is_not_scored(icu):
    db = Database()
    ingest(
        icu, db, Clock(datetime(2026, 11, 30, 6, tzinfo=UTC)), "i900001", "rider_a"
    ).sync_wellness(backfill_days=3)
    days = IntervalsRecoverySource(db).fetch("rider_a", date(2026, 11, 27), date(2026, 11, 30))
    assert [d.scored for d in days] == [True, True, True, False]


def test_plan_sync_adds_moves_removes_and_skips_week_notes(icu):
    db, clock = Database(), Clock(datetime(2026, 11, 29, 6, tzinfo=UTC))
    ing = ingest(icu, db, clock)
    res = ing.sync_plan()
    titles = {r["title"] for r in db.query("SELECT title FROM planned_session")}
    assert "Week focus: base" not in titles and "Club race" in titles
    assert len(res.added) == res.seen
    cal = icu.calendars[RIDER]
    gone = next(e for e in cal.values() if e["name"] == "Threshold 2x20'")
    del cal[gone["id"]]
    moved = next(e for e in cal.values() if e["name"] == "Openers")
    moved["start_date_local"] = "2026-12-06T00:00:00"
    res = ing.sync_plan()
    assert res.removed == [f"icu-{gone['id']}"] and res.moved == [f"icu-{moved['id']}"]


def test_plan_sync_never_touches_trainingpeaks_sessions(icu, fixtures):
    db, now = Database(), datetime(2026, 11, 29, 6, tzinfo=UTC)
    tp.store_feed(
        db,
        "rider_b",
        (fixtures / "trainingpeaks" / "feed_2026-11-30.ics").read_bytes(),
        TZ,
        now=now,
    )
    before = db.count("planned_session")
    icu.calendars[RIDER].clear()  # empty intervals.icu calendar: trusted, removes only its own
    ingest(icu, db, Clock(now)).sync_plan()
    active = db.query("SELECT count(*) AS n FROM planned_session WHERE removed_at IS NULL")
    assert active[0]["n"] == before


def test_activity_sync_drops_deleted_activities(icu):
    db, clock = Database(), Clock(datetime(2026, 11, 29, 20, tzinfo=UTC))
    ing = ingest(icu, db, clock)
    n = ing.sync_activities(backfill_days=10)
    assert db.count("intervals_activity") == n > 0
    icu.activities[RIDER].pop()  # the latest one, inside the overlap window
    ing.sync_activities()
    assert db.count("intervals_activity") == n - 1


# --- load -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pct", "zone"),
    [
        (25, "transition"),
        (10, "fresh"),
        (0, "grey zone"),
        (-20, "optimal"),
        (-31, "high risk"),
        (None, None),
    ],
)
def test_form_zones(pct, zone):
    assert form_zone(pct) == zone


@pytest.fixture(scope="module")
def fdb():
    return fixture_database()


def test_load_summary_overreached_rider(fdb):
    s = load_summary(fdb, "rider_b", FIXTURE_AS_OF)
    assert s.fatigue > s.fitness and s.zone == "high risk"
    assert s.hours_7d > s.hours_weekly_avg
    assert len(s.days) == 56


def test_load_summary_new_athlete_has_no_fake_history(fdb):
    s = load_summary(fdb, "rider_c", FIXTURE_AS_OF)
    week_avg_if_zero_filled = sum(d.hours for d in s.days[-35:-7]) / 4
    assert s.hours_weekly_avg is not None and s.hours_weekly_avg > week_avg_if_zero_filled


def test_no_load_without_intervals(fdb):
    s = load_summary(fdb, "me", FIXTURE_AS_OF)
    assert not s.available and s.fitness is None and s.form is None


# --- team -------------------------------------------------------------------------------


def test_team_sorted_by_urgency(fdb, repo):
    rows = load_team(
        fdb, fixture_roster(), load_rules(repo / "config" / "rules.yaml"), FIXTURE_AS_OF
    )
    assert [r.today.status for r in rows] == [
        Status.TALK_TO_COACH,
        Status.TALK_TO_COACH,
        Status.INSUFFICIENT,
        Status.GO,
    ]
    b = next(r for r in rows if r.athlete.id == "rider_b")
    assert any("HRV" in f for f in b.flags) and b.sessions_today
    assert len(b.history) == 28 and b.history[-1] == (FIXTURE_AS_OF, "talk to coach")


# --- morning job ----------------------------------------------------------------------


def test_morning_job_for_coached_athlete_waits_for_hrv(icu, tmp_path, repo):
    a = Athlete(
        id="rider_a",
        display_name="Rider A",
        recovery_source="intervals",
        plan_source="intervals",
        intervals_athlete_id="i900001",
    )
    settings = Settings(
        data_dir=tmp_path,
        intervals_api_key=icu.key,
        morning_poll_minutes=10,
        morning_wait_minutes=60,
    )
    t = [datetime(2026, 11, 30, 6, tzinfo=UTC)]
    pending = next(w for w in icu.wellness["i900001"] if w["id"] == "2026-11-30")

    def sleep(s):
        t[0] += timedelta(seconds=s)
        if t[0] >= datetime(2026, 11, 30, 6, 30, tzinfo=UTC):  # watch syncs after 30 min
            pending.update(hrv=70.0, restingHR=50, sleepSecs=27000)

    db = Database()
    job = MorningJob(
        settings,
        load_rules(repo / "config" / "rules.yaml"),
        db,
        httpx.Client(transport=httpx.MockTransport(icu.handler)),
        now=lambda: t[0],
        sleep=sleep,
    )
    run = job.run_athlete(a)
    assert run.ok, run.errors
    assert run.waited_min == 30 and run.status != "insufficient data"
    assert db.count("planned_session") > 0 and db.count("intervals_activity") > 0
    assert any(path.endswith("/power-curves.json") for _, path in icu.calls)
    assert db.count("intervals_projection") > 0  # the season sync ran
    assert icu.calendars["i900001"] and not any(
        e.get("category") == "NOTE" for e in icu.calendars["i900001"].values()
    )  # notifier none


# --- athletes command -----------------------------------------------------------------


def test_athletes_add_writes_only_missing(icu, tmp_path, monkeypatch):
    from readiness import cli

    real_client = httpx.Client
    monkeypatch.setattr(
        cli.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(icu.handler))
    )
    path = tmp_path / "athletes.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "athletes": [
                    {"id": "me", "display_name": "Me", "intervals_athlete_id": "i999"},
                    {"id": "rider_a", "display_name": "Rider A", "intervals_athlete_id": "i900001"},
                ]
            }
        )
    )
    monkeypatch.setenv("READINESS_ATHLETES_FILE", str(path))
    monkeypatch.setenv("READINESS_INTERVALS_API_KEY", icu.key)
    assert cli.main(["athletes"]) == 0
    assert len(yaml.safe_load(path.read_text())["athletes"]) == 2  # listing changes nothing
    assert cli.main(["athletes", "--add"]) == 0
    added = yaml.safe_load(path.read_text())["athletes"][2:]
    assert [(a["id"], a["intervals_athlete_id"], a["notifier"]) for a in added] == [
        ("rider_b", "i900002", "none"),
        ("rider_c", "i900003", "none"),
    ]
    assert cli.main(["athletes", "--add"]) == 0
    assert len(yaml.safe_load(path.read_text())["athletes"]) == 4  # nothing twice
