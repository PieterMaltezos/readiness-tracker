"""Phase 10: power profile (best power per duration, critical power, W′)."""

import json
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from fake_intervals import FakeIntervals

from readiness.app.data import load, load_team
from readiness.app.fixtures import FIXTURE_AS_OF, FIXTURES, fixture_database, fixture_roster
from readiness.config import load_rules
from readiness.model.power import DURATIONS, power_profile
from readiness.sources.intervals import (
    IntervalsApi,
    IntervalsError,
    IntervalsIngest,
    curve_id,
    parse_power_curve,
    power_periods,
)
from readiness.storage.db import Database

TZ = ZoneInfo("Europe/Brussels")
RIDER = "i900002"


def power_json(icu_id):
    return json.loads((FIXTURES / "intervals" / f"power_{icu_id}.json").read_text())["list"]


@pytest.fixture
def icu():
    f = FakeIntervals()
    for aid, name in (("i900001", "Rider A"), (RIDER, "Rider B"), ("i900003", "Rider C")):
        f.add_athlete(aid, name)
        f.power[aid] = power_json(aid)
    return f


def ingest(icu, db, at, icu_id=RIDER, athlete="rider_b"):
    api = IntervalsApi(
        icu.key, httpx.Client(transport=httpx.MockTransport(icu.handler)), sleep=lambda s: None
    )
    return IntervalsIngest(db, api, athlete, icu_id, TZ, now=lambda: at)


AT = datetime(2026, 11, 29, 5, tzinfo=UTC)  # 06:00 local on the fixture day


@pytest.fixture
def rules(repo):
    return load_rules(repo / "config" / "rules.yaml")


# --- periods and parsing -----------------------------------------------------------------


def test_periods_are_contiguous_and_inclusive():
    p = power_periods(date(2026, 11, 29))
    assert p["recent"] == (date(2026, 10, 19), date(2026, 11, 29))
    assert p["previous"] == (date(2026, 9, 7), date(2026, 10, 18))
    assert p["season"] == (date(2025, 11, 30), date(2026, 11, 29))
    for lo, hi in (p["recent"], p["previous"]):
        assert (hi - lo).days + 1 == 42
    assert curve_id(*p["recent"]) == "r.2026-10-19.2026-11-29"


def test_parse_drops_gaps_and_bad_values():
    c = {
        "id": "x",
        "secs": [1, 5, 60, 300, 0],
        "watts": [900, None, 0, 320, 500],
        "watts_per_kg": [12.9, 11.0, 0, -1, 7],
        "activity_id": ["a1", "a2", "a3", 4, "a5"],
        "weight": 70,
        "powerModels": [
            {"type": "MS_2P", "criticalPower": 290, "wPrime": 18000, "pMax": None, "ftp": 0},
            {"criticalPower": 1},  # no type: skipped
        ],
    }
    d = date(2026, 11, 29)
    points, models = parse_power_curve("a", "recent", d, d, d, c)
    assert [(p["secs"], p["watts"], p["wkg"], p["activity_id"]) for p in points] == [
        (1, 900.0, 12.9, "a1"),
        (300, 320.0, None, "4"),
    ]
    [m] = models
    assert (m["model"], m["cp"], m["w_prime"], m["p_max"], m["ftp"], m["weight_kg"]) == (
        "MS_2P",
        290,
        18000,
        None,
        None,
        70.0,
    )


def test_parse_uses_values_when_watts_is_missing():
    d = date(2026, 11, 29)
    points, _ = parse_power_curve("a", "season", d, d, d, {"secs": [5], "values": [800]})
    assert points[0]["watts"] == 800.0 and points[0]["wkg"] is None


# --- sync --------------------------------------------------------------------------------


def test_sync_stores_three_periods(icu):
    db = Database()
    n = ingest(icu, db, AT).sync_power()
    assert n == db.count("intervals_power_curve", "rider_b") > 0
    periods = {r["period"] for r in db.query("SELECT DISTINCT period FROM intervals_power_curve")}
    assert periods == {"recent", "previous", "season"}
    (path,) = {p for _, p in icu.calls}
    assert path == f"/api/v1/athlete/{RIDER}/power-curves.json"
    assert db.last_sync("rider_b", "intervals", "power") == AT


def test_sync_replaces_curves_and_keeps_model_history(icu):
    db = Database()
    ingest(icu, db, AT).sync_power()
    # the next day asks for other ranges; serve the same curves under the new ids
    nxt = AT + timedelta(days=1)
    ids = {n: curve_id(*r) for n, r in power_periods(nxt.date()).items()}
    old = {curve_id(*r): n for n, r in power_periods(AT.date()).items()}
    icu.power[RIDER] = [dict(c, id=ids[old[c["id"]]]) for c in power_json(RIDER)]
    ingest(icu, db, nxt).sync_power()
    as_ofs = {r["as_of"] for r in db.query("SELECT DISTINCT as_of FROM intervals_power_curve")}
    assert as_ofs == {nxt.date()}
    hist = db.query(
        "SELECT as_of FROM intervals_power_model WHERE period = 'recent' AND model = 'MS_2P' "
        "ORDER BY as_of"
    )
    assert [r["as_of"] for r in hist] == [AT.date(), nxt.date()]
    # syncing the same day twice does not duplicate
    ingest(icu, db, nxt).sync_power()
    assert db.count("intervals_power_model", "rider_b") == 2 * 2 * 3


def test_rider_without_power_meter_clears_old_curves(icu):
    db = Database()
    ingest(icu, db, AT, "i900003", "rider_c").sync_power()
    assert db.count("intervals_power_curve", "rider_c") == 0
    assert db.last_sync("rider_c", "intervals", "power") == AT
    # a rider who had curves and now gets none (e.g. moved to Strava sync)
    ingest(icu, db, AT).sync_power()
    icu.power[RIDER] = []
    ingest(icu, db, AT + timedelta(days=1)).sync_power()
    assert db.count("intervals_power_curve", "rider_b") == 0
    assert not power_profile(db, "rider_b", AT.date() + timedelta(days=1)).available


def test_refused_key_raises_and_keeps_data(icu):
    db = Database()
    ingest(icu, db, AT).sync_power()
    before = db.count("intervals_power_curve")
    api = IntervalsApi(
        "old-key", httpx.Client(transport=httpx.MockTransport(icu.handler)), sleep=lambda s: None
    )
    stale = IntervalsIngest(db, api, "rider_b", RIDER, TZ, now=lambda: AT + timedelta(days=1))
    with pytest.raises(IntervalsError, match="API key"):
        stale.sync_power()
    assert db.count("intervals_power_curve") == before


# --- profile -----------------------------------------------------------------------------


def test_profile_overreached_rider_is_down():
    db = fixture_database("me")
    p = power_profile(db, "rider_b", FIXTURE_AS_OF)
    assert p.available and p.fetched == FIXTURE_AS_OF
    assert p.recent_cp.cp == 268 and p.models["previous"].cp == 282
    assert p.cp_change_pct == pytest.approx(100 * (268 - 282) / 282)
    assert p.recent_cp.cp_wkg == pytest.approx(268 / 64)
    rows = p.rows()
    assert [r.secs for r in rows] == [s for s, _ in DURATIONS]
    for r in rows:
        assert r.recent and r.previous and r.season
        assert r.season.watts >= max(r.recent.watts, r.previous.watts)
        assert r.of_season_pct <= 100
    assert p.rows()[-3].change_pct < 0  # 20 min


def test_profile_steady_rider_is_up_and_new_rider_has_none():
    db = fixture_database("me")
    assert power_profile(db, "rider_a", FIXTURE_AS_OF).cp_change_pct > 0
    assert not power_profile(db, "rider_c", FIXTURE_AS_OF).available
    assert not power_profile(db, "me", FIXTURE_AS_OF).available  # no intervals.icu id


def test_profile_ignores_fetches_after_the_day_shown_and_flags_stale():
    db = fixture_database("me")
    assert not power_profile(db, "rider_b", FIXTURE_AS_OF - timedelta(days=1)).available
    p = power_profile(db, "rider_b", FIXTURE_AS_OF + timedelta(days=3))
    assert p.available and p.stale(FIXTURE_AS_OF + timedelta(days=3))
    assert not p.stale(FIXTURE_AS_OF + timedelta(days=2))


def test_power_never_changes_the_status(rules):
    db = fixture_database("me")
    rider = next(a for a in fixture_roster() if a.id == "rider_b")
    before = load(db, rider, rules, FIXTURE_AS_OF).today.status
    db.con.execute("DELETE FROM intervals_power_curve")
    db.con.execute("DELETE FROM intervals_power_model")
    after = load(db, rider, rules, FIXTURE_AS_OF)
    assert after.today.status is before and not after.power.available


def test_team_rows_carry_power(rules):
    db = fixture_database("me")
    rows = {r.athlete.id: r for r in load_team(db, fixture_roster(), rules, FIXTURE_AS_OF)}
    assert rows["rider_b"].power.recent_cp.cp == 268
    assert not rows["rider_c"].power.available


def test_no_power_section_without_intervals_id(rules):
    db = fixture_database("me")
    me = next(a for a in fixture_roster() if a.id == "me")
    assert load(db, me, rules, FIXTURE_AS_OF).power is None
