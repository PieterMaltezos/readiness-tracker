"""Phase 6: intervals.icu note, morning job, schedule files, failure alerts."""

import plistlib
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fake_intervals import FakeIntervals
from fake_whoop import FakeWhoop

from readiness.config import Athlete, Settings, load_rules
from readiness.jobs import schedule
from readiness.jobs.morning import JobError, MorningJob, single_instance
from readiness.notify.base import DailyNote, Notifier
from readiness.notify.intervals_note import IntervalsNoteNotifier, external_id, render
from readiness.notify.local import alert_failure, clear_failure
from readiness.sources.whoop import Token, TokenStore
from readiness.storage.db import Database

DAY = date(2026, 12, 3)


def note(status="go", reasons=("HRV normal",), day=DAY, athlete="me"):
    return DailyNote(
        athlete_id=athlete, date=day, status=status, reasons=list(reasons), rule_version="0.2.0"
    )


@pytest.fixture
def icu():
    return FakeIntervals()


def notifier(icu, db=None):
    http = httpx.Client(transport=httpx.MockTransport(icu.handler))
    return IntervalsNoteNotifier(db or Database(), icu.key, "i999", http, sleep=lambda s: None)


# --- note -----------------------------------------------------------------------------


def test_render_has_status_in_title_and_reasons_in_body():
    title, body = render(note("caution", ["HRV below normal (z -1.4)", "Short night"]))
    assert title == "🟠 Readiness: Caution"
    assert body.splitlines()[:2] == ["- HRV below normal (z -1.4)", "- Short night"]
    assert "Advisory only" in body


def test_creates_one_note_then_updates_it(icu):
    n = notifier(icu)
    assert isinstance(n, Notifier)
    eid = n.publish(note("insufficient data", ["Today's recovery is not scored yet"]))
    assert len(icu.events) == 1
    ev = icu.events[eid]
    assert ev["category"] == "NOTE" and ev["start_date_local"] == "2026-12-03T00:00:00"
    assert ev["external_id"] == external_id("me", DAY)
    assert n.publish(note("go")) == eid
    assert len(icu.events) == 1
    assert icu.events[eid]["name"] == "🟢 Readiness: Go"


def test_unchanged_note_is_not_rewritten(icu):
    n = notifier(icu)
    n.publish(note())
    icu.calls.clear()
    n.publish(note())
    assert ("PUT", f"/api/v1/athlete/i999/events/{next(iter(icu.events))}") not in icu.calls


def test_finds_its_note_after_losing_the_database(icu):
    notifier(icu).publish(note("caution"))
    notifier(icu, Database()).publish(note("go"))  # fresh DB: no remembered id
    assert len(icu.events) == 1


def test_never_touches_other_notes(icu):
    coach = icu.add(
        category="NOTE",
        start_date_local="2026-12-03T00:00:00",
        name="Coach: easy week",
        description="keep it Z2",
    )
    mine = icu.add(
        category="NOTE",
        start_date_local="2026-12-03T00:00:00",
        name="My note",
        external_id="something-else",
    )
    workout = icu.add(
        category="WORKOUT",
        start_date_local="2026-12-03T00:00:00",
        name="Z2",
        external_id=external_id("me", DAY),
    )
    before = {k: dict(v) for k, v in icu.events.items()}
    notifier(icu).publish(note())
    for eid in (coach, mine, workout):
        assert icu.events[eid] == before[eid]
    assert len(icu.events) == 4


def test_deleted_note_is_recreated(icu):
    n = notifier(icu)
    eid = n.publish(note())
    del icu.events[eid]
    assert n.publish(note()) != eid
    assert len(icu.events) == 1


def test_bad_key_and_outage_raise(icu):
    from readiness.notify.intervals_note import IntervalsError

    wrong = IntervalsNoteNotifier(
        Database(),
        "wrong",
        "i999",
        httpx.Client(transport=httpx.MockTransport(icu.handler)),
        sleep=lambda s: None,
    )
    with pytest.raises(IntervalsError, match="refused the API key") as exc:
        wrong.publish(note())
    assert "wrong" not in str(exc.value)
    icu.fail_next = [503, 503, 503]
    with pytest.raises(IntervalsError, match="503"):
        notifier(icu).publish(note())


def test_athletes_get_separate_notes(icu):
    n = notifier(icu)
    n.publish(note(athlete="me"))
    n.publish(note(athlete="rider2"))
    assert len(icu.events) == 2


# --- morning job ------------------------------------------------------------------------


class Clock:
    def __init__(self, start):
        self.t = start
        self.slept = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.slept += s
        self.t += timedelta(seconds=s)


@pytest.fixture
def setup(fixtures, tmp_path, monkeypatch, repo):
    whoop = FakeWhoop(fixtures)
    icu = FakeIntervals()
    feed = (fixtures / "trainingpeaks" / "feed_2026-11-30.ics").read_bytes()

    def handler(req):
        host = req.url.host
        if host == "api.prod.whoop.com":
            return whoop.handler(req)
        if host == "intervals.icu":
            return icu.handler(req)
        if host == "feed.example.invalid":
            return httpx.Response(200, content=feed)
        return httpx.Response(404)

    monkeypatch.setenv("READINESS_ATHLETE_ME__TP_ICS_URL", "https://feed.example.invalid/x.ics")
    monkeypatch.setenv("READINESS_ATHLETE_ME__INTERVALS_ATHLETE_ID", "i999")
    settings = Settings(
        data_dir=tmp_path,
        whoop_client_id="cid",
        whoop_client_secret="test-secret",
        intervals_api_key=icu.key,
        morning_poll_minutes=10,
        morning_wait_minutes=60,
    )
    TokenStore.for_athlete(tmp_path, "me").save(
        Token(
            access_token="access-1",
            refresh_token="refresh-1",
            expires_at=datetime(2026, 12, 31, tzinfo=UTC),
        )
    )
    athlete = Athlete(
        id="me",
        display_name="Me",
        recovery_source="whoop",
        plan_source="trainingpeaks_ics",
        notifier="intervals_note",
    )
    http = httpx.Client(transport=httpx.MockTransport(handler))
    rules = load_rules(repo / "config" / "rules.yaml")
    return whoop, icu, settings, athlete, http, rules


def job(setup, start):
    whoop, icu, settings, athlete, http, rules = setup
    clock = Clock(start)
    db = Database()
    return MorningJob(settings, rules, db, http, now=clock.now, sleep=clock.sleep), clock, db


def test_morning_run_publishes_note(setup):
    whoop, icu, *_, athlete, _, _ = setup
    j, clock, db = job(setup, datetime(2026, 11, 29, 6, 30, tzinfo=UTC))
    run = j.run_athlete(athlete)
    assert run.ok, run.errors
    assert run.status == "talk to coach" and run.waited_min == 0
    (ev,) = icu.events.values()
    assert ev["name"] == "🔴 Readiness: Talk to coach"
    assert "HRV" in ev["description"]
    assert db.count("daily_readiness") == 1
    assert db.count("planned_session") == 20


def test_waits_for_scoring_then_gives_up(setup):
    whoop, icu, settings, athlete, *_ = setup
    j, clock, db = job(setup, datetime(2026, 11, 30, 6, 30, tzinfo=UTC))  # PENDING_SCORE
    run = j.run_athlete(athlete)
    assert run.ok
    assert run.waited_min == settings.morning_wait_minutes
    assert clock.slept == settings.morning_wait_minutes * 60
    assert run.status == "insufficient data"
    (ev,) = icu.events.values()
    assert "not scored yet" in ev["description"]


def test_waits_until_recovery_is_scored(setup):
    whoop, icu, settings, athlete, *_ = setup
    pending = next(
        r
        for i in range(4)
        for r in whoop.page("recovery", i)["records"]
        if r["score_state"] == "PENDING_SCORE"
    )
    j, clock, db = job(setup, datetime(2026, 11, 30, 6, 30, tzinfo=UTC))
    real_sleep = clock.sleep

    def sleep_then_score(s):
        real_sleep(s)
        if clock.slept >= 20 * 60:  # scored after 20 minutes
            whoop.overrides[("recovery", pending["cycle_id"])] = {
                **pending,
                "score_state": "SCORED",
                "score": {
                    "user_calibrating": False,
                    "recovery_score": 40.0,
                    "resting_heart_rate": 53.0,
                    "hrv_rmssd_milli": 41.0,
                },
            }

    j.sleep = sleep_then_score
    run = j.run_athlete(athlete)
    assert run.waited_min == 20
    assert run.status != "insufficient data"
    assert len(icu.events) == 1


def test_second_run_same_day_updates_not_duplicates(setup):
    whoop, icu, settings, athlete, http, rules = setup
    clock = Clock(datetime(2026, 11, 29, 6, 30, tzinfo=UTC))
    db = Database()
    for _ in range(2):
        MorningJob(settings, rules, db, http, now=clock.now, sleep=clock.sleep).run_athlete(athlete)
    assert len(icu.events) == 1
    assert db.count("daily_readiness") == 1


def test_source_failure_is_reported_but_note_still_published(setup):
    whoop, icu, settings, athlete, *_ = setup
    whoop.scripted.extend([httpx.Response(500)] * 20)
    j, clock, db = job(setup, datetime(2026, 11, 29, 6, 30, tzinfo=UTC))
    j.settings.morning_wait_minutes = 0
    run = j.run_athlete(athlete)
    assert not run.ok and any("WHOOP sync" in e for e in run.errors)
    assert len(icu.events) == 1  # status from whatever is stored (here: nothing)
    assert run.status == "insufficient data"


def test_errors_never_contain_secrets(setup):
    whoop, icu, settings, athlete, *_ = setup
    icu.key = "rotated"  # our key is now rejected
    j, clock, db = job(setup, datetime(2026, 11, 29, 6, 30, tzinfo=UTC))
    run = j.run_athlete(athlete)
    text = " ".join(run.errors)
    assert "intervals.icu note" in text
    for secret in ("icu-test-key", "test-secret", "feed.example.invalid", "refresh-1"):
        assert secret not in text


def test_single_instance_lock(tmp_path):
    lock = tmp_path / "morning.lock"
    with (
        single_instance(lock),
        pytest.raises(JobError, match="already running"),
        single_instance(lock),
    ):
        pass
    with single_instance(lock):  # released after the first one ends
        pass


# --- schedule and alerts -----------------------------------------------------------------


def test_launchd_schedule(tmp_path):
    sf = schedule.build(
        Path("/Users/me/readiness tracker"),
        "06:45",
        system="Darwin",
        uv="/opt/homebrew/bin/uv",
        home=tmp_path,
    )
    ((path, content),) = sf.files.items()
    assert path == tmp_path / "Library/LaunchAgents/com.readiness-tracker.morning.plist"
    plist = plistlib.loads(content.encode())
    assert plist["StartCalendarInterval"] == {"Hour": 6, "Minute": 45}
    assert plist["ProgramArguments"] == [
        "/opt/homebrew/bin/uv",
        "run",
        "--project",
        "/Users/me/readiness tracker",
        "readiness",
        "morning",
    ]
    assert sf.activate[0][:2] == ["launchctl", "bootstrap"]


def test_systemd_schedule(tmp_path):
    sf = schedule.build(
        Path("/home/me/readiness tracker"), "07:00", system="Linux", uv="/usr/bin/uv", home=tmp_path
    )
    files = {p.name: c for p, c in sf.files.items()}
    assert "OnCalendar=*-*-* 07:00:00" in files["readiness-morning.timer"]
    assert "Persistent=true" in files["readiness-morning.timer"]
    assert "'/home/me/readiness tracker'" in files["readiness-morning.service"]


def test_schedule_rejects_bad_input(tmp_path):
    with pytest.raises(ValueError):
        schedule.build(Path("/x"), "25:00", system="Linux", uv="uv", home=tmp_path)
    with pytest.raises(ValueError, match="not supported"):
        schedule.build(Path("/x"), "07:00", system="Windows", uv="uv", home=tmp_path)


def test_failure_alert_file(tmp_path, monkeypatch):
    shown = []
    monkeypatch.setattr(
        "readiness.notify.local.desktop_notification", lambda t, m: shown.append((t, m)) or True
    )
    alert_failure(tmp_path, ["me: WHOOP sync: HTTP 500"])
    assert "WHOOP sync" in (tmp_path / "logs" / "last_failure.txt").read_text()
    assert shown == [("Readiness job failed", "me: WHOOP sync: HTTP 500")]
    clear_failure(tmp_path)
    assert not (tmp_path / "logs" / "last_failure.txt").exists()
