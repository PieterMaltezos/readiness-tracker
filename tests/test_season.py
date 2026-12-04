"""Phase 11: season calendar and race readiness."""

import json
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from fake_intervals import FakeIntervals
from pydantic import ValidationError

from readiness.app.data import load, load_team
from readiness.app.fixtures import FIXTURE_AS_OF, FIXTURES, fixture_database, fixture_roster
from readiness.config import RaceRules, load_rules
from readiness.model.season import season
from readiness.sources.intervals import (
    IntervalsApi,
    IntervalsIngest,
    parse_projection,
    parse_race,
)
from readiness.storage.db import Database

TZ = ZoneInfo("Europe/Brussels")
AT = datetime(2026, 11, 29, 5, tzinfo=UTC)  # 06:00 local on the fixture day


def fx(name):
    return json.loads((FIXTURES / "intervals" / name).read_text())


@pytest.fixture
def icu():
    f = FakeIntervals()
    for p in fx("profiles.json"):
        aid = p["id"]
        f.add_athlete(aid, p["name"])
        past = [w for w in fx(f"wellness_{aid}.json") if w["id"] <= "2026-11-29"]
        f.wellness[aid] = past + fx(f"projection_{aid}.json")
        for ev in fx(f"events_{aid}.json") + fx(f"races_{aid}.json") + fx(f"plan_{aid}.json"):
            f.calendars[aid][ev["id"]] = ev
    return f


def ingest(icu, db, at=AT, icu_id="i900002", athlete="rider_b"):
    api = IntervalsApi(
        icu.key, httpx.Client(transport=httpx.MockTransport(icu.handler)), sleep=lambda s: None
    )
    return IntervalsIngest(db, api, athlete, icu_id, TZ, now=lambda: at)


@pytest.fixture(scope="module")
def fdb():
    return fixture_database("me")


def view(db, athlete, as_of=FIXTURE_AS_OF, rules=None):
    return season(db, athlete, as_of, rules or RaceRules())


# --- parsing -----------------------------------------------------------------------------


def test_parse_race():
    r = parse_race(
        "a",
        {"id": 5, "category": "RACE_A", "start_date_local": "2027-01-24T00:00:00", "name": ""},
    )
    assert (r["priority"], r["date"], r["name"]) == ("A", date(2027, 1, 24), None)


def test_parse_projection_sums_workouts_only():
    today, end = date(2026, 12, 1), date(2026, 12, 3)
    wellness = [{"id": f"2026-12-0{i}", "ctl": 50.0 + i, "atl": 40.0} for i in range(1, 6)]
    workouts = [
        {"category": "WORKOUT", "start_date_local": "2026-12-02T00:00:00", "icu_training_load": 60},
        {"category": "WORKOUT", "start_date_local": "2026-12-02T18:00:00", "icu_training_load": 30},
        {"category": "WORKOUT", "start_date_local": "2026-12-03", "for_week": True},
        {"category": "RACE_B", "start_date_local": "2026-12-03", "icu_training_load": 200},
        {"category": "WORKOUT", "start_date_local": "2026-12-03", "icu_training_load": None},
    ]
    rows = parse_projection("a", today, end, wellness, workouts)
    assert [(r["date"].day, r["planned_load"]) for r in rows] == [(1, 0.0), (2, 90.0), (3, 0.0)]
    assert {r["fetched_on"] for r in rows} == {today}


# --- sync --------------------------------------------------------------------------------


def test_sync_season_reads_races_plan_and_projection(icu):
    db = Database()
    races, days = ingest(icu, db).sync_season()
    assert races == 3  # club race, cyclocross, spring classic
    last = date(2027, 3, 14)
    assert days == (last - date(2026, 11, 29)).days + 1
    got = db.query("SELECT priority, date FROM intervals_race ORDER BY date")
    assert [(r["priority"], r["date"]) for r in got] == [
        ("B", date(2026, 12, 6)),
        ("C", date(2026, 12, 19)),
        ("A", last),
    ]
    plan_end = db.query("SELECT max(date) AS d FROM intervals_projection WHERE planned_load > 0")[
        0
    ]["d"]
    assert plan_end == date(2026, 12, 20)


def test_sync_season_replaces_and_is_idempotent(icu):
    db = Database()
    ingest(icu, db).sync_season()
    n = db.count("intervals_projection")
    ingest(icu, db).sync_season()
    assert db.count("intervals_projection") == n and db.count("intervals_race") == 3
    gone = next(e for e in icu.calendars["i900002"].values() if e.get("name") == "Cyclocross")
    del icu.calendars["i900002"][gone["id"]]
    ingest(icu, db, AT + timedelta(days=1)).sync_season()
    assert db.count("intervals_race") == 2
    assert db.query("SELECT min(date) AS d FROM intervals_projection")[0]["d"] == date(2026, 11, 30)


def test_projection_reaches_at_least_8_weeks_without_races(icu):
    db = Database()
    for e in list(icu.calendars["i900003"].values()):
        if e["category"].startswith("RACE_"):
            del icu.calendars["i900003"][e["id"]]
    races, days = ingest(icu, db, icu_id="i900003", athlete="rider_c").sync_season()
    assert races == 0 and days == 57  # today plus 56 days


# --- readiness ---------------------------------------------------------------------------


def test_verdicts_with_fixtures(fdb):
    a = {r.race.title: r for r in view(fdb, "rider_a").races}
    assert a["Autumn criterium"].verdict == "done" and not a["Autumn criterium"].projected
    assert a["Winter road race"].verdict == "on track"
    opener = a["Season opener"]
    assert opener.verdict == "on track" and opener.zone == "fresh" and opener.projected
    assert opener.days_to_go == 56
    b = {r.race.title: r for r in view(fdb, "rider_b").races}
    assert b["Club race"].verdict == "too tired"
    assert b["Cyclocross"].verdict == "too tired" and b["Cyclocross"].zone == "high risk"
    assert b["Spring classic"].verdict == "not planned yet"


def test_race_morning_is_the_day_before(fdb):
    r = next(x for x in view(fdb, "rider_a").races if x.race.title == "Season opener")
    row = fdb.query(
        "SELECT ctl, atl FROM intervals_projection WHERE athlete_id = 'rider_a' AND date = ?",
        [date(2027, 1, 23)],
    )[0]
    assert (r.fitness, r.fatigue) == (row["ctl"], row["atl"])


def test_targets_come_from_rules(fdb):
    strict = RaceRules(form_pct={"A": (15, 25), "B": (-10, 20), "C": (-30, 20)})
    opener = next(x for x in view(fdb, "rider_a", rules=strict).races if x.race.priority == "A")
    assert opener.verdict == "too tired"
    loose = RaceRules(form_pct={"A": (-60, 0), "B": (-10, 20), "C": (-30, 20)})
    opener = next(x for x in view(fdb, "rider_a", rules=loose).races if x.race.priority == "A")
    assert opener.verdict == "too fresh"


@pytest.mark.parametrize(
    "form_pct",
    [{"A": (5, 20), "B": (0, 1)}, {"A": (20, 5), "B": (0, 1), "C": (0, 1)}],
)
def test_bad_race_rules_are_refused(form_pct):
    with pytest.raises(ValidationError):
        RaceRules(form_pct=form_pct)


def test_rules_file_has_race_targets(repo):
    rules = load_rules(repo / "config" / "rules.yaml")
    assert rules.races.form_pct["A"] == (5, 20) and rules.races.plan_gap_days == 3


def test_plan_gap(fdb):
    # with no gap allowed the club race (no workout the day before) is still planned
    # because the plan reaches past it; a race beyond the plan is not
    v = view(fdb, "rider_b", rules=RaceRules(plan_gap_days=0))
    by = {r.race.title: r for r in v.races}
    assert by["Club race"].planned and not by["Spring classic"].planned


def test_view_lists_and_staleness(fdb):
    v = view(fdb, "rider_a")
    assert [r.race.title for r in v.upcoming][0] == "Club race"
    assert v.next_a_race.race.title == "Season opener"
    assert [r.race.title for r in v.past] == ["Autumn criterium"]
    assert v.days[0].date == FIXTURE_AS_OF - timedelta(days=42) and not v.days[0].projected
    assert v.days[-1].projected and v.plan_end == date(2027, 1, 23)
    assert not v.stale()
    assert view(fdb, "rider_a", FIXTURE_AS_OF + timedelta(days=3)).stale()
    assert not view(fdb, "me").available


def test_season_never_changes_the_status(fdb, repo):
    rules = load_rules(repo / "config" / "rules.yaml")
    rider = next(a for a in fixture_roster() if a.id == "rider_b")
    db = fixture_database("me")
    before = load(db, rider, rules, FIXTURE_AS_OF).today.status
    db.con.execute("DELETE FROM intervals_race")
    db.con.execute("DELETE FROM intervals_projection")
    after = load(db, rider, rules, FIXTURE_AS_OF)
    assert after.today.status is before and not after.season.available


def test_team_rows_carry_the_next_race(fdb, repo):
    rules = load_rules(repo / "config" / "rules.yaml")
    rows = {r.athlete.id: r for r in load_team(fdb, fixture_roster(), rules, FIXTURE_AS_OF)}
    assert rows["rider_a"].season.next_race.race.title == "Club race"
    assert rows["me"].season.next_race is None
