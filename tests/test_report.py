"""Phase 12: weekly coach report."""

from datetime import UTC, date, datetime, timedelta

import pytest
import yaml

from readiness.app.fixtures import fixture_database, fixture_roster
from readiness.cli import main
from readiness.config import Athlete, load_rules
from readiness.model.rating import set_rating
from readiness.report import (
    build_report,
    build_week,
    ensure_weekly_report,
    last_full_week,
    report_path,
    write_report,
)
from readiness.storage.db import Database

WEEK = date(2026, 11, 23)  # the fixture's last full week (Monday)
NOW = datetime(2026, 11, 30, 6, tzinfo=UTC)


@pytest.fixture
def rules(repo):
    return load_rules(repo / "config" / "rules.yaml")


@pytest.fixture
def db():
    return fixture_database("me")


def roster():
    return {a.id: a for a in fixture_roster()}


@pytest.mark.parametrize(
    ("today", "monday"),
    [
        (date(2026, 11, 30), date(2026, 11, 23)),  # Monday: the week just ended
        (date(2026, 12, 2), date(2026, 11, 23)),
        (date(2026, 11, 29), date(2026, 11, 16)),  # Sunday: that week is not over
    ],
)
def test_last_full_week(today, monday):
    assert last_full_week(today) == monday


def test_overreached_rider_week(db, rules):
    w = build_week(db, roster()["rider_b"], rules, WEEK + timedelta(days=3))  # any day works
    assert w.start == WEEK and w.end == date(2026, 11, 29) and len(w.days) == 7
    assert w.rating.rating == "red"
    assert w.feel_sessions == 7 and w.rough == 5
    flags = " | ".join(w.flags)
    for part in ("talk-to-coach days", "your rating: concern", "above the 4-week average"):
        assert part in flags
    assert "high risk" in flags and "Club race" in flags


def test_injured_rider_and_rider_without_intervals(db, rules):
    c = build_week(db, roster()["rider_c"], rules, WEEK)
    [(case, n)] = c.health
    assert case.category == "INJURED" and n == 3  # since Friday 27 Nov
    me = build_week(db, roster()["me"], rules, WEEK)
    assert me.power is None and me.next_race is None and not me.load.available
    assert "4 talk-to-coach days" in me.flags


def test_quiet_week_has_no_flags(db, rules):
    assert build_week(db, roster()["rider_a"], rules, WEEK).flags == []


def test_report_orders_and_escapes(db, rules):
    a = roster()
    db.upsert(
        "intervals_message",
        [
            {
                "athlete_id": "rider_a",
                "message_id": 1,
                "activity_id": "x",
                "created_at": datetime(2026, 11, 25, 9, tzinfo=UTC),
                "author": "Rider A",
                "by_athlete": True,
                "content": "<script>alert(1)</script> & more",
            }
        ],
    )
    set_rating(db, "rider_a", WEEK, "green", "<b>fine</b>", NOW)
    html = build_report(db, list(a.values()), rules, WEEK, NOW)
    assert (
        "<script>alert" not in html and "&lt;script&gt;alert(1)&lt;/script&gt; &amp; more" in html
    )
    assert "&lt;b&gt;fine&lt;/b&gt;" in html
    assert html.index("<h2>Rider B</h2>") < html.index("<h2>Rider A</h2>")  # most flags first
    assert "Weekly coach report · 23 Nov to 29 Nov 2026" in html
    assert "<link" not in html and "<script" not in html  # self-contained


def test_write_and_ensure_once_per_week(db, rules, tmp_path):
    athletes = list(roster().values())
    path = write_report(db, athletes, rules, WEEK, tmp_path, NOW)
    assert path == tmp_path / "reports" / "week-2026-11-23.html" and path.exists()
    assert not list(path.parent.glob("*.tmp"))
    path.unlink()
    assert ensure_weekly_report(db, athletes, rules, tmp_path, NOW) == path
    assert ensure_weekly_report(db, athletes, rules, tmp_path, NOW + timedelta(days=1)) is None
    nxt = ensure_weekly_report(db, athletes, rules, tmp_path, NOW + timedelta(days=7))
    assert nxt == report_path(tmp_path, date(2026, 11, 30))
    assert ensure_weekly_report(db, [], rules, tmp_path, NOW) is None


def test_cli_report(tmp_path, monkeypatch, repo):
    monkeypatch.chdir(tmp_path)
    athletes = tmp_path / "athletes.yaml"
    athletes.write_text(
        yaml.safe_dump({"athletes": [Athlete(id="me", display_name="Me").model_dump(mode="json")]})
    )
    monkeypatch.setenv("READINESS_ATHLETES_FILE", str(athletes))
    monkeypatch.setenv("READINESS_RULES_FILE", str(repo / "config" / "rules.yaml"))
    monkeypatch.setenv("READINESS_DATA_DIR", str(tmp_path / "data"))
    assert main(["report"]) == 1  # no database yet
    Database(tmp_path / "data" / "readiness.duckdb").close()
    assert main(["report", "--athlete", "nobody"]) == 2
    assert main(["report", "--week", "2026-11-25"]) == 0
    out = tmp_path / "data" / "reports" / "week-2026-11-23.html"
    assert "<h2>Me</h2>" in out.read_text()
