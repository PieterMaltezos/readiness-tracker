"""Phase 9: the coach's weekly rating."""

from datetime import UTC, date, datetime

import pytest

from readiness.app.data import load, load_team
from readiness.app.fixtures import FIXTURE_AS_OF, fixture_database, fixture_roster
from readiness.config import load_rules
from readiness.model.rating import (
    NOTE_MAX,
    clear_rating,
    latest,
    ratings,
    set_rating,
    week_start,
)
from readiness.storage.db import Database

NOW = datetime(2026, 12, 2, 20, tzinfo=UTC)


@pytest.fixture
def rules(repo):
    return load_rules(repo / "config" / "rules.yaml")


def test_week_starts_on_monday():
    assert week_start(date(2026, 12, 2)) == date(2026, 11, 30)  # Wednesday
    assert week_start(date(2026, 11, 30)) == date(2026, 11, 30)
    assert week_start(date(2026, 12, 6)) == date(2026, 11, 30)  # Sunday


def test_set_replace_and_clear():
    db = Database()
    set_rating(db, "a", date(2026, 12, 2), "amber", "  watch sleep  ", NOW)
    set_rating(db, "a", date(2026, 12, 4), "red", "", NOW)  # same week: replaces
    [r] = ratings(db, "a", date(2026, 11, 1), date(2026, 12, 31))
    assert (r.week_start, r.rating, r.note) == (date(2026, 11, 30), "red", None)
    assert r.icon == "🔴" and r.label == "Concern"
    clear_rating(db, "a", date(2026, 12, 6))
    assert ratings(db, "a", date(2026, 11, 1), date(2026, 12, 31)) == []


def test_note_is_trimmed_and_kept():
    db = Database()
    r = set_rating(db, "a", date(2026, 12, 2), "green", "  ok \n", NOW)
    assert r.note == "ok"


@pytest.mark.parametrize(
    ("rating", "note"), [("blue", None), ("GREEN", None), ("green", "x" * (NOTE_MAX + 1))]
)
def test_bad_input_is_refused(rating, note):
    db = Database()
    with pytest.raises(ValueError):
        set_rating(db, "a", date(2026, 12, 2), rating, note, NOW)
    assert db.count("coach_rating") == 0


def test_database_refuses_unknown_rating():
    db = Database()
    with pytest.raises(Exception, match="(?i)check"):
        db.upsert(
            "coach_rating",
            [
                dict(
                    athlete_id="a", week_start=date(2026, 11, 30), rating="x", note=None, set_at=NOW
                )
            ],
        )


def test_latest_falls_back_to_last_week_only():
    db = Database()
    set_rating(db, "a", date(2026, 11, 16), "green", None, NOW)
    assert latest(db, "a", date(2026, 11, 22)).rating == "green"  # same week
    assert latest(db, "a", date(2026, 11, 29)).rating == "green"  # the week after
    assert latest(db, "a", date(2026, 11, 30)) is None  # two weeks on: stale
    set_rating(db, "a", date(2026, 11, 23), "amber", None, NOW)
    assert latest(db, "a", date(2026, 11, 29)).rating == "amber"
    assert latest(db, "b", date(2026, 11, 29)) is None


def test_ratings_are_per_athlete():
    db = Database()
    set_rating(db, "a", date(2026, 12, 2), "green", None, NOW)
    set_rating(db, "b", date(2026, 12, 2), "red", None, NOW)
    assert [r.rating for r in ratings(db, "b", date(2026, 11, 30), date(2026, 12, 6))] == ["red"]


def test_rating_never_changes_the_daily_status(rules):
    db = fixture_database("me")
    roster = {a.id: a for a in fixture_roster()}
    before = load(db, roster["rider_a"], rules, FIXTURE_AS_OF)
    set_rating(db, "rider_a", FIXTURE_AS_OF, "red", "test", NOW)
    after = load(db, roster["rider_a"], rules, FIXTURE_AS_OF)
    assert after.today.status is before.today.status
    assert [p.status for p in after.trends] == [p.status for p in before.trends]
    assert after.this_week.rating.rating == "red"


def test_week_views_with_fixtures(rules):
    db = fixture_database("me")
    me = next(a for a in fixture_roster() if a.id == "me")
    d = load(db, me, rules, FIXTURE_AS_OF)
    assert len(d.weeks) == 8
    assert d.this_week.start == date(2026, 11, 23)
    assert d.this_week.rating is None
    by_start = {w.start: w for w in d.weeks}
    assert by_start[date(2026, 11, 16)].rating.note.startswith("HRV drifting")
    assert sum(by_start[date(2026, 11, 16)].statuses.values()) == 7
    assert sum(d.this_week.statuses.values()) == 7  # Sunday: the full week so far
    assert sum(sum(w.statuses.values()) for w in d.weeks) == len(d.trends)


def test_team_rows_carry_the_rating(rules):
    db = fixture_database("me")
    rows = {r.athlete.id: r for r in load_team(db, fixture_roster(), rules, FIXTURE_AS_OF)}
    assert rows["rider_b"].rating.rating == "red" and rows["rider_b"].rating_is_current
    assert rows["me"].rating.rating == "amber" and not rows["me"].rating_is_current
    assert rows["rider_a"].rating is None
