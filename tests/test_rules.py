"""Phase 3: baselines and status, one test per status and per kind of missing data."""

import json
import math
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
import yaml
from fake_whoop import FakeWhoop

from readiness.config import Rules, load_rules
from readiness.model.baselines import compare, sleep_summary, windows
from readiness.model.rules import Level, Status, evaluate
from readiness.sources.base import RecoveryDay
from readiness.sources.whoop import (
    Token,
    TokenStore,
    WhoopAuth,
    WhoopClient,
    WhoopIngest,
    WhoopRecoverySource,
)
from readiness.storage.db import Database

AS_OF = date(2026, 11, 30)


@pytest.fixture
def rules(repo) -> Rules:
    return load_rules(repo / "config" / "rules.yaml")


def series(
    n_days: int = 70,
    as_of: date = AS_OF,
    hrv=lambda i: 60 + (i % 5) - 2,  # baseline wiggles 58..62 ms
    rhr=lambda i: 48 + (i % 3) - 1,  # 47..49 bpm
    asleep=lambda i: 450.0,
    need=lambda i: 480.0,
    scored=lambda i: True,
) -> list[RecoveryDay]:
    """i = days before as_of (0 = today)."""
    out = []
    for i in range(n_days - 1, -1, -1):
        out.append(
            RecoveryDay(
                athlete_id="me",
                date=as_of - timedelta(days=i),
                source="test",
                scored=scored(i),
                hrv_rmssd_ms=hrv(i) if scored(i) else None,
                resting_hr_bpm=rhr(i) if scored(i) else None,
                sleep_asleep_min=asleep(i),
                sleep_need_min=need(i),
            )
        )
    return out


def run(days, rules, **kw):
    return evaluate("me", AS_OF, days, rules, **kw)


def checks(r, level):
    return {x.check for x in r.reasons if x.level is level}


# --- windows and baselines -------------------------------------------------------------


def test_windows_do_not_overlap(rules):
    (r_lo, r_hi), (b_lo, b_hi) = windows(AS_OF, rules.history)
    assert r_hi == AS_OF and (r_hi - r_lo).days == 6
    assert b_hi == r_lo - timedelta(days=1) and (b_hi - b_lo).days == 59


def test_hrv_compared_on_log_scale(rules):
    days = series(hrv=lambda i: 40.0 if i < 7 else 60 + (i % 5) - 2)
    c = compare(days, AS_OF, rules.history, "hrv_rmssd_ms", log=True)
    assert c.recent_mean == pytest.approx(math.log(40))
    assert c.z < -5


def test_sleep_need_falls_back_when_missing():
    days = series(n_days=3, need=lambda i: None, asleep=lambda i: 420.0)
    s = sleep_summary(days, AS_OF, fallback_need_min=480)
    assert s.last_night_ratio == pytest.approx(420 / 480)
    assert s.three_night_ratio == pytest.approx(420 / 480)


# --- statuses ---------------------------------------------------------------------------


def test_go(rules):
    r = run(series(), rules)
    assert r.status is Status.GO
    assert checks(r, Level.OK) == {"hrv", "resting_hr", "sleep_last", "sleep_3n"}
    assert r.rule_version == rules.rule_version
    assert all(r.reason_texts())


def test_caution_from_hrv(rules):
    # recent ~1.4 SD below baseline on ln scale
    r = run(series(hrv=lambda i: 57.6 if i < 7 else 60 + (i % 5) - 2), rules)
    assert r.status is Status.CAUTION
    assert checks(r, Level.CAUTION) == {"hrv"}
    assert "below normal" in r.reasons[0].text  # flags listed first


def test_caution_from_resting_hr(rules):
    r = run(series(rhr=lambda i: 52 if i < 7 else 48 + (i % 3) - 1), rules)
    assert r.status is Status.CAUTION
    assert checks(r, Level.CAUTION) == {"resting_hr"}


def test_caution_from_short_last_night(rules):
    r = run(series(asleep=lambda i: 380.0 if i == 0 else 470.0), rules)
    assert r.status is Status.CAUTION
    assert checks(r, Level.CAUTION) == {"sleep_last"}


def test_talk_to_coach_from_large_hrv_drop(rules):
    r = run(series(hrv=lambda i: 45.0 if i < 7 else 60 + (i % 5) - 2), rules)
    assert r.status is Status.TALK_TO_COACH
    assert "hrv" in checks(r, Level.TALK)


def test_talk_to_coach_from_resting_hr(rules):
    r = run(series(rhr=lambda i: 56 if i < 7 else 48 + (i % 3) - 1), rules)
    assert r.status is Status.TALK_TO_COACH
    assert "resting_hr" in checks(r, Level.TALK)


def test_talk_to_coach_from_three_bad_nights(rules):
    r = run(series(asleep=lambda i: 330.0 if i < 3 else 470.0), rules)
    assert r.status is Status.TALK_TO_COACH
    assert "sleep_3n" in checks(r, Level.TALK)


def test_cautions_escalate(rules, tmp_path):
    data = rules.model_dump()
    data["status"]["cautions_to_escalate"] = 2
    two = Rules.model_validate(data)
    days = series(
        rhr=lambda i: 52 if i < 7 else 48 + (i % 3) - 1,
        asleep=lambda i: 380.0 if i == 0 else 470.0,
    )
    assert run(days, rules).status is Status.CAUTION
    r = run(days, two)
    assert r.status is Status.TALK_TO_COACH
    assert any("caution signals together" in t for t in r.reason_texts())


def test_thresholds_come_from_rules(rules):
    data = rules.model_dump()
    data["resting_hr"] = {"caution_bpm": 10, "talk_to_coach_bpm": 20}
    lenient = Rules.model_validate(data)
    days = series(rhr=lambda i: 52 if i < 7 else 48 + (i % 3) - 1)
    assert run(days, rules).status is Status.CAUTION
    assert run(days, lenient).status is Status.GO


# --- insufficient data ------------------------------------------------------------------


def test_insufficient_without_recovery_source(rules):
    r = run([], rules, has_recovery_source=False)
    assert r.status is Status.INSUFFICIENT
    assert "No recovery source" in r.reasons[0].text


def test_insufficient_when_today_missing(rules):
    days = [d for d in series() if d.date != AS_OF]
    assert run(days, rules).status is Status.INSUFFICIENT


def test_insufficient_when_today_not_scored(rules):
    r = run(series(scored=lambda i: i != 0), rules)
    assert r.status is Status.INSUFFICIENT
    assert "not scored yet" in r.reasons[0].text


def test_insufficient_with_short_history(rules):
    r = run(series(n_days=20), rules)
    assert r.status is Status.INSUFFICIENT
    assert "20 days" in r.reasons[0].text


def test_exactly_minimum_history_is_enough(rules):
    assert run(series(n_days=21), rules).status is Status.GO


def test_insufficient_with_gappy_recent_week(rules):
    # only 3 of the last 7 days scored (today among them); min_recent_days is 4
    r = run(series(scored=lambda i: i >= 7 or i in (0, 1, 2)), rules)
    assert r.status is Status.INSUFFICIENT


def test_missing_sleep_is_noted_not_penalised(rules):
    days = series(asleep=lambda i: None if i < 2 else 470.0)
    r = run(days, rules)
    assert r.status is Status.GO
    assert {"sleep_last", "sleep_3n"} <= checks(r, Level.INFO)


def test_unscored_days_in_baseline_are_skipped(rules):
    r = run(series(scored=lambda i: i % 9 != 4), rules)
    assert r.status is Status.GO


# --- end to end with the WHOOP fixtures ---------------------------------------------------


@pytest.fixture
def fixture_db(fixtures, tmp_path):
    fake = FakeWhoop(fixtures)
    store = TokenStore.for_athlete(tmp_path, "me")
    store.save(
        Token(
            access_token="access-1",
            refresh_token="refresh-1",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
    )
    http = fake.client()
    auth = WhoopAuth("cid", "test-secret", "https://example.invalid/cb", store, http)
    db = Database()
    WhoopIngest(
        db,
        WhoopClient(auth, http, sleep=lambda s: None),
        "me",
        ZoneInfo("Europe/Brussels"),
        now=lambda: datetime(2026, 12, 1, 6, tzinfo=UTC),
    ).sync(backfill_days=200)
    return db


def test_fixture_stress_block_is_flagged(fixture_db, rules):
    days = WhoopRecoverySource(fixture_db).fetch("me", date(2026, 9, 1), date(2026, 11, 30))
    before = evaluate("me", date(2026, 11, 20), days, rules)
    during = evaluate("me", date(2026, 11, 29), days, rules)
    pending = evaluate("me", date(2026, 11, 30), days, rules)
    early = evaluate("me", date(2026, 9, 15), days, rules)
    assert before.status is Status.GO
    assert during.status is Status.TALK_TO_COACH
    assert "hrv" in checks(during, Level.TALK)
    assert pending.status is Status.INSUFFICIENT  # recovery still PENDING_SCORE
    assert early.status is Status.INSUFFICIENT  # two weeks of history only


def test_status_row_is_stored_and_replaced(fixture_db, rules):
    days = WhoopRecoverySource(fixture_db).fetch("me", date(2026, 9, 1), date(2026, 11, 30))
    for _ in range(2):
        r = evaluate("me", date(2026, 11, 29), days, rules)
        fixture_db.upsert("daily_readiness", [{**r.to_row(), "computed_at": datetime.now(UTC)}])
    (row,) = fixture_db.query("SELECT * FROM daily_readiness")
    assert row["status"] == "talk to coach"
    assert row["rule_version"] == rules.rule_version
    assert row["reasons"][0].startswith("talk: ")
    assert json.loads(row["metrics"])["hrv"]["z"] < -2


def test_rules_file_has_documented_defaults(repo):
    data = yaml.safe_load((repo / "config" / "rules.yaml").read_text())
    assert data["history"]["min_days"] == 21


def test_sleep_need_basis_from_rules(rules):
    # Total need inflated by debt and strain; baseline need is what the athlete needs.
    days = [
        d.model_copy(update={"sleep_need_min": 570.0, "sleep_need_baseline_min": 460.0})
        for d in series(asleep=lambda i: 470.0)
    ]
    assert rules.sleep.need_basis.value == "baseline"
    r = run(days, rules)
    assert r.status is Status.GO
    assert any("of 7h40 needed" in t for t in r.reason_texts())

    data = rules.model_dump()
    data["sleep"]["need_basis"] = "total"
    r = run(days, Rules.model_validate(data))
    assert r.status is Status.CAUTION  # 470/570 = 82% < 85%
    assert any("of 9h30 needed" in t for t in r.reason_texts())


def test_baseline_need_is_ingested(fixture_db):
    (row,) = fixture_db.query(
        "SELECT need_min, need_baseline_min FROM whoop_daily WHERE wake_date = '2026-11-20'"
    )
    assert row["need_baseline_min"] == 450  # fixture baseline_milli
    (day,) = WhoopRecoverySource(fixture_db).fetch("me", date(2026, 11, 20), date(2026, 11, 20))
    assert day.sleep_need_baseline_min == 450


def test_existing_database_gains_baseline_column(tmp_path):
    import duckdb

    path = tmp_path / "old.duckdb"
    con = duckdb.connect(str(path))
    con.execute(
        "CREATE TABLE whoop_sleep (athlete_id VARCHAR, sleep_id VARCHAR, cycle_id BIGINT, "
        "start_at TIMESTAMPTZ, end_at TIMESTAMPTZ, timezone_offset VARCHAR, "
        "wake_date DATE, nap BOOLEAN, score_state VARCHAR, asleep_min DOUBLE, "
        "need_min DOUBLE, PRIMARY KEY (athlete_id, sleep_id))"
    )
    con.close()
    with Database(path) as db:
        assert db.query("SELECT need_baseline_min FROM whoop_daily") == []
