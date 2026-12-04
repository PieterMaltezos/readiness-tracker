"""Gear: the register, use on rides, service status, and the sheets."""

from datetime import UTC, date, datetime

import httpx
import pytest
from fake_google import FakeGoogle
from fake_intervals import FakeIntervals

from readiness.config import Athlete, Settings
from readiness.gear import refresh
from readiness.model.gear import (
    Gear,
    GearItem,
    Ride,
    gear,
    load_register,
    oldest_needed,
    parse_register,
    store_register,
)
from readiness.sources.intervals import IntervalsApi, IntervalsIngest
from readiness.storage.db import Database

RIDER = Athlete(id="rider_b", display_name="Rider B", intervals_athlete_id="i900002")
OTHER = Athlete(id="rider_a", display_name="Rider A", intervals_athlete_id="i900001")
NOW = datetime(2026, 12, 4, 7, tzinfo=UTC)
TODAY = date(2026, 12, 4)
D = date.fromisoformat

HEADER = ["Item", "Type", "Athlete", "Bike", "Ride name", "Short name", "Since", "Until"]
HEADER += ["Last service", "Start km", "Service km", "Service days", "Serial", "Notes"]


def row(item, typ, athlete="Rider B", bike="", ride="", short="", since="", until="", **kw):
    return [item, typ, athlete, bike, ride, short, since, until] + [
        kw.get(k, "") for k in ("last", "start", "skm", "sdays", "serial", "notes")
    ]


REGISTER = [
    HEADER,
    row("Aeroad", "bike", ride="Canyon Aeroad CF", since="2026-01-01", sdays=365),
    row("Chain 1", "chain", bike="Aeroad", since="2026-01-01", until="2026-11-01", skm=3000),
    row("Chain 2", "chain", bike="Aeroad", since="2026-11-01", skm="3.000"),
    row("Training wheels", "wheels", bike="Aeroad", short="alu", since="2026-01-01"),
    row("Race wheels", "wielen", bike="Aeroad", short="60mm", since="2026-06-01"),
    row("GP5000", "banden", bike="Aeroad", since="2026-01-01", start=500, skm=4000),
    row("Lactate meter", "lactate meter", athlete="team", since=46000, sdays=180, serial="LP-1"),
]


def test_register_reads_dutch_headers_dates_and_numbers():
    vals = [["Naam", "Type", "Renner", "Sinds", "Service km"]]
    vals += [["Fiets", "fiets", "rider b", 46357, "3.000"], ["Ketting", "ketting", "x", "", ""]]
    items, problems = parse_register(vals, [RIDER])
    assert [(i.item, i.kind, i.athlete, i.since, i.service_km) for i in items] == [
        ("Fiets", "bike", "rider_b", D("2026-12-01"), 3000.0)
    ]
    assert problems == ["row 3: athlete 'x' is not in athletes.yaml (or 'team')"]


def test_register_problems_leave_out_rows_not_the_tab():
    vals = [HEADER, row("A", "bike"), row("", "chain"), row("B", "chain", bike="Nope")]
    vals += [row("C", "chain", bike="A", since="31/02/2026"), row("A", "bike")]
    items, problems = parse_register(vals, [RIDER])
    assert [i.item for i in items] == ["A", "B"]
    assert problems == [
        "row 3: Item, Type and Athlete are needed",
        "row 5: not a date: '31/02/2026'",
        "row 6: 'A' is listed twice for the same date",
        "row 4: bike 'Nope' is not in the register",
    ]
    assert parse_register([["Item", "Type"]], [RIDER])[1] == ["the Gear tab has no column Athlete"]
    assert parse_register([], [RIDER])[1] == ["the Gear tab is empty: it needs a header row"]


def ride(aid, day, km=50.0, gear_id="b1", indoor=False, comments="", h=2.0):
    return Ride("rider_b", aid, D(day), indoor, gear_id, km, h, comments)


@pytest.fixture
def items():
    return parse_register(REGISTER, [RIDER])[0]


def by_name(g: Gear) -> dict:
    return {u.item.item: u for u in g.current()} | {u.item.item: u for u in g.uses.values()}


def test_one_fitted_part_counts_without_a_comment(items):
    rides = [ride("r1", "2026-03-01"), ride("r2", "2026-11-10")]
    g = Gear(items, rides, {("rider_b", "b1"): "Canyon Aeroad CF"}, TODAY)
    u = by_name(g)
    assert u["Aeroad"].rides == 2 and u["Aeroad"].km == 100
    assert u["Chain 1"].km == 50 and u["Chain 2"].km == 50  # swapped on 1 Nov
    assert u["Training wheels"].rides == 1  # March: the only wheels
    assert u["GP5000"].km == 600  # 500 at start + 2 rides
    assert g.kit("rider_b", "r1").parts == {
        "chain": "Chain 1",
        "wheels": "Training wheels",
        "tyres": "GP5000",
    }


def test_several_wheels_need_the_short_name_in_a_comment(items):
    rides = [
        ride("r1", "2026-07-01", comments="Na blok 1: 1.6 met de 60mm wielen"),
        ride("r2", "2026-07-02", comments="alu vandaag"),
        ride("r3", "2026-07-03", comments="lekker gereden"),
    ]
    g = Gear(items, rides, {("rider_b", "b1"): "Canyon Aeroad CF"}, TODAY)
    u = by_name(g)
    assert (u["Race wheels"].rides, u["Training wheels"].rides) == (1, 1)
    assert g.kit("rider_b", "r1").parts["wheels"] == "Race wheels"
    assert g.kit("rider_b", "r3").parts["wheels"] == "?"
    assert u["Race wheels"].notes == [
        "1 rides not counted: several wheels on Aeroad, no short name in the comment"
    ]


def test_indoor_rides_skip_wheels_and_tyres(items):
    g = Gear(items, [ride("r1", "2026-03-01", indoor=True)], {}, TODAY)
    u = by_name(g)
    assert u["Aeroad"].rides == 0  # the ride's bike name is unknown: id b1 only


def test_bike_matched_by_id_or_name_and_indoor(items):
    names = {("rider_b", "b1"): "canyon aeroad cf"}  # case does not matter
    g = Gear(items, [ride("r1", "2026-03-01", indoor=True)], names, TODAY)
    u = by_name(g)
    assert u["Aeroad"].rides == 1 and u["Chain 1"].rides == 1
    assert u["Training wheels"].rides == 0 and u["GP5000"].km == 500
    assert "wheels" not in g.kit("rider_b", "r1").parts


def test_service_status_by_km_and_days(items):
    names = {("rider_b", "b1"): "Canyon Aeroad CF"}
    rides = [ride(f"r{i}", "2026-11-15", km=1000) for i in range(3)]  # 3000 km on Chain 2
    u = by_name(Gear(items, rides, names, TODAY))
    assert u["Chain 2"].status == "overdue" and u["Chain 2"].used == 1.0
    assert u["GP5000"].status == "ok" and u["GP5000"].used == 0.875  # 500 + 3000 of 4000 km
    assert u["Aeroad"].status == "due soon"  # 337 of 365 days
    assert u["Training wheels"].status == "no interval"
    assert u["Lactate meter"].days_since_service == (TODAY - D("2025-12-09")).days
    assert u["Lactate meter"].status == "overdue"


def test_last_service_restarts_the_count():
    it = GearItem(
        1,
        "rider_b",
        "Bike",
        "bike",
        ride_name="B",
        since=D("2026-01-01"),
        last_service=D("2026-11-01"),
        service_km=1000,
        start_km=200,
    )
    g = Gear(
        [it],
        [ride("a", "2026-10-01", gear_id="B"), ride("b", "2026-11-02", gear_id="B")],
        {},
        TODAY,
    )
    u = g.uses[1]
    assert (u.km, u.km_since_service, u.days_since_service) == (300, 50, 33)


def test_unknown_bike_and_unused_bike(items):
    g = Gear(items, [ride("r1", "2026-05-01", gear_id="b9")], {("rider_b", "b9"): "Gravel"}, TODAY)
    assert g.kit("rider_b", "r1").bike == "Gravel"
    [u] = g.unregistered()
    assert (u.label, u.rides, u.km, u.last_ride) == ("Gravel", 1, 50.0, D("2026-05-01"))
    assert by_name(g)["Aeroad"].notes == ["no rides with the bike 'Canyon Aeroad CF' yet"]


def test_unnamed_bike_is_registered_by_its_id(items):
    rides = [ride("r1", "2026-05-01", gear_id="b77"), ride("r2", "2026-05-02", gear_id="g5")]
    g = Gear(items, rides, {}, TODAY)
    assert [u.label for u in g.unregistered()] == ["b77"]  # shoes ("g...") left out
    assert g.unregistered(since=D("2026-06-01")) == []
    vals = [HEADER, row("Trainer bike", "bike", ride="b77", since="2026-01-01")]
    g = Gear(parse_register(vals, [RIDER])[0], rides, {}, TODAY)
    assert g.uses[2].rides == 1 and g.unregistered() == []


def test_current_hides_retired_and_sorts_urgent_first(items):
    names = {("rider_b", "b1"): "Canyon Aeroad CF"}
    g = Gear(items, [ride("r1", "2026-11-15", km=3000)], names, TODAY)
    cur = [u.item.item for u in g.current()]
    assert "Chain 1" not in cur and cur[0] in ("Chain 2", "Lactate meter")
    assert g.attention("rider_b") == (1, 1)  # Chain 2 overdue; Aeroad due soon (days)


def test_oldest_needed(items):
    assert oldest_needed(items, "rider_b", TODAY) == D("2026-01-01")
    assert oldest_needed(items, "rider_a", TODAY) is None  # nothing of theirs on a bike


# --- sync ----------------------------------------------------------------------------------


@pytest.fixture
def icu():
    f = FakeIntervals()
    f.add_athlete("i900002", "Rider B")
    f.profiles["i900002"]["bikes"] = [{"id": "b1", "name": "Canyon Aeroad CF", "distance": 1}]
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
            "gear": {"id": "b1"},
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


def test_sync_gear_reads_back_once_then_two_weeks(icu):
    db = Database()
    assert _ing(icu, db).sync_gear(D("2026-01-01")) == 2  # the Strava stub is skipped
    rows = db.query("SELECT activity_id, indoor, distance_km FROM gear_ride ORDER BY date")
    assert [(r["activity_id"], r["indoor"], r["distance_km"]) for r in rows] == [
        ("x1", False, 50.0),
        ("x2", True, 30.0),
    ]
    assert db.query("SELECT name FROM intervals_bike")[0]["name"] == "Canyon Aeroad CF"
    icu.activities["i900002"].pop(1)  # deleted in intervals.icu
    assert _ing(icu, db).sync_gear(D("2026-01-01")) == 0  # last 14 days only
    assert db.count("gear_ride") == 1
    _ing(icu, db).sync_gear(D("2025-06-01"))  # the register now reaches further back
    assert db.query("SELECT oldest FROM gear_sync")[0]["oldest"] == D("2025-06-01")
    assert ("GET", "/api/v1/athlete/i900002/activities") in icu.calls


# --- refresh and sheets -------------------------------------------------------------------


@pytest.fixture
def google(tmp_path):
    g = FakeGoogle()
    g.add_tab("Gear", 3)
    for r, vals in enumerate(REGISTER, start=1):
        for c, v in enumerate(vals, start=1):
            if v != "":
                g.tabs["Gear"]["cells"][(r, c)] = v
    g.add_tab("Automated_gear", 4)
    g.add_tab("Automated_lactate", 7)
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


def test_refresh_reads_register_and_fills_its_tab(icu, google, tmp_path):
    db = Database()
    s = _settings(tmp_path, icu, google)
    before = dict(google.tabs["Gear"]["cells"])
    out = refresh(s, db, [RIDER], _http(icu, google), NOW, dry_run=True)
    assert (out.items, out.rides_read, out.sheet_skipped, out.errors) == (7, 2, "dry run", [])
    assert google.tabs["Automated_gear"]["cells"] == {}
    out = refresh(s, db, [RIDER], _http(icu, google), NOW)
    assert out.sheet_rows == 6 and out.errors == []  # Chain 1 retired: not listed
    assert out.unregistered == []
    grid = google.grid("Automated_gear")
    assert grid[0][:5] == ["Athlete", "Item", "Type", "Bike", "Status"]
    assert {r[1] for r in grid[1:]} >= {"Aeroad", "Chain 2", "Lactate meter"}
    aeroad = next(r for r in grid[1:] if r[1] == "Aeroad")
    assert aeroad[0] == "Rider B" and aeroad[10] == 80 and aeroad[12] == 2  # km, rides
    assert google.tabs["Gear"]["cells"] == before  # the team's tab: read only
    assert not any(
        "Gear'!" in p
        for _, p in google.calls
        if "values" in p and "Automated" not in p and _ == "PUT"
    )


def test_failed_read_keeps_last_register(icu, google, tmp_path):
    db = Database()
    s = _settings(tmp_path, icu, google)
    refresh(s, db, [RIDER], _http(icu, google), NOW)
    del google.tabs["Gear"]
    out = refresh(s, db, [RIDER], _http(icu, google), NOW)
    assert out.errors == ["Gear tab: no tab named 'Gear' in the spreadsheet"]
    assert out.items == 7 and out.sheet_rows == 6


def test_register_problems_are_reported(icu, google, tmp_path):
    google.tabs["Gear"]["cells"][(9, 1)] = "Mystery"
    google.tabs["Gear"]["cells"][(9, 2)] = "bike"
    google.tabs["Gear"]["cells"][(9, 3)] = "Nobody"
    out = refresh(_settings(tmp_path, icu, google), Database(), [RIDER], _http(icu, google), NOW)
    assert out.problems == ["row 9: athlete 'Nobody' is not in athletes.yaml (or 'team')"]


def test_no_register_no_gear(tmp_path):
    out = refresh(
        Settings(_env_file=None, data_dir=tmp_path), Database(), [RIDER], httpx.Client(), NOW
    )
    assert out.sheet_skipped == "no gear register yet"
    assert gear(Database(), TODAY) is None


def test_lactate_rows_show_the_kit(icu, google, tmp_path):
    from readiness.lactate import readings

    db = Database()
    s = _settings(tmp_path, icu, google)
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
    refresh(s, db, [RIDER], _http(icu, google), NOW)
    [r] = readings(db, [RIDER])
    assert (r.bike, r.wheels, r.tyres) == ("Aeroad", "Training wheels", "GP5000")


def test_register_round_trip(items):
    db = Database()
    store_register(db, items, NOW)
    assert load_register(db) == items


def test_unregistered_bikes_listed_at_the_end_of_the_tab(icu, google, tmp_path):
    icu.activities["i900002"].append(
        {
            "id": "x9",
            "start_date_local": "2026-11-20T09:00:00",
            "type": "VirtualRide",
            "distance": 40000,
            "moving_time": 3600,
            "gear": {"id": "b555"},
            "trainer": True,
        }
    )
    s = _settings(tmp_path, icu, google)
    out = refresh(s, Database(), [RIDER], _http(icu, google), NOW)
    assert out.unregistered == ["Rider B: b555 (1 rides)"]
    last = google.grid("Automated_gear")[-1]
    assert last[1] == "b555" and last[4] == "⚪ not in Gear tab" and last[12] == 1
    assert last[16] == "add a bike row with Ride name = the id 'b555' (it has no name)"
