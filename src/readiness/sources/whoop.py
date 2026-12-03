"""WHOOP official v2 API: OAuth, paginated reads, parsing and ingest.

Verified against https://developer.whoop.com (OpenAPI spec and OAuth, pagination
and rate-limiting pages) on 2026-12-03:
- auth  https://api.prod.whoop.com/oauth/oauth2/auth
- token https://api.prod.whoop.com/oauth/oauth2/token (refresh rotates the refresh
  token and invalidates the old access token; refresh sends scope=offline)
- state must be 8 characters; `offline` scope is required for a refresh token
- collections: /v2/cycle, /v2/activity/sleep, /v2/recovery, /v2/activity/workout
  with limit (max 25), start (inclusive), end (exclusive), nextToken;
  response {"records": [...], "next_token": "..."}; empty next_token ends paging
- rate limits: 100/min and 10,000/day, X-RateLimit-* headers, 429 when exceeded
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import secrets
import time
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel

from readiness.sources.base import RecoveryDay
from readiness.storage.db import Database
from readiness.timeutil import local_date, parse_utc

log = logging.getLogger(__name__)

AUTH_URL = "https://api.prod.whoop.com/oauth/oauth2/auth"
TOKEN_URL = "https://api.prod.whoop.com/oauth/oauth2/token"
API_BASE = "https://api.prod.whoop.com/developer"
SCOPES = ("offline", "read:recovery", "read:cycles", "read:sleep", "read:workout")
PAGE_LIMIT = 25
SOURCE = "whoop"

RESOURCES: dict[str, str] = {  # order matters only for readability of logs
    "cycle": "/v2/cycle",
    "sleep": "/v2/activity/sleep",
    "recovery": "/v2/recovery",
    "workout": "/v2/activity/workout",
}


class WhoopError(RuntimeError):
    pass


class AuthorizationRequired(WhoopError):
    """No usable token: run `readiness whoop-auth`."""


# --- tokens -----------------------------------------------------------------


class Token(BaseModel):
    access_token: str
    refresh_token: str | None = None
    expires_at: datetime
    scope: str = ""
    token_type: str = "bearer"

    @classmethod
    def from_response(cls, body: dict, now: datetime | None = None) -> Token:
        now = now or datetime.now(UTC)
        return cls(
            access_token=body["access_token"],
            refresh_token=body.get("refresh_token"),
            expires_at=now + timedelta(seconds=int(body.get("expires_in", 3600))),
            scope=body.get("scope", ""),
            token_type=body.get("token_type", "bearer"),
        )

    def expires_within(self, seconds: int, now: datetime | None = None) -> bool:
        return (now or datetime.now(UTC)) + timedelta(seconds=seconds) >= self.expires_at

    def __repr__(self) -> str:  # never print secrets
        return f"Token(expires_at={self.expires_at.isoformat()}, scope={self.scope!r})"

    __str__ = __repr__


class TokenStore:
    """One JSON file per athlete, mode 0600, replaced atomically."""

    def __init__(self, path: Path) -> None:
        self.path = path

    @classmethod
    def for_athlete(cls, data_dir: Path, athlete_id: str) -> TokenStore:
        return cls(data_dir / "tokens" / f"{athlete_id}.whoop.token.json")

    def load(self) -> Token | None:
        if not self.path.exists():
            return None
        return Token.model_validate_json(self.path.read_text())

    def save(self, token: Token) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(token.model_dump_json())
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        """Serialise refreshes: a second concurrent refresh would fail (token rotation)."""
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(self.path.with_suffix(".lock"), "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)


class WhoopAuth:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        store: TokenStore,
        http: httpx.Client,
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.store = store
        self.http = http

    @staticmethod
    def new_state() -> str:
        return secrets.token_urlsafe(6)  # 8 characters, as WHOOP requires

    def authorization_url(self, state: str) -> str:
        if len(state) != 8:
            raise ValueError("WHOOP requires an 8-character state")
        q = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": " ".join(SCOPES),
            "state": state,
        }
        return f"{AUTH_URL}?{urlencode(q)}"

    @staticmethod
    def code_from_redirect(redirected_url: str, expected_state: str) -> str:
        q = parse_qs(urlparse(redirected_url.strip()).query)
        if "error" in q:
            raise WhoopError(f"authorisation refused: {q['error'][0]}")
        if q.get("state", [None])[0] != expected_state:
            raise WhoopError("state mismatch: start the authorisation again")
        if "code" not in q:
            raise WhoopError("no code in the redirected URL")
        return q["code"][0]

    def _token_request(self, form: dict) -> Token:
        r = self.http.post(TOKEN_URL, data=form)
        if r.status_code != 200:
            # Body may echo request details; keep only the status and error code.
            err = ""
            with contextlib.suppress(ValueError):
                err = r.json().get("error", "")
            raise WhoopError(f"token endpoint returned {r.status_code} {err}".strip())
        token = Token.from_response(r.json())
        self.store.save(token)  # persist at once: the old refresh token is now dead
        return token

    def exchange_code(self, code: str) -> Token:
        return self._token_request(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.redirect_uri,
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            }
        )

    def refresh(self, stale: Token | None = None) -> Token:
        with self.store.lock():
            current = self.store.load()
            if current is None or not current.refresh_token:
                raise AuthorizationRequired("no refresh token stored")
            # Another process may have refreshed while we waited for the lock.
            if stale is not None and current.access_token != stale.access_token:
                return current
            return self._token_request(
                {
                    "grant_type": "refresh_token",
                    "refresh_token": current.refresh_token,
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "scope": "offline",
                }
            )

    def valid_token(self) -> Token:
        token = self.store.load()
        if token is None:
            raise AuthorizationRequired("no WHOOP token stored")
        if token.expires_within(120):
            token = self.refresh(stale=token)
        return token


# --- HTTP client ----------------------------------------------------------------


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class WhoopClient:
    def __init__(
        self,
        auth: WhoopAuth,
        http: httpx.Client,
        sleep: Callable[[float], None] = time.sleep,
        max_attempts: int = 6,
        max_wait_s: float = 300,
    ) -> None:
        self.auth = auth
        self.http = http
        self.sleep = sleep
        self.max_attempts = max_attempts
        self.max_wait_s = max_wait_s

    def _wait_for(self, r: httpx.Response | None, attempt: int) -> float:
        if r is not None:
            for header in ("Retry-After", "X-RateLimit-Reset"):
                with contextlib.suppress(KeyError, ValueError):
                    return min(self.max_wait_s, max(1.0, float(r.headers[header])))
        return min(self.max_wait_s, 2.0**attempt)

    def get(self, path: str, params: dict | None = None) -> dict:
        token = self.auth.valid_token()
        refreshed = False
        for attempt in range(1, self.max_attempts + 1):
            try:
                r = self.http.get(
                    API_BASE + path,
                    params=params,
                    headers={"Authorization": f"Bearer {token.access_token}"},
                )
            except httpx.TransportError as exc:
                if attempt == self.max_attempts:
                    raise WhoopError(f"network error on {path}: {exc}") from exc
                self.sleep(self._wait_for(None, attempt))
                continue
            if r.status_code == 401 and not refreshed:
                token = self.auth.refresh(stale=token)
                refreshed = True
                continue
            if r.status_code == 429 or r.status_code >= 500:
                if attempt == self.max_attempts:
                    raise WhoopError(f"{path} failed after {attempt} attempts: {r.status_code}")
                wait = self._wait_for(r, attempt)
                log.warning("WHOOP %s on %s, waiting %.0fs", r.status_code, path, wait)
                self.sleep(wait)
                continue
            if r.status_code == 401:
                raise AuthorizationRequired("WHOOP rejected a fresh token; authorise again")
            if r.status_code != 200:
                raise WhoopError(f"{path} returned {r.status_code}")
            return r.json()
        raise WhoopError(f"{path}: retries exhausted")

    def pages(
        self, path: str, start: datetime | None = None, end: datetime | None = None
    ) -> Iterator[dict]:
        params: dict[str, str | int] = {"limit": PAGE_LIMIT}
        if start:
            params["start"] = _iso_z(start)
        if end:
            params["end"] = _iso_z(end)
        while True:
            page = self.get(path, params)
            yield page
            nxt = page.get("next_token")
            if not nxt:
                return
            params = {**params, "nextToken": nxt}


# --- parsing --------------------------------------------------------------------


def _min(ms: float | int | None) -> float | None:
    return None if ms is None else ms / 60000


def _ts(v: str | None) -> datetime | None:
    return None if v is None else parse_utc(v)


def parse_cycle(athlete_id: str, r: dict) -> dict:
    s = r.get("score") or {}
    return {
        "athlete_id": athlete_id,
        "cycle_id": r["id"],
        "start_at": _ts(r["start"]),
        "end_at": _ts(r.get("end")),
        "timezone_offset": r.get("timezone_offset"),
        "score_state": r["score_state"],
        "strain": s.get("strain"),
        "kilojoule": s.get("kilojoule"),
        "average_heart_rate": s.get("average_heart_rate"),
        "max_heart_rate": s.get("max_heart_rate"),
        "created_at": _ts(r["created_at"]),
        "updated_at": _ts(r["updated_at"]),
    }


def parse_sleep(athlete_id: str, r: dict, tz: ZoneInfo) -> dict:
    s = r.get("score") or {}
    st = s.get("stage_summary") or {}
    need = s.get("sleep_needed") or {}
    stages = [
        st.get(k)
        for k in (
            "total_light_sleep_time_milli",
            "total_slow_wave_sleep_time_milli",
            "total_rem_sleep_time_milli",
        )
    ]
    asleep = None if any(v is None for v in stages) else _min(sum(stages))
    need_parts = [
        need.get(k)
        for k in (
            "baseline_milli",
            "need_from_sleep_debt_milli",
            "need_from_recent_strain_milli",
            "need_from_recent_nap_milli",
        )
    ]
    need_min = None if any(v is None for v in need_parts) else _min(sum(need_parts))
    need_baseline_min = _min(need.get("baseline_milli"))
    end = parse_utc(r["end"])
    return {
        "athlete_id": athlete_id,
        "sleep_id": str(r["id"]),
        "cycle_id": r["cycle_id"],
        "start_at": _ts(r["start"]),
        "end_at": end,
        "timezone_offset": r.get("timezone_offset"),
        "wake_date": local_date(end, tz),
        "nap": bool(r["nap"]),
        "score_state": r["score_state"],
        "in_bed_min": _min(st.get("total_in_bed_time_milli")),
        "awake_min": _min(st.get("total_awake_time_milli")),
        "no_data_min": _min(st.get("total_no_data_time_milli")),
        "light_min": _min(st.get("total_light_sleep_time_milli")),
        "sws_min": _min(st.get("total_slow_wave_sleep_time_milli")),
        "rem_min": _min(st.get("total_rem_sleep_time_milli")),
        "asleep_min": asleep,
        "need_min": need_min,
        "need_baseline_min": need_baseline_min,
        "sleep_cycle_count": st.get("sleep_cycle_count"),
        "disturbance_count": st.get("disturbance_count"),
        "respiratory_rate": s.get("respiratory_rate"),
        "performance_pct": s.get("sleep_performance_percentage"),
        "consistency_pct": s.get("sleep_consistency_percentage"),
        "efficiency_pct": s.get("sleep_efficiency_percentage"),
        "created_at": _ts(r["created_at"]),
        "updated_at": _ts(r["updated_at"]),
    }


def parse_recovery(athlete_id: str, r: dict) -> dict:
    s = r.get("score") or {}
    return {
        "athlete_id": athlete_id,
        "cycle_id": r["cycle_id"],
        "sleep_id": str(r["sleep_id"]),
        "score_state": r["score_state"],
        "user_calibrating": s.get("user_calibrating"),
        "recovery_score": s.get("recovery_score"),
        "resting_heart_rate": s.get("resting_heart_rate"),
        "hrv_rmssd_ms": s.get("hrv_rmssd_milli"),
        "spo2_pct": s.get("spo2_percentage"),
        "skin_temp_c": s.get("skin_temp_celsius"),
        "created_at": _ts(r["created_at"]),
        "updated_at": _ts(r["updated_at"]),
    }


_ZONES = ("zero", "one", "two", "three", "four", "five")


def parse_workout(athlete_id: str, r: dict, tz: ZoneInfo) -> dict:
    s = r.get("score") or {}
    z = s.get("zone_durations") or {}
    start = parse_utc(r["start"])
    row = {
        "athlete_id": athlete_id,
        "workout_id": str(r["id"]),
        "start_at": start,
        "end_at": _ts(r["end"]),
        "timezone_offset": r.get("timezone_offset"),
        "local_date": local_date(start, tz),
        "sport_name": r.get("sport_name"),
        "sport_id": r.get("sport_id"),
        "score_state": r["score_state"],
        "strain": s.get("strain"),
        "average_heart_rate": s.get("average_heart_rate"),
        "max_heart_rate": s.get("max_heart_rate"),
        "kilojoule": s.get("kilojoule"),
        "percent_recorded": s.get("percent_recorded"),
        "distance_m": s.get("distance_meter"),
        "altitude_gain_m": s.get("altitude_gain_meter"),
    }
    for i, name in enumerate(_ZONES):
        row[f"zone{i}_min"] = _min(z.get(f"zone_{name}_milli"))
    row["created_at"] = _ts(r["created_at"])
    row["updated_at"] = _ts(r["updated_at"])
    return row


TABLES = {
    "cycle": "whoop_cycle",
    "sleep": "whoop_sleep",
    "recovery": "whoop_recovery",
    "workout": "whoop_workout",
}


def _parse(resource: str, athlete_id: str, record: dict, tz: ZoneInfo) -> dict:
    match resource:
        case "cycle":
            return parse_cycle(athlete_id, record)
        case "sleep":
            return parse_sleep(athlete_id, record, tz)
        case "recovery":
            return parse_recovery(athlete_id, record)
        case "workout":
            return parse_workout(athlete_id, record, tz)
    raise ValueError(resource)


# --- ingest ---------------------------------------------------------------------


class WhoopIngest:
    """Backfill and incremental load. Re-reads an overlap window each run so that
    records scored late (PENDING_SCORE -> SCORED) are updated in place."""

    def __init__(
        self,
        db: Database,
        client: WhoopClient,
        athlete_id: str,
        tz: ZoneInfo,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.db = db
        self.client = client
        self.athlete_id = athlete_id
        self.tz = tz
        self.now = now

    def sync(
        self,
        since: datetime | None = None,
        backfill_days: int = 120,
        overlap_days: int = 7,
    ) -> dict[str, int]:
        counts: dict[str, int] = {}
        for resource, path in RESOURCES.items():
            started = self.now()
            if since is not None:
                start = since
            elif (last := self.db.last_sync(self.athlete_id, SOURCE, resource)) is not None:
                start = last - timedelta(days=overlap_days)
            else:
                start = started - timedelta(days=backfill_days)
            n = 0
            for page in self.client.pages(path, start=start):
                self.db.append_raw(self.athlete_id, SOURCE, path, page)
                rows = [
                    _parse(resource, self.athlete_id, rec, self.tz)
                    for rec in page.get("records", [])
                ]
                n += self.db.upsert(TABLES[resource], rows)
            self.db.set_sync_state(self.athlete_id, SOURCE, resource, started)
            counts[resource] = n
            log.info("whoop %s: %d records since %s", resource, n, start.isoformat())
        return counts


# --- RecoverySource ----------------------------------------------------------------


class WhoopRecoverySource:
    """Reads ingested WHOOP data from the database. Does not call the API."""

    name = SOURCE

    def __init__(self, db: Database) -> None:
        self.db = db

    def fetch(self, athlete_id: str, start: date, end: date) -> list[RecoveryDay]:
        rows = self.db.query(
            "SELECT * FROM whoop_daily WHERE athlete_id = ? AND wake_date BETWEEN ? AND ? "
            "ORDER BY wake_date",
            [athlete_id, start, end],
        )
        return [
            RecoveryDay(
                athlete_id=athlete_id,
                date=r["wake_date"],
                source=SOURCE,
                scored=r["recovery_state"] == "SCORED",
                hrv_rmssd_ms=r["hrv_rmssd_ms"],
                resting_hr_bpm=r["resting_heart_rate"],
                recovery_score=r["recovery_score"],
                sleep_asleep_min=r["asleep_min"],
                sleep_need_min=r["need_min"],
                sleep_need_baseline_min=r["need_baseline_min"],
            )
            for r in rows
        ]
