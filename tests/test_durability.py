"""Fresh vs fatigued power: per-ride bests, the CP fit, periods, sync and dashboard."""

from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from fake_intervals import FakeIntervals
from pydantic import ValidationError

from readiness.config import FatigueRules
from readiness.model.durability import best_after, durability, fit_cp, thresholds_key, work_kj
from readiness.model.power import Curve, CurvePoint, PowerProfile
from readiness.sources.intervals import IntervalsApi, IntervalsIngest, store_fatigue
from readiness.storage.db import Database

NOW = datetime(2026, 12, 4, 7, tzinfo=UTC)
TODAY = date(2026, 12, 4)
KJ = [1000, 2000]


def ride(base=200.0, n=3 * 3600, efforts=()):
    """A 1 s power stream: steady base power, efforts as (start s, secs, watts)."""
    w = [base] * n
    for start, secs, watts in efforts:
        assert start + secs <= n
        w[start : start + secs] = [watts] * secs
    return w


def late_efforts(model, start=10500, gap=300):
    """Efforts at the model's power, one after another from start, 300 s apart."""
    out = []
    for s, p in model.items():
        out.append((start, s, p))
        start += s + gap
    return out


def tired_ride(model):
    """4 h at 100 W (1,000 kJ after 10,000 s, under 2,000 kJ in all), efforts late."""
    return ride(base=100.0, n=4 * 3600, efforts=late_efforts(model))


# --- one ride ---------------------------------------------------------------------------


def test_only_efforts_after_the_threshold_count():
    # 200 W: 1,000 kJ is reached after 5,000 s; 2,000 kJ after about 9,500 s
    w = ride(efforts=[(1000, 300, 400.0), (6000, 300, 320.0)])
    best = best_after(w, KJ, secs=(300, 3600))
    assert best[1000][300] == 320.0  # the early 400 W effort is before 1,000 kJ
    assert best[1000][3600] == pytest.approx(200 + 120 * 300 / 3600, abs=0.1)
    assert best[2000] == {300: 200.0}  # under an hour of the ride left after 2,000 kJ
    assert work_kj(w) == pytest.approx(2256.0)


def test_threshold_never_reached_and_missing_power():
    assert best_after([150.0] * 3600, [1000]) == {1000: {}}
    w = [None, -5, float("nan")] * 10 + [300.0] * 3600
    assert best_after(w, [100], secs=(60,)) == {100: {60: 300.0}}
    assert work_kj([None, 1000.0]) == 1.0


def test_cp_fit_recovers_a_known_model():
    cp, wp = 300.0, 20000.0
    fit = fit_cp({s: cp + wp / s for s in (60, 120, 300, 600, 1200, 3600)})
    assert fit.cp == pytest.approx(cp) and fit.w_prime == pytest.approx(wp)
    assert fit_cp({120: 400.0, 300: 350.0}) is None  # too few points
    assert fit_cp({120: 300.0, 300: 300.0, 600: 310.0}) is None  # no positive W′


def test_rules():
    assert FatigueRules().after_kj == [1000, 2000]
    assert FatigueRules(after_kj=[3000, 1500]).after_kj == [1500, 3000]
    for bad in ([], [50], [1000, 1000], [1, 2, 3, 4]):
        with pytest.raises(ValidationError):
            FatigueRules(after_kj=bad)
    assert thresholds_key([2000, 1000]) == "1000,2000"


# --- periods and the drop -----------------------------------------------------------------


def _fresh(watts_at):
    c = Curve("recent", TODAY - timedelta(days=41), TODAY)
    c.points = {s: CurvePoint(s, w) for s, w in watts_at.items()}
    return PowerProfile(fetched=TODAY, curves={"recent": c})


def _model(cp, wp):
    return {s: cp + wp / s for s in (60, 120, 300, 600, 1200)}


def test_fatigued_curve_per_period_and_drop():
    db = Database()
    tired = _model(270, 15000)
    store_fatigue(db, "a", "r1", TODAY - timedelta(days=3), tired_ride(tired), KJ, NOW)
    old = ride(efforts=[(6000, 1200, 400.0)])
    store_fatigue(db, "a", "r0", TODAY - timedelta(days=60), old, KJ, NOW)  # previous period
    d = durability(db, "a", TODAY, KJ, _fresh(_model(300, 20000)))
    c = d.curve("recent", 1000)
    assert c.rides == 1 and c.points[1200].watts == pytest.approx(tired[1200], abs=0.1)
    assert d.curve("previous", 1000).points[1200].watts == 400.0
    assert d.curve("season", 1000).rides == 2
    assert d.cp_drop_pct("recent", 1000) == pytest.approx(-10, abs=0.5)
    assert d.headline() == (1000, pytest.approx(-10, abs=0.5))  # no 2,000 kJ fit
    row = next(r for r in d.rows("recent") if r.secs == 300)
    assert row.drop_pct(1000) == pytest.approx(100 * (tired[300] / _model(300, 20000)[300] - 1))
    assert row.drop_pct(2000) is None
    # other thresholds in rules.yaml: these rides do not count until worked out again
    assert not durability(db, "a", TODAY, [1500], None).available


def test_trend_is_weekly_rolling_six_weeks():
    db = Database()
    for k in range(10):
        w = tired_ride(_model(280, 15000))
        store_fatigue(db, "a", f"r{k}", TODAY - timedelta(days=7 * k), w, KJ, NOW)
    t = durability(db, "a", TODAY, KJ).trend(1000)
    assert t[-1][0] == TODAY and t[-1][1] == pytest.approx(280, abs=1)
    assert [b - a for (a, _), (b, _) in zip(t, t[1:], strict=False)] == [timedelta(days=7)] * (
        len(t) - 1
    )


# --- sync -------------------------------------------------------------------------------


@pytest.fixture
def icu():
    f = FakeIntervals()
    f.add_athlete("i900002", "Rider B")
    f.activities["i900002"] = [
        {
            "id": "x1",
            "start_date_local": "2026-12-01T09:00:00",
            "type": "Ride",
            "icu_joules": 2_160_000,
        },
        {
            "id": "x2",
            "start_date_local": "2026-11-20T09:00:00",
            "type": "VirtualRide",
            "icu_joules": 1_200_000,
        },
        {
            "id": "x3",
            "start_date_local": "2026-11-21T09:00:00",
            "type": "Ride",
            "icu_joules": 600_000,
        },
        {
            "id": "x4",
            "start_date_local": "2026-11-22T09:00:00",
            "type": "Run",
            "icu_joules": 1_500_000,
        },
        {
            "id": "x5",
            "start_date_local": "2026-11-23T09:00:00",
            "type": "Ride",
            "icu_joules": 1_100_000,
        },
    ]
    f.streams["x1"] = [{"type": "watts", "data": ride(efforts=[(6000, 300, 330.0)])}]
    f.streams["x2"] = [{"type": "watts", "data": ride(base=250.0, n=4800)}]
    f.streams["x5"] = []  # no power stream
    return f


def _ing(icu, db):
    api = IntervalsApi(
        icu.key, httpx.Client(transport=httpx.MockTransport(icu.handler)), sleep=lambda s: None
    )
    return IntervalsIngest(db, api, "rider_b", "i900002", NOW.tzinfo, now=lambda: NOW)


def _streams_read(icu):
    return sum(1 for _, p in icu.calls if p.endswith("/streams.json"))


def test_sync_reads_each_long_ride_once(icu):
    db = Database()
    assert _ing(icu, db).sync_fatigue(KJ, max_streams=2) == (2, 1)  # newest first
    assert _ing(icu, db).sync_fatigue(KJ) == (1, 0)
    assert _ing(icu, db).sync_fatigue(KJ) == (0, 0)
    assert _streams_read(icu) == 3  # x1, x2, x5; not the short ride or the run
    d = durability(db, "rider_b", TODAY, KJ)
    assert d.curve("recent", 1000).points[300].watts == 330.0
    assert d.curve("recent", 1000).rides == 2  # x5 has no power; x2 reached 1,000 kJ
    assert d.curve("recent", 2000).rides == 1


def test_sync_drops_deleted_rides_and_redoes_new_thresholds(icu):
    db = Database()
    _ing(icu, db).sync_fatigue(KJ)
    icu.activities["i900002"].pop(0)
    assert _ing(icu, db).sync_fatigue(KJ) == (0, 0)
    assert db.count("fatigue_ride") == 2 and not db.query(
        "SELECT 1 FROM fatigue_best WHERE activity_id = 'x1'"
    )
    assert _ing(icu, db).sync_fatigue([1150]) == (1, 0)  # x2 only (x5 is 1,100 kJ)
    assert db.query("SELECT DISTINCT thresholds FROM fatigue_ride") == [{"thresholds": "1150"}]


# --- dashboard --------------------------------------------------------------------------


def test_fatigued_power_on_dashboard(monkeypatch, repo):
    from test_dashboard import _app

    at = _app(monkeypatch, repo).run()
    assert not at.exception, at.exception
    table = at.dataframe[0].value
    names = [a.split(" 🩹")[0].split(" 🤒")[0] for a in table["Athlete"]]
    fat = dict(zip(names, table["Fatigued CP"], strict=True))
    assert fat["Rider B"].endswith("after 2,000 kJ") and fat["Rider B"].startswith("-")
    assert fat["Rider C"] == "–"
    at.selectbox[0].set_value("Rider B").run()
    assert not at.exception, at.exception
    assert any("Fresh vs fatigued power" in h.value for h in at.subheader)
    assert any(m.label == "CP after 1,000 kJ" for m in at.metric)
    tbl = next(df.value for df in at.dataframe if "After 1,000 kJ (W)" in df.value.columns)
    assert list(tbl["Duration"])[:2] == ["5 s", "15 s"]
    at.radio(key="durability_period").set_value("season").run()
    assert not at.exception, at.exception
    at.selectbox[0].set_value("Rider C").run()
    assert not any("Fresh vs fatigued" in h.value for h in at.subheader)


def test_a_ride_that_cannot_be_read_is_tried_again(icu):
    db = Database()
    icu.activities["i900002"].append(
        {
            "id": "gone",
            "start_date_local": "2026-12-02T09:00:00",
            "type": "Ride",
            "icu_joules": 1_500_000,
        }
    )
    icu.fail_next = []
    real = icu.handler

    def handler(request):
        if request.url.path.endswith("/activity/gone/streams.json"):
            return httpx.Response(404)
        return real(request)

    icu.handler = handler
    assert _ing(icu, db).sync_fatigue(KJ) == (3, 0)  # gone failed, the others stored
    icu.handler = real
    assert _ing(icu, db).sync_fatigue(KJ) == (1, 0)  # and is read on the next run
