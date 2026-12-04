"""Gear from intervals.icu: parsing, reminders, kit per ride, sync and the sheet."""

from datetime import UTC, date, datetime

import httpx
import pytest
from fake_google import FakeGoogle
from fake_intervals import FakeIntervals

from readiness.app.data import team_kit
from readiness.config import Athlete, Settings
from readiness.gear import refresh
from readiness.model.gear import GearItem, Reminder, gear
from readiness.sources.intervals import (
    IntervalsApi,
    IntervalsIngest,
    parse_gear,
    parse_gear_reminder,
)
from readiness.storage.db import Database

RIDER = Athlete(id="rider_b", display_name="Rider B", intervals_athlete_id="i900002")
TEAM = Athlete(id="team", display_name="Team", intervals_athlete_id="i900009")
NOW = datetime(2026, 12, 4, 7, tzinfo=UTC)
TODAY = date(2026, 12, 4)
D = date.fromisoformat


def rem(rid=1, name="Replace", **kw):
    return {"id": rid, "name": name, **kw}


GEAR = [
    {
        "id": "b1",
        "type": "Bike",
        "name": "Aeroad",
        "distance": 1_234_500,
        "time": 180_000,
        "activities": 40,
        "purchased": "2025-03-01T00:00:00",
        "component_ids": ["11", "12", "13"],
        "reminders": [rem(1, "Service", days=365, days_used=340)],
    },
    {
        "id": "11",
        "type": "Chain",
        "name": "Chain #2",
        "component": True,
        "distance": 3_100_000,
        "reminders": [rem(2, distance=3_000_000, distance_used=3_100_000)],
    },
    {"id": "12", "type": "Wheelset", "name": "Zipp 404", "component": True},
    {"id": "13", "type": "Tyre", "name": "GP5000", "component": True},
    {
        "id": "14",
        "type": "Tyre",
        "name": "Old tyre",
        "component": True,
        "retired": "2026-10-01T00:00:00",
    },
    {"id": "g7", "type": "Shoes", "name": "Run shoes", "distance": 500_000},
]


# --- parsing and status --------------------------------------------------------------------


def test_parse_gear_units_and_dates():
    g = parse_gear("rider_b", GEAR[0])
    assert (g["km"], g["hours"], g["rides"]) == (1234.5, 50.0, 40)
    assert g["purchased"] == D("2025-03-01") and g["component_ids"] == ["11", "12", "13"]
    assert parse_gear("rider_b", {"name": "no id"}) is None
    r = parse_gear_reminder(
        "rider_b",
        "11",
        rem(
            distance=3_000_000,
            distance_used=1_500_000,
            time=36_000,
            time_used=18_000,
            snoozed_until="2026-12-10",
        ),
    )
    assert (r["km"], r["km_used"], r["hours"], r["hours_used"]) == (3000, 1500, 10, 5)
    assert r["snoozed_until"] == D("2026-12-10")


def test_reminder_uses_the_most_used_limit():
    r = Reminder("Service", km=3000, km_used=1500, days=365, days_used=330)
    assert r.used == pytest.approx(330 / 365) and r.text == "Service: 330 of 365 days"
    assert Reminder("x", km=0, km_used=10).used is None  # 0 = no limit
    assert Reminder(None).text == "no limit set"


@pytest.mark.parametrize(
    ("used", "status"), [(0.5, "ok"), (0.9, "due soon"), (1.0, "overdue"), (None, "no reminder")]
)
def test_status(used, status):
    rems = [] if used is None else [Reminder("r", km=100, km_used=used * 100)]
    assert GearItem("a", "g", "Chain", "c", reminders=rems).status(TODAY) == status


def test_snoozed_reminder_does_not_count():
    i = GearItem(
        "a",
        "g",
        "Chain",
        "c",
        reminders=[
            Reminder("r", km=100, km_used=150, snoozed_until=D("2026-12-10")),
            Reminder("s", days=100, days_used=50),
        ],
    )
    assert i.status(TODAY) == "ok"
    i.reminders.pop()
    assert i.status(TODAY) == "snoozed"
    assert i.status(D("2026-12-11")) == "overdue"


# --- the database view ----------------------------------------------------------------------


def _store(db, items=GEAR, athlete="rider_b"):
    db.upsert("intervals_gear", [parse_gear(athlete, x) for x in items])
    db.upsert(
        "intervals_gear_reminder",
        [parse_gear_reminder(athlete, x["id"], r) for x in items for r in x.get("reminders", [])],
    )


def _ride(db, aid, day, gear_id, sport="Ride", km=50.0):
    db.upsert(
        "gear_ride",
        [
            {
                "athlete_id": "rider_b",
                "activity_id": aid,
                "date": D(day),
                "sport": sport,
                "indoor": False,
                "gear_id": gear_id,
                "distance_km": km,
                "moving_h": 2.0,
            }
        ],
    )


def test_components_belong_to_their_bike_and_retired_are_hidden():
    db = Database()
    _store(db)
    g = gear(db, TODAY)
    cur = {i.name: i for i in g.current("rider_b")}
    assert cur["Chain #2"].bike == "Aeroad" and cur["Aeroad"].bike is None
    assert "Old tyre" not in cur
    assert next(iter(cur)) == "Chain #2"  # most urgent first
    assert g.attention("rider_b") == (1, 1)  # chain overdue, bike service due soon


def test_kit_per_ride_uses_the_only_wheelset_and_tyre():
    db = Database()
    _store(db)
    _ride(db, "r1", "2026-11-20", "b1")
    _ride(db, "r2", "2026-11-21", None)
    k = gear(db, TODAY).kit("rider_b", "r1")
    assert (k.bike, k.wheels, k.tyres) == ("Aeroad", "Zipp 404", "GP5000")
    assert gear(db, TODAY).kit("rider_b", "r2") is None
    # a second tyre attached: which one was used is not known
    _store(
        db,
        [
            {**GEAR[0], "component_ids": ["11", "12", "13", "15"]},
            {"id": "15", "type": "Tyre", "name": "Race tyre", "component": True},
        ],
    )
    assert gear(db, TODAY).kit("rider_b", "r1").tyres == "?"


def test_bikes_on_rides_missing_from_the_gear_list():
    db = Database()
    _store(db)
    db.upsert("intervals_bike", [{"athlete_id": "rider_b", "gear_id": "b9", "name": "Gravel"}])
    _ride(db, "r1", "2026-11-20", "b9", sport="GravelRide")
    _ride(db, "r2", "2026-11-21", "b8", km=40.0)  # no name anywhere: shown by id
    _ride(db, "r3", "2026-11-22", "g7", sport="Run")  # shoes
    _ride(db, "r4", "2025-06-01", "b7")  # more than a year ago
    g = gear(db, TODAY)
    assert [(u.label, u.rides, u.km) for u in g.unregistered()] == [
        ("Gravel", 1, 50.0),
        ("b8", 1, 40.0),
    ]
    assert g.kit("rider_b", "r1").bike == "Gravel"


def test_no_gear_anywhere():
    assert gear(Database(), TODAY) is None


def test_team_kit_is_the_team_accounts_gear():
    db = Database()
    _store(db, [{"id": "t1", "type": "Equipment", "name": "Lactate Pro"}], athlete="team")
    assert [i.name for i in team_kit(db, [RIDER, TEAM], "team", TODAY)] == ["Lactate Pro"]
    assert team_kit(db, [RIDER, TEAM], None, TODAY) == []
    assert team_kit(db, [RIDER], "team", TODAY) == []  # not in athletes.yaml


# --- sync ----------------------------------------------------------------------------------


@pytest.fixture
def icu():
    f = FakeIntervals()
    f.add_athlete("i900002", "Rider B")
    f.gear["i900002"] = GEAR
    f.profiles["i900002"]["bikes"] = [{"id": "b9", "name": "Gravel"}]
    f.activities["i900002"] = [
        {
            "id": "x1",
            "start_date_local": "2026-01-05T09:00:00",
            "type": "Ride",
            "distance": 50000,
            "moving_time": 7200,
            "gear": {"id": "b1"},
        },
        {
            "id": "x2",
            "start_date_local": "2026-11-28T09:00:00",
            "type": "VirtualRide",
            "distance": 30000,
            "moving_time": 3600,
            "gear": {"id": "b9"},
            "trainer": True,
        },
        {"id": "x3", "start_date_local": "2026-11-29T09:00:00", "_note": "from Strava"},
    ]
    return f


def _ing(icu, db):
    api = IntervalsApi(
        icu.key, httpx.Client(transport=httpx.MockTransport(icu.handler)), sleep=lambda s: None
    )
    return IntervalsIngest(db, api, "rider_b", "i900002", RIDER.tz, now=lambda: NOW)


def test_sync_gear_replaces_the_list_and_reads_rides_once_back(icu):
    db = Database()
    assert _ing(icu, db).sync_gear() == (6, 2)  # the Strava stub is skipped
    assert db.count("intervals_gear_reminder") == 2
    icu.gear["i900002"] = GEAR[:2]  # items deleted in intervals.icu
    icu.activities["i900002"].pop(1)
    assert _ing(icu, db).sync_gear() == (2, 0)  # last two weeks only
    assert db.count("intervals_gear") == 2 and db.count("gear_ride") == 1
    assert gear(db, TODAY).unregistered() == []


# --- refresh and the sheet -----------------------------------------------------------------


@pytest.fixture
def google(tmp_path):
    g = FakeGoogle()
    g.add_tab("Automated_gear", 4)
    g.key_file(tmp_path / "sa.json")
    return g


def _http(icu, google):
    def handle(request):
        return (icu if request.url.host == "intervals.icu" else google).handler(request)

    return httpx.Client(transport=httpx.MockTransport(handle))


def _settings(tmp_path, icu, google):
    return Settings(
        _env_file=None,
        data_dir=tmp_path,
        intervals_api_key=icu.key,
        google_service_account_file=tmp_path / "sa.json",
        lactate_sheet_id=google.sheet_id,
    )


def test_refresh_fills_the_gear_tab(icu, google, tmp_path):
    db, s = Database(), _settings(tmp_path, icu, google)
    out = refresh(s, db, [RIDER], _http(icu, google), NOW, dry_run=True)
    assert (out.items, out.rides_read, out.sheet_rows, out.sheet_skipped) == (6, 2, 6, "dry run")
    assert out.unregistered == ["Rider B: Gravel (1 rides)"]
    assert google.tabs["Automated_gear"]["cells"] == {}
    out = refresh(s, db, [RIDER], _http(icu, google), NOW)
    assert out.sheet_rows == 6 and out.errors == []
    grid = google.grid("Automated_gear")
    assert grid[0][:7] == ["Athlete", "Item", "Type", "Bike", "Status", "Used (%)", "Reminder"]
    assert grid[1][1:7] == [
        "Chain #2",
        "Chain",
        "Aeroad",
        "🔴 overdue",
        103,
        "Replace: 3,100 of 3,000 km",
    ]
    assert grid[-1][1:5] == ["Gravel", "Bike (on rides)", "", "⚪ not in intervals.icu gear"]


def test_refresh_without_gear(tmp_path):
    out = refresh(
        Settings(_env_file=None, data_dir=tmp_path), Database(), [RIDER], httpx.Client(), NOW
    )
    assert out.sheet_skipped == "no gear and no rides with a bike yet"


def test_bikes_without_any_gear_list_still_show(icu):
    db = Database()
    icu.gear["i900002"] = []
    _ing(icu, db).sync_gear()
    g = gear(db, TODAY)
    assert g.current() == [] and [u.label for u in g.unregistered()] == ["b1", "Gravel"]


def test_lactate_rows_show_the_kit(icu, google, tmp_path):
    from readiness.lactate import readings

    db = Database()
    db.upsert(
        "intervals_activity",
        [
            {
                "athlete_id": "rider_b",
                "activity_id": "x1",
                "date": D("2026-01-05"),
                "name": "LT1 - 2 x 20m",
            }
        ],
    )
    db.upsert(
        "intervals_message",
        [
            {
                "athlete_id": "rider_b",
                "message_id": 1,
                "activity_id": "x1",
                "by_athlete": True,
                "created_at": NOW,
                "content": "Na blok 1: 1.6",
            }
        ],
    )
    refresh(_settings(tmp_path, icu, google), db, [RIDER], _http(icu, google), NOW)
    [r] = readings(db, [RIDER])
    assert (r.bike, r.wheels, r.tyres) == ("Aeroad", "Zipp 404", "GP5000")
