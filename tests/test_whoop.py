import json
import stat
from datetime import UTC, date, datetime, timedelta
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import httpx
import pytest
from fake_whoop import FakeWhoop

from readiness.sources.base import RecoverySource
from readiness.sources.whoop import (
    SCOPES,
    AuthorizationRequired,
    Token,
    TokenStore,
    WhoopAuth,
    WhoopClient,
    WhoopError,
    WhoopIngest,
    WhoopRecoverySource,
)
from readiness.storage.db import Database

TZ = ZoneInfo("Europe/Brussels")
NOW = datetime(2026, 12, 1, 6, 0, tzinfo=UTC)


@pytest.fixture
def fake(fixtures):
    return FakeWhoop(fixtures)


@pytest.fixture
def store(tmp_path):
    s = TokenStore.for_athlete(tmp_path, "me")
    s.save(
        Token(
            access_token="access-1",
            refresh_token="refresh-1",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
    )
    return s


def make(fake, store, athlete="me", db=None, sleeps=None):
    http = fake.client()
    auth = WhoopAuth("cid", "test-secret", "https://example.invalid/cb", store, http)
    client = WhoopClient(
        auth, http, sleep=(sleeps.append if sleeps is not None else lambda s: None)
    )
    db = db or Database()
    return db, WhoopIngest(db, client, athlete, TZ, now=lambda: NOW)


# --- OAuth ------------------------------------------------------------------------


def test_authorization_url(store, fake):
    auth = WhoopAuth("cid", "test-secret", "https://example.invalid/cb", store, fake.client())
    state = auth.new_state()
    assert len(state) == 8
    q = parse_qs(urlparse(auth.authorization_url(state)).query)
    assert q["response_type"] == ["code"]
    assert q["state"] == [state]
    assert set(q["scope"][0].split()) == set(SCOPES)
    assert "offline" in q["scope"][0].split()
    assert "read:profile" not in q["scope"][0]  # collect the minimum


def test_code_from_redirect_checks_state():
    url = "https://example.invalid/cb?code=abc&scope=x&state=ABCDEFGH"
    assert WhoopAuth.code_from_redirect(url, "ABCDEFGH") == "abc"
    with pytest.raises(WhoopError, match="state"):
        WhoopAuth.code_from_redirect(url, "XXXXXXXX")
    with pytest.raises(WhoopError, match="refused"):
        WhoopAuth.code_from_redirect("https://e.invalid/cb?error=access_denied", "ABCDEFGH")


def test_exchange_code_stores_token_with_private_permissions(tmp_path, fake):
    store = TokenStore.for_athlete(tmp_path, "me")
    auth = WhoopAuth("cid", "test-secret", "https://example.invalid/cb", store, fake.client())
    token = auth.exchange_code("good-code")
    assert store.load().refresh_token == token.refresh_token
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert fake.token_posts[-1]["redirect_uri"] == "https://example.invalid/cb"
    assert "refresh" not in repr(token) and "access-" not in str(token)


def test_bad_code_raises_without_leaking(tmp_path, fake):
    store = TokenStore.for_athlete(tmp_path, "me")
    auth = WhoopAuth("cid", "test-secret", "https://example.invalid/cb", store, fake.client())
    with pytest.raises(WhoopError) as exc:
        auth.exchange_code("bad-code")
    assert "test-secret" not in str(exc.value)
    assert store.load() is None


def test_missing_token_requires_authorisation(tmp_path, fake):
    store = TokenStore.for_athlete(tmp_path, "me")
    db, ingest = make(fake, store)
    with pytest.raises(AuthorizationRequired):
        ingest.sync()


def test_expired_token_refreshes_and_rotation_is_persisted(fake, store):
    store.save(
        Token(
            access_token="access-1",
            refresh_token="refresh-1",
            expires_at=datetime.now(UTC) - timedelta(minutes=1),
        )
    )
    db, ingest = make(fake, store)
    ingest.sync()
    saved = store.load()
    assert saved.access_token == "access-2" and saved.refresh_token == "refresh-2"
    refresh = [p for p in fake.token_posts if p["grant_type"] == "refresh_token"]
    assert len(refresh) == 1 and refresh[0]["scope"] == "offline"


def test_401_mid_run_triggers_one_refresh(fake, store):
    fake.valid_access = {"access-other"}  # server revoked our current token
    fake.refresh_tokens = {"refresh-1": 2}
    db, ingest = make(fake, store)
    ingest.sync()
    assert store.load().access_token == "access-2"
    assert len([p for p in fake.token_posts if p["grant_type"] == "refresh_token"]) == 1


def test_rejected_refresh_requires_reauthorisation(fake, store):
    fake.valid_access = set()
    fake.refresh_tokens = {}
    db, ingest = make(fake, store)
    with pytest.raises(WhoopError):
        ingest.sync()


# --- client -------------------------------------------------------------------------


def test_rate_limit_waits_for_reset_header(fake, store):
    sleeps = []
    fake.scripted.extend(
        [
            httpx.Response(429, headers={"X-RateLimit-Reset": "17"}),
            httpx.Response(503),
        ]
    )
    db, ingest = make(fake, store, sleeps=sleeps)
    ingest.sync()
    assert sleeps[0] == 17
    assert len(sleeps) == 2
    assert db.count("whoop_recovery") > 0


def test_persistent_429_gives_up(fake, store):
    fake.scripted.extend([httpx.Response(429, headers={"Retry-After": "1"})] * 10)
    db, ingest = make(fake, store)
    with pytest.raises(WhoopError, match="429"):
        ingest.sync()


def test_pagination_follows_next_token(fake, store):
    db, ingest = make(fake, store)
    ingest.sync()
    pages = len(list(fake.dir.glob("recovery_page_*.json")))
    rec_calls = [c for c in fake.calls if c.url.path.endswith("/v2/recovery")]
    assert len(rec_calls) == pages
    assert all(c.url.params["limit"] == "25" for c in rec_calls)
    assert "nextToken" not in rec_calls[0].url.params
    assert rec_calls[1].url.params["nextToken"] == "recovery-page-1"


# --- ingest ---------------------------------------------------------------------------


def _all_records(fake, resource):
    out, i = [], 0
    while (fake.dir / f"{resource}_page_{i}.json").exists():
        out += fake.page(resource, i)["records"]
        i += 1
    return out


def test_backfill_loads_everything(fake, store):
    db, ingest = make(fake, store)
    counts = ingest.sync()
    for res in ("cycle", "sleep", "recovery", "workout"):
        assert counts[res] == len(_all_records(fake, res))
        assert db.count(f"whoop_{res}") == counts[res]


def test_running_twice_creates_no_duplicates(fake, store):
    db, ingest = make(fake, store)
    ingest.sync()
    before = {
        t: db.count(t) for t in ("whoop_cycle", "whoop_sleep", "whoop_recovery", "whoop_workout")
    }
    raw_before = db.count("raw_payloads")
    ingest.sync()
    after = {t: db.count(t) for t in before}
    assert before == after
    assert db.count("raw_payloads") == 2 * raw_before  # raw is append-only by design


def test_first_run_backfills_then_incremental_uses_overlap(fake, store):
    db, ingest = make(fake, store)
    ingest.sync(backfill_days=90)
    first = [c for c in fake.calls if c.url.path.endswith("/v2/recovery")][0]
    assert first.url.params["start"] == "2026-09-02T06:00:00.000Z"
    fake.calls.clear()
    ingest.sync(overlap_days=7)
    second = [c for c in fake.calls if c.url.path.endswith("/v2/recovery")][0]
    assert second.url.params["start"] == "2026-11-24T06:00:00.000Z"


def test_late_scored_recovery_is_updated_in_place(fake, store):
    db, ingest = make(fake, store)
    ingest.sync()
    pending = next(r for r in _all_records(fake, "recovery") if r["score_state"] == "PENDING_SCORE")
    src = WhoopRecoverySource(db)
    (day,) = src.fetch("me", date(2026, 11, 30), date(2026, 11, 30))
    assert not day.scored and day.hrv_rmssd_ms is None
    assert day.sleep_asleep_min is not None  # sleep is known even before recovery is scored

    rescored = {
        **pending,
        "score_state": "SCORED",
        "updated_at": "2026-11-30T07:30:00.000Z",
        "score": {
            "user_calibrating": False,
            "recovery_score": 33.0,
            "resting_heart_rate": 55.0,
            "hrv_rmssd_milli": 38.5,
        },
    }
    fake.overrides[("recovery", pending["cycle_id"])] = rescored
    ingest.sync()
    (day,) = src.fetch("me", date(2026, 11, 30), date(2026, 11, 30))
    assert day.scored and day.hrv_rmssd_ms == 38.5 and day.recovery_score == 33.0
    assert db.count("whoop_recovery") == len(_all_records(fake, "recovery"))


def test_unscored_and_missing_days(fake, store, fixtures):
    db, ingest = make(fake, store)
    ingest.sync()
    days = {
        d.date: d for d in WhoopRecoverySource(db).fetch("me", date(2026, 9, 1), date(2026, 11, 30))
    }
    assert date(2026, 10, 3) not in days  # strap off: no row at all
    unscorable = days[date(2026, 10, 17)]
    assert not unscorable.scored and unscorable.hrv_rmssd_ms is None
    expected = json.loads((fixtures / "whoop" / "expected_days.json").read_text())
    assert len(days) == len(expected)
    scored = [d for d in days.values() if d.scored]
    assert all(d.hrv_rmssd_ms and d.resting_hr_bpm for d in scored)


def test_naps_do_not_become_the_day(fake, store):
    db, ingest = make(fake, store)
    ingest.sync()
    (day,) = WhoopRecoverySource(db).fetch("me", date(2026, 10, 10), date(2026, 10, 10))
    assert day.sleep_asleep_min > 300
    naps = db.query("SELECT * FROM whoop_sleep WHERE nap")
    assert len(naps) == 1 and naps[0]["asleep_min"] is None  # unscored nap kept


def test_sleep_fields_and_wake_date(fake, store, fixtures):
    db, ingest = make(fake, store)
    ingest.sync()
    truth = {
        r["wake_date"]: r
        for r in json.loads((fixtures / "whoop" / "expected_days.json").read_text())
    }
    rows = db.query("SELECT * FROM whoop_sleep WHERE NOT nap")
    for r in rows:
        t = truth[r["wake_date"].isoformat()]
        assert r["asleep_min"] == pytest.approx(t["asleep_min"], abs=0.1)
        assert r["need_min"] > 400


def test_workouts_parsed_with_local_date(fake, store):
    db, ingest = make(fake, store)
    ingest.sync()
    rows = db.query("SELECT * FROM whoop_workout ORDER BY start_at")
    assert {r["score_state"] for r in rows} == {"SCORED", "PENDING_SCORE"}
    scored = [r for r in rows if r["score_state"] == "SCORED"]
    for r in scored:
        zones = sum(r[f"zone{i}_min"] for i in range(6))
        dur = (r["end_at"] - r["start_at"]).total_seconds() / 60
        assert zones == pytest.approx(dur, abs=0.1)


def test_athletes_do_not_mix(fake, tmp_path):
    db = Database()
    for athlete in ("me", "rider2"):
        s = TokenStore.for_athlete(tmp_path, athlete)
        s.save(
            Token(
                access_token="access-1",
                refresh_token="refresh-1",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        make(fake, s, athlete=athlete, db=db)[1].sync()
    assert db.count("whoop_recovery", "me") == db.count("whoop_recovery", "rider2")
    assert db.count("whoop_recovery") == 2 * db.count("whoop_recovery", "me")
    me = WhoopRecoverySource(db).fetch("me", date(2026, 9, 1), date(2026, 11, 30))
    assert all(d.athlete_id == "me" for d in me)
    assert (
        TokenStore.for_athlete(tmp_path, "me").path
        != TokenStore.for_athlete(tmp_path, "rider2").path
    )


def test_recovery_source_protocol():
    assert isinstance(WhoopRecoverySource(Database()), RecoverySource)


def test_database_file_persists(fake, store, tmp_path):
    path = tmp_path / "data" / "readiness.duckdb"
    with Database(path) as db:
        make(fake, store, db=db)[1].sync()
        n = db.count("whoop_recovery")
    with Database(path) as db:
        assert db.count("whoop_recovery") == n
        assert db.last_sync("me", "whoop", "recovery") == NOW


def test_cli_two_step_auth(fake, tmp_path, monkeypatch, capsys):
    from readiness import cli

    monkeypatch.setenv("READINESS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("READINESS_WHOOP_CLIENT_ID", "cid")
    monkeypatch.setenv("READINESS_WHOOP_CLIENT_SECRET", "test-secret")
    monkeypatch.setenv("READINESS_WHOOP_REDIRECT_URI", "https://example.invalid/cb")
    real_client = httpx.Client
    monkeypatch.setattr(
        cli.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(fake.handler))
    )

    assert cli.main(["whoop-auth", "--athlete", "me", "--start"]) == 0
    url = next(w for w in capsys.readouterr().out.split() if w.startswith("https://api.prod"))
    state = parse_qs(urlparse(url).query)["state"][0]
    state_file = TokenStore.for_athlete(tmp_path, "me").path.with_suffix(".state")
    assert stat.S_IMODE(state_file.stat().st_mode) == 0o600

    bad = "https://example.invalid/cb?code=good-code&state=WRONG123"
    assert cli.main(["whoop-auth", "--athlete", "me", "--finish", bad]) == 1
    assert not state_file.exists()  # a failed attempt must start over

    assert cli.main(["whoop-auth", "--athlete", "me", "--start"]) == 0
    url = next(w for w in capsys.readouterr().out.split() if w.startswith("https://api.prod"))
    state = parse_qs(urlparse(url).query)["state"][0]
    good = f"https://example.invalid/cb?code=good-code&scope=x&state={state}"
    assert cli.main(["whoop-auth", "--athlete", "me", "--finish", good]) == 0
    assert TokenStore.for_athlete(tmp_path, "me").load().refresh_token == "refresh-1"
    out = capsys.readouterr().out
    assert "refresh-1" not in out and "access-1" not in out


def test_cli_loads_per_athlete_secrets_from_dotenv(tmp_path, monkeypatch, capsys):
    from readiness import cli

    (tmp_path / "athletes.yaml").write_text(
        "athletes:\n  - {id: me, display_name: Me, plan_source: trainingpeaks_ics}\n"
    )
    (tmp_path / ".env").write_text(
        f"READINESS_ATHLETES_FILE={tmp_path / 'athletes.yaml'}\n"
        f"READINESS_DATA_DIR={tmp_path / 'data'}\n"
        "READINESS_ATHLETE_ME__TP_ICS_URL=https://feed.example.invalid/x.ics\n"
    )
    monkeypatch.chdir(tmp_path)
    seen = {}

    def fake_fetch(url, http, **kw):
        seen["url"] = url
        raise cli_tp.FeedError("stop here")

    from readiness.sources import trainingpeaks as cli_tp

    monkeypatch.setattr(cli_tp, "fetch_feed", fake_fetch)
    assert cli.main(["tp-sync", "--athlete", "me"]) == 1
    assert seen["url"] == "https://feed.example.invalid/x.ics"
    import os

    monkeypatch.delenv("READINESS_ATHLETE_ME__TP_ICS_URL", raising=False)
    os.environ.pop("READINESS_ATHLETE_ME__TP_ICS_URL", None)
