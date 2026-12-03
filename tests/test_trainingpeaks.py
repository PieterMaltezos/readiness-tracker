import json
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from readiness.sources.base import Intensity, PlanSource
from readiness.sources.trainingpeaks import (
    FeedError,
    TrainingPeaksPlanSource,
    estimate_intensity,
    fetch_feed,
    parse_feed,
    store_feed,
)
from readiness.storage.db import Database

TZ = ZoneInfo("Europe/Brussels")
DAY1 = datetime(2026, 11, 30, 5, 0, tzinfo=UTC)
DAY2 = datetime(2026, 12, 1, 5, 0, tzinfo=UTC)


@pytest.fixture
def feeds(fixtures):
    d = fixtures / "trainingpeaks"
    return (
        (d / "feed_2026-11-30.ics").read_bytes(),
        (d / "feed_2026-12-01.ics").read_bytes(),
        json.loads((d / "expected_changes.json").read_text()),
    )


def ics(*events: str) -> bytes:
    body = "\r\n".join(events)
    return (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//t//t//EN\r\n" + body + "\r\nEND:VCALENDAR\r\n"
    ).encode()


def vevent(uid, start, summary="Ride", desc=None, end=None, status=None):
    lines = ["BEGIN:VEVENT", f"UID:{uid}", "DTSTAMP:20261130T000000Z", start, f"SUMMARY:{summary}"]
    if end:
        lines.append(end)
    if desc:
        lines.append(f"DESCRIPTION:{desc}")
    if status:
        lines.append(f"STATUS:{status}")
    lines.append("END:VEVENT")
    return "\r\n".join(lines)


# --- parsing -------------------------------------------------------------------------


def test_parses_fixture_feed(feeds):
    events = parse_feed(feeds[0], TZ)
    assert len(events) == 20
    vo2 = next(e for e in events if e.title.startswith("Bike: VO2max"))
    assert vo2.date == date(2026, 11, 25)
    assert vo2.duration_min == 90
    assert vo2.intensity_est is Intensity.HARD
    assert "\n" in vo2.description  # line breaks and escaped commas decoded
    assert "," in vo2.description


def test_timed_events_use_local_date_and_dtend_duration():
    feed = ics(vevent("a", "DTSTART:20261130T233000Z", end="DTEND:20261201T003000Z"))
    (e,) = parse_feed(feed, TZ)
    assert e.date == date(2026, 12, 1)  # 00:30 in Brussels
    assert e.duration_min == 60


def test_planned_time_and_tss_from_description():
    feed = ics(vevent("a", "DTSTART;VALUE=DATE:20261202", desc="Planned Time: 2:15:00\\nTSS: 142"))
    (e,) = parse_feed(feed, TZ)
    assert e.duration_min == 135 and e.planned_tss == 142


def test_missing_duration_and_tss_are_none():
    (e,) = parse_feed(ics(vevent("a", "DTSTART;VALUE=DATE:20261202")), TZ)
    assert e.duration_min is None and e.planned_tss is None


def test_cancelled_and_malformed_events_skipped():
    feed = ics(
        vevent("a", "DTSTART;VALUE=DATE:20261202", status="CANCELLED"),
        "BEGIN:VEVENT\r\nSUMMARY:no uid\r\nDTSTART;VALUE=DATE:20261202\r\nEND:VEVENT",
        vevent("b", "DTSTART;VALUE=DATE:20261203"),
    )
    assert [e.uid for e in parse_feed(feed, TZ)] == ["b"]


def test_garbage_is_a_feed_error():
    with pytest.raises(FeedError):
        parse_feed(b"<html>login</html>", TZ)


# --- intensity -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "desc", "expected"),
    [
        ("Bike: VO2max 5x4min", "5x4min @ 115-120% FTP, 4min easy between", Intensity.HARD),
        ("Bike: Threshold 2x20", "2x20min @ 95-100% FTP.", Intensity.HARD),
        ("Race: Local crit", "", Intensity.HARD),
        ("Bike", "3x10min at 100% FTP", Intensity.HARD),  # numbers alone
        ("Bike: Sweet Spot 3x15", "3x15min @ 88-93% FTP", Intensity.MODERATE),
        ("Tempo ride", "", Intensity.MODERATE),
        ("Strength", "Gym session", Intensity.MODERATE),
        ("Endurance", "2h with 2x20 at 88%", Intensity.MODERATE),  # numbers beat "endurance"
        ("Bike: Endurance Z2", "65-75% FTP", Intensity.EASY),
        ("Bike: Recovery Spin", "Z1 only", Intensity.EASY),
        ("Day Off", "Rest day.", Intensity.EASY),
        ("Run: Easy", "Conversational pace.", Intensity.EASY),
        ("Workout", "", Intensity.UNKNOWN),
        ("Bike", "See notes from coach", Intensity.UNKNOWN),
        ("Kick-off meeting", "", Intensity.UNKNOWN),
        ("Bike", "Test new saddle", Intensity.UNKNOWN),
    ],
)
def test_intensity(title, desc, expected):
    assert estimate_intensity(title, desc, None) is expected


# --- history and change detection ---------------------------------------------------------


def test_second_snapshot_detects_moves_and_removals(feeds):
    f1, f2, expected = feeds
    db = Database()
    r1 = store_feed(db, "me", f1, TZ, now=DAY1)
    assert len(r1.added) == 20 and not (r1.moved or r1.removed)
    r2 = store_feed(db, "me", f2, TZ, now=DAY2)
    assert r2.moved == expected["moved"]
    assert r2.removed == expected["removed"]
    assert r2.added == expected["added"]
    assert not r2.changed and not r2.restored

    (left,) = expected["left_window"]
    row = db.query("SELECT * FROM planned_session WHERE uid = ?", [left])[0]
    assert row["removed_at"] is None, "dropping out of the window is not a removal"

    hist = db.query("SELECT change, count(*) AS n FROM planned_session_history GROUP BY 1")
    assert {h["change"]: h["n"] for h in hist} == {"added": 21, "moved": 1, "removed": 1}
    moved = db.query("SELECT * FROM planned_session_history WHERE change = 'moved'")[0]
    assert (moved["date"] - moved["previous_date"]).days == 2


def test_resync_same_feed_is_idempotent(feeds):
    db = Database()
    store_feed(db, "me", feeds[0], TZ, now=DAY1)
    r = store_feed(db, "me", feeds[0], TZ, now=DAY1.replace(hour=6))
    assert not (r.added or r.moved or r.changed or r.removed)
    assert db.count("planned_session") == 20
    assert db.count("planned_session_history") == 20


def test_changed_content_and_restore():
    db = Database()
    a = vevent("a", "DTSTART;VALUE=DATE:20261202", "Endurance")
    b = vevent("b", "DTSTART;VALUE=DATE:20261203", "Tempo")
    store_feed(db, "me", ics(a, b), TZ, now=DAY1)
    a2 = vevent("a", "DTSTART;VALUE=DATE:20261202", "VO2max")
    r = store_feed(db, "me", ics(a2), TZ, now=DAY2)
    assert r.changed == ["a"] and r.removed == ["b"]
    assert (
        TrainingPeaksPlanSource(db)
        .fetch("me", date(2026, 12, 2), date(2026, 12, 2))[0]
        .intensity_est
        is Intensity.HARD
    )
    r = store_feed(db, "me", ics(a2, b), TZ, now=DAY2.replace(hour=9))
    assert r.restored == ["b"]
    assert len(TrainingPeaksPlanSource(db).fetch("me", date(2026, 12, 1), date(2026, 12, 9))) == 2


def test_empty_feed_does_not_remove_everything(feeds):
    db = Database()
    store_feed(db, "me", feeds[0], TZ, now=DAY1)
    r = store_feed(db, "me", ics(), TZ, now=DAY2)
    assert r.removed == []
    assert (
        db.query("SELECT count(*) AS n FROM planned_session WHERE removed_at IS NOT NULL")[0]["n"]
        == 0
    )


def test_window_edges_are_not_removals():
    db = Database()
    # as_of 2026-12-01: window 11-26..12-15, removal checked only 11-27..12-14
    edge_lo = vevent("lo", "DTSTART;VALUE=DATE:20261126")
    edge_hi = vevent("hi", "DTSTART;VALUE=DATE:20261215")
    keep = vevent("k", "DTSTART;VALUE=DATE:20261202")
    store_feed(db, "me", ics(edge_lo, edge_hi, keep), TZ, now=DAY1)
    r = store_feed(db, "me", ics(keep), TZ, now=DAY2)
    assert r.removed == []


def test_athletes_do_not_mix(feeds):
    db = Database()
    store_feed(db, "me", feeds[0], TZ, now=DAY1)
    store_feed(db, "rider2", feeds[1], TZ, now=DAY2)  # same UIDs, different athlete
    assert db.count("planned_session", "me") == 20
    me = db.query(
        "SELECT count(*) AS n FROM planned_session WHERE athlete_id='me' AND removed_at IS NOT NULL"
    )[0]["n"]
    assert me == 0


def test_plan_source_protocol_and_hides_removed(feeds):
    db = Database()
    src = TrainingPeaksPlanSource(db)
    assert isinstance(src, PlanSource)
    store_feed(db, "me", feeds[0], TZ, now=DAY1)
    store_feed(db, "me", feeds[1], TZ, now=DAY2)
    uids = {s.uid for s in src.fetch("me", date(2026, 11, 1), date(2026, 12, 31))}
    assert feeds[2]["removed"][0] not in uids
    assert feeds[2]["added"][0] in uids


# --- fetch ------------------------------------------------------------------------------


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_fetch_converts_webcal_and_retries_5xx(feeds):
    calls = []

    def handler(req):
        calls.append(req)
        if len(calls) == 1:
            return httpx.Response(503)
        return httpx.Response(200, content=feeds[0])

    body = fetch_feed(
        "webcal://feed.example.invalid/secret.ics", _client(handler), sleep=lambda s: None
    )
    assert body == feeds[0]
    assert calls[0].url.scheme == "https"


def test_fetch_errors_never_contain_the_url():
    secret_url = "https://feed.example.invalid/SECRET-TOKEN.ics"
    with pytest.raises(FeedError) as exc:
        fetch_feed(secret_url, _client(lambda r: httpx.Response(404)), sleep=lambda s: None)
    assert "SECRET" not in str(exc.value)
    with pytest.raises(FeedError, match="not an iCalendar"):
        fetch_feed(
            secret_url, _client(lambda r: httpx.Response(200, text="<html>")), sleep=lambda s: None
        )


# --- patterns seen in a real coach's feed (synthetic copies) -----------------------------


@pytest.mark.parametrize(
    ("title", "desc", "expected"),
    [
        ('Bike: Z5S (3 sets 9 x 30"-15")', "15' @ Z1\n30\" @ Z5", Intensity.HARD),
        ("Bike: Z4 (5 x 4')", "", Intensity.HARD),
        ('Bike: Z4-Z5S (4 x 30"/3\'/30")', "", Intensity.HARD),
        ("Bike: Z2 (90') Fatmax", "rijden aan een hoger tempo", Intensity.EASY),
        ("Bike: Fatmax", "90' @ Fatmax, rustig, in een hoger tempo", Intensity.EASY),
        ("Bike: Z2U kracht (7 x 5') lage cadans - Heat", "5' @ Z2U", Intensity.EASY),
        ("Bike: Hersteltraining", "60' @ Z1", Intensity.EASY),
        ("Day Off: Rustdag", "", Intensity.EASY),
        ("C: Local race (Elite 3)", "", Intensity.HARD),
        ("A: Championship", "", Intensity.HARD),
        ("Bike: Zone 3 steady", "", Intensity.MODERATE),
    ],
)
def test_intensity_coach_patterns(title, desc, expected):
    assert estimate_intensity(title, desc, None) is expected


COMPLETED = (
    "Workout type: Bike\\nUitleg\\, rustig.\\nPlanned Time: 1:30\\nActual Time: 1:24\\n"
    "Actual Distance: 41.2 km\\nSpeed: 29.4 km/h\\n"
)
PLANNED = "Workout type: Bike\\nUitleg\\, rustig.\\nPlanned Time: 1:30\\n"


def test_actuals_are_split_from_the_plan():
    feed = ics(vevent("a", "DTSTART:20261130T064008", "Bike: Z2 (90') Fatmax", desc=COMPLETED))
    (e,) = parse_feed(feed, TZ)
    assert e.completed and e.actual_duration_min == 84
    assert e.duration_min == 90  # H:MM planned time
    assert "Actual" not in e.description and "Speed" not in e.description
    assert e.sport == "Bike"
    assert e.date == date(2026, 11, 30)  # floating time read as local


def test_completing_a_session_is_not_a_plan_change():
    db = Database()
    store_feed(
        db,
        "me",
        ics(vevent("a", "DTSTART;VALUE=DATE:20261201", "Bike: Z2", desc=PLANNED)),
        TZ,
        now=DAY1,
    )
    r = store_feed(
        db,
        "me",
        ics(vevent("a", "DTSTART;VALUE=DATE:20261201", "Bike: Z2", desc=COMPLETED)),
        TZ,
        now=DAY2,
    )
    assert not r.changed
    row = db.query("SELECT * FROM planned_session WHERE uid = 'a'")[0]
    assert row["completed"] and row["actual_duration_min"] == 84


def test_races_far_ahead_are_kept_and_never_removed_by_window_logic():
    db = Database()
    race = vevent("race", "DTSTART;VALUE=DATE:20270301", "C: Local race")
    keep = vevent("k", "DTSTART;VALUE=DATE:20261202")
    store_feed(db, "me", ics(race, keep), TZ, now=DAY1)
    r = store_feed(db, "me", ics(keep), TZ, now=DAY2)  # race absent today
    assert r.removed == []  # outside the window: unknown, not removed


@pytest.mark.parametrize(
    ("title", "desc", "tags"),
    [
        ("Bike: Z2U (4 x 10') Heat", "", ["heat"]),
        ("Bike: Z2U piramide - Heat", "", ["heat"]),
        ("Bike: Z2 heat clamp (38,5°C) - Heat", "", ["heat"]),
        ("Bike: Z2U kracht lage cadans - Heat", "Hittesessie (HP), indoor", ["heat"]),
        ("Bike: Hittetraining Z2", "", ["heat"]),
        ("Bike: Z2 (120') Fatmax", "Buiten, los van je hittesessie.", []),  # real false positive
        ("Bike: Z2", "Breng je kerntemperatuur naar 38,5°C", []),
        ("Bike: Z2 (90') Fatmax", "Drink extra when riding in the heat", []),
        ("Bike: Z4 (5 x 4')", "", []),
    ],
)
def test_session_tags(title, desc, tags):
    from readiness.sources.trainingpeaks import session_tags

    assert session_tags(title, desc) == tags


def test_heat_is_a_tag_not_an_intensity():
    db = Database()
    store_feed(
        db,
        "me",
        ics(vevent("h", "DTSTART;VALUE=DATE:20261202", "Bike: Z2U (4 x 10') Heat")),
        TZ,
        now=DAY1,
    )
    (s,) = TrainingPeaksPlanSource(db).fetch("me", date(2026, 12, 2), date(2026, 12, 2))
    assert s.intensity_est is Intensity.EASY
    assert s.tags == ["heat"]


def test_old_database_gets_tags_column(tmp_path):
    import duckdb

    path = tmp_path / "old.duckdb"
    con = duckdb.connect(str(path))
    con.execute(
        "CREATE TABLE planned_session (athlete_id VARCHAR, uid VARCHAR, date DATE, "
        "title VARCHAR, description VARCHAR, duration_min DOUBLE, planned_tss DOUBLE, "
        "intensity_est VARCHAR, sport VARCHAR, completed BOOLEAN, "
        "actual_duration_min DOUBLE, first_seen_at TIMESTAMPTZ, "
        "last_seen_at TIMESTAMPTZ, removed_at TIMESTAMPTZ, "
        "PRIMARY KEY (athlete_id, uid))"
    )
    con.close()
    with Database(path) as db:
        cols = {
            r["column_name"]
            for r in db.query(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'planned_session'"
            )
        }
    assert "tags" in cols
