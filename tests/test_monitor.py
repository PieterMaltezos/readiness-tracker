"""Phase 8: athlete comments, sick and injured log, energy balance."""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from fake_intervals import FakeIntervals

from readiness.app.data import load, load_team
from readiness.app.fixtures import FIXTURE_AS_OF, fixture_database, fixture_roster
from readiness.config import load_rules
from readiness.model.monitor import FEEL, SessionFeel, comments, energy, health_cases
from readiness.sources.intervals import (
    IntervalsApi,
    IntervalsIngest,
    parse_activity,
    parse_health,
    parse_message,
)
from readiness.storage.db import Database

TZ = ZoneInfo("Europe/Brussels")


# --- parsing --------------------------------------------------------------------------


def test_health_end_date_is_exclusive_in_intervals():
    one_day = parse_health(
        "a",
        {
            "id": 1,
            "category": "SICK",
            "start_date_local": "2026-11-06T00:00:00",
            "end_date_local": "2026-11-07T00:00:00",
        },
    )
    assert one_day["start_date"] == one_day["end_date"] == date(2026, 11, 6)
    open_ended = parse_health(
        "a", {"id": 2, "category": "INJURED", "start_date_local": "2026-11-06T00:00:00"}
    )
    assert open_ended["end_date"] is None


def test_messages_mark_author_and_skip_deleted():
    m = {
        "id": 5,
        "activity_id": "a1",
        "created": "2026-11-29T12:00:00Z",
        "name": "Coach",
        "athlete_id": "i999",
        "content": " Keep it easy ",
    }
    row = parse_message("rider", "i900002", m)
    assert row["by_athlete"] is False and row["content"] == "Keep it easy"
    assert parse_message("rider", "i900002", {**m, "deleted": True}) is None
    assert parse_message("rider", "i900002", {**m, "content": "  "}) is None


def test_activity_energy_and_subjective_fields():
    row = parse_activity(
        "a",
        {
            "id": "x",
            "start_date_local": "2026-11-29T09:00:00",
            "icu_joules": 1505187,
            "calories": 1673,
            "carbs_used": 278,
            "feel": 4,
            "icu_rpe": 11,
        },
    )
    assert row["work_kj"] == pytest.approx(1505.187)
    assert (row["kcal"], row["carbs_used_g"], row["feel"]) == (1673.0, 278.0, 4)
    assert row["rpe"] is None  # out of range is dropped, not stored


def test_feel_scale_and_rough_sessions():
    assert FEEL[1] == "strong" and FEEL[5] == "weak"
    assert SessionFeel(date(2026, 1, 1), "x", 4, None).rough
    assert SessionFeel(date(2026, 1, 1), "x", 2, 9).rough
    assert not SessionFeel(date(2026, 1, 1), "x", 3, 6).rough


# --- ingest ---------------------------------------------------------------------------


@pytest.fixture
def icu():
    f = FakeIntervals()
    f.add_athlete("i900002", "Rider B")
    return f


def ingest(icu, db, now):
    api = IntervalsApi(
        icu.key, httpx.Client(transport=httpx.MockTransport(icu.handler)), sleep=lambda s: None
    )
    return IntervalsIngest(db, api, "rider_b", "i900002", TZ, now=lambda: now)


def test_health_sync_replaces_window(icu):
    db, now = Database(), datetime(2026, 11, 29, 6, tzinfo=UTC)
    eid = icu.add(
        "i900002",
        category="SICK",
        start_date_local="2026-11-20T00:00:00",
        end_date_local="2026-11-23T00:00:00",
        name="Cold",
    )
    icu.add("i900002", category="WORKOUT", start_date_local="2026-11-20T00:00:00", name="Z2")
    ing = ingest(icu, db, now)
    assert ing.sync_health() == 1
    del icu.calendars["i900002"][eid]  # athlete deletes the entry
    assert ing.sync_health() == 0 and db.count("intervals_health") == 0


def test_message_sync_backfills_once_then_reads_recent_activities(icu):
    db, now = Database(), datetime(2026, 11, 29, 20, tzinfo=UTC)
    icu.activities["i900002"] = [
        {"id": "old", "start_date_local": "2026-10-01T09:00:00", "moving_time": 3600},
        {"id": "new", "start_date_local": "2026-11-28T09:00:00", "moving_time": 3600},
    ]
    msg = {
        "id": 1,
        "athlete_id": "i900002",
        "name": "Rider B",
        "created": "2026-11-28T12:00:00Z",
        "content": "Heavy legs",
        "activity_id": "new",
    }
    icu.messages = {"new": [msg], "old": [{**msg, "id": 2, "activity_id": "old"}]}
    ing = ingest(icu, db, now)
    ing.sync_activities(backfill_days=90)
    assert ing.sync_messages() == 2  # the first run reaches back 120 days
    assert ("GET", "/api/v1/activity/old/messages") in icu.calls
    icu.calls.clear()
    assert ing.sync_messages() == 1  # after that, the last 14 days only
    assert ("GET", "/api/v1/activity/old/messages") not in icu.calls
    icu.messages["new"] = []  # comment deleted
    ing.sync_messages()
    assert db.count("intervals_message") == 1  # only the old one, kept from the backfill


# --- model ----------------------------------------------------------------------------


@pytest.fixture(scope="module")
def fdb():
    return fixture_database()


def test_unlogged_days_stay_empty_not_zero(fdb):
    e = energy(fdb, "rider_b", FIXTURE_AS_OF)
    unlogged = [d for d in e.days if not d.logged]
    assert unlogged and all(d.eaten_kcal is None and d.carbs_g_per_kg is None for d in unlogged)
    assert e.logged_days_7 < 7
    assert e.avg_eaten_kcal > 1500  # average over logged days only


def test_carbs_per_kg_uses_recent_weight(fdb):
    e = energy(fdb, "rider_a", FIXTURE_AS_OF)
    d = next(d for d in reversed(e.days) if d.carbs_g is not None)
    assert d.carbs_g_per_kg == pytest.approx(d.carbs_g / d.weight_kg)
    assert 60 < d.weight_kg < 76


def test_no_weight_means_no_per_kg(fdb):
    db = Database()
    db.upsert(
        "intervals_wellness",
        [
            {
                "athlete_id": "x",
                "date": date(2026, 11, 28),
                "carbs_g": 400.0,
                "kcal_consumed": 3000.0,
            }
        ],
    )
    e = energy(db, "x", date(2026, 11, 29))
    assert e.yesterday.carbs_g == 400 and e.yesterday.carbs_g_per_kg is None


def test_health_active_and_history(fdb):
    (c,) = health_cases(fdb, "rider_c", FIXTURE_AS_OF)
    assert c.active(FIXTURE_AS_OF) and c.label == "injured" and c.days(FIXTURE_AS_OF) == 3
    (b,) = health_cases(fdb, "rider_b", FIXTURE_AS_OF)
    assert not b.active(FIXTURE_AS_OF) and b.days(FIXTURE_AS_OF) == 5


def test_comments_newest_first_with_coach_replies(fdb):
    cs = comments(fdb, "rider_b", FIXTURE_AS_OF - timedelta(days=6), FIXTURE_AS_OF)
    kinds = {c.kind for c in cs}
    assert kinds == {"wellness", "activity"}
    assert any(not c.by_athlete for c in cs) and any(c.by_athlete for c in cs)
    stamps = [
        c.at if isinstance(c.at, date) and not isinstance(c.at, datetime) else c.at.date()
        for c in cs
    ]
    assert stamps == sorted(stamps, reverse=True)


def test_team_rows_carry_monitoring(fdb, repo):
    rows = {
        r.athlete.id: r
        for r in load_team(
            fdb, fixture_roster(), load_rules(repo / "config" / "rules.yaml"), FIXTURE_AS_OF
        )
    }
    assert [h.label for h in rows["rider_c"].health] == ["injured"]
    assert rows["rider_b"].rough_sessions_7d >= 3 and rows["rider_b"].comments_7d > 0
    assert rows["me"].energy.available is False


def test_athlete_page_data(fdb, repo):
    rider_c = next(a for a in fixture_roster() if a.id == "rider_c")
    d = load(fdb, rider_c, load_rules(repo / "config" / "rules.yaml"), FIXTURE_AS_OF)
    assert [h.label for h in d.active_health] == ["injured"]
    assert d.feels and not d.comments


def test_new_fields_trigger_a_full_reload(icu):
    db, now = Database(), datetime(2026, 11, 29, 6, tzinfo=UTC)
    db.set_sync_state("rider_b", "intervals", "wellness", now)  # synced before phase 8
    icu.wellness["i900002"] = [{"id": "2026-09-01", "carbohydrates": 400}]
    ingest(icu, db, now).sync_wellness()
    assert db.count("intervals_wellness") == 1  # 3 months back, not just the last 7 days


def test_comments_are_linked_to_their_activity_and_old_rows_repaired(icu):
    """The API leaves activity_id null on comments; the link comes from the request."""
    db, now = Database(), datetime(2026, 11, 29, 20, tzinfo=UTC)
    icu.activities["i900002"] = [
        {
            "id": "a7",
            "start_date_local": "2026-11-28T09:00:00",
            "moving_time": 3600,
            "name": "Blocks",
        }
    ]
    msg = {"id": 1, "athlete_id": "i900002", "name": "Rider B", "content": "Na blok 1: 1.7"}
    icu.messages = {"a7": [{**msg, "created": "2026-11-28T12:00:00Z"}]}
    # a row stored by the earlier version, without its activity
    db.upsert(
        "intervals_message",
        [
            {
                "athlete_id": "rider_b",
                "message_id": 1,
                "activity_id": "None",
                "created_at": now,
                "author": "Rider B",
                "by_athlete": True,
                "content": "Na blok 1: 1.7",
            }
        ],
    )
    ing = ingest(icu, db, now)
    ing.sync_activities(backfill_days=30)
    ing.sync_messages()
    rows = db.query("SELECT activity_id FROM intervals_message")
    assert [r["activity_id"] for r in rows] == ["a7"]
    [c] = comments(db, "rider_b", date(2026, 11, 22), date(2026, 11, 29))
    assert c.session == "Blocks"  # joined to the activity
