"""intervals.icu as a source: athletes' wellness (HRV, resting HR, sleep) and the
coach's planned workouts. Read-only; the daily note lives in notify/intervals_note.py.

Verified against the intervals.icu OpenAPI spec (https://intervals.icu/api/v1/docs)
and a live read-only check on 2026-12-03:
- auth: HTTP Basic, username "API_KEY", password = the coach's API key
- GET /api/v1/athlete/{id}/athlete-summary   athletes the key's owner coaches or
  follows, including themselves (GET /api/v1/athletes listed only the owner)
- GET /api/v1/athlete/{id}                   profile: name, timezone
- GET /api/v1/athlete/{id}/wellness?oldest=&newest=&fields=
      id is the local date; hrv is rMSSD in ms; restingHR in bpm; sleepSecs.
      Values match WHOOP's own API exactly (dated by wake-up day).
- GET /api/v1/athlete/{id}/events?oldest=&newest=&category=WORKOUT,RACE_A,...
      name, description, type (sport), moving_time (s), icu_training_load,
      icu_intensity (% of threshold), start_date_local

intervals.icu has no personal sleep need, so sleep is compared with the athlete's
sleep_need_hours from athletes.yaml.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from readiness.sources.base import Intensity, RecoveryDay
from readiness.sources.trainingpeaks import (
    FeedEvent,
    SyncResult,
    estimate_intensity,
    session_tags,
    store_events,
)
from readiness.storage.db import Database

log = logging.getLogger(__name__)

API = "https://intervals.icu/api/v1"
SOURCE = "intervals"
WELLNESS_FIELDS = "id,hrv,restingHR,sleepSecs,sleepScore,readiness,ctl,atl,rampRate,updated"
ACTIVITY_FIELDS = "id,start_date_local,type,moving_time,icu_training_load,paired_event_id"
PLAN_CATEGORIES = "WORKOUT,RACE_A,RACE_B,RACE_C"
PLAN_BACK_DAYS = 5
PLAN_AHEAD_DAYS = 14
HARD_IF = 90  # icu_intensity, % of threshold, when nothing else tells
MODERATE_IF = 80


class IntervalsError(RuntimeError):
    pass


class IntervalsApi:
    """Small client: Basic auth, retries on 429/5xx/network errors, no secrets in errors."""

    def __init__(
        self,
        api_key: str,
        http: httpx.Client,
        attempts: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.http = http
        self.auth = httpx.BasicAuth("API_KEY", api_key)
        self.attempts = attempts
        self.sleep = sleep

    def request(self, method: str, path: str, **kw) -> httpx.Response:
        last = ""
        for i in range(1, self.attempts + 1):
            try:
                r = self.http.request(method, API + path, auth=self.auth, timeout=30, **kw)
            except httpx.TransportError as exc:
                last = type(exc).__name__
            else:
                if r.status_code == 429 or r.status_code >= 500:
                    last = f"HTTP {r.status_code}"
                else:
                    return r
            if i < self.attempts:
                self.sleep(2.0 * i)
        raise IntervalsError(f"{method} {path} failed ({last})")

    @staticmethod
    def ok(r: httpx.Response, what: str) -> dict | list:
        if r.status_code in (401, 403):
            raise IntervalsError(f"{what}: intervals.icu refused the API key ({r.status_code})")
        if r.status_code >= 400:
            raise IntervalsError(f"{what}: HTTP {r.status_code}")
        return r.json()

    def get(self, path: str, what: str, **params) -> dict | list:
        return self.ok(self.request("GET", path, params=params or None), what)

    # --- roster ---------------------------------------------------------------------

    def coached_athlete_ids(self, own_id: str) -> list[str]:
        """Athletes the key's owner coaches or follows, own id first, no repeats."""
        rows = self.get(f"/athlete/{own_id}/athlete-summary", "list athletes")
        ids = [own_id]
        for r in rows:
            aid = r.get("athlete_id") or r.get("id")
            if aid and aid not in ids:
                ids.append(aid)
        return ids

    def profile(self, athlete_id: str) -> dict:
        return self.get(f"/athlete/{athlete_id}", "read athlete")


# --- parsing ----------------------------------------------------------------------------


def parse_wellness(athlete_id: str, rec: dict) -> dict:
    def num(key: str) -> float | None:
        v = rec.get(key)
        return None if v is None else float(v)

    sleep_s = num("sleepSecs")
    updated = rec.get("updated")
    return {
        "athlete_id": athlete_id,
        "date": date.fromisoformat(rec["id"]),
        "hrv_rmssd_ms": num("hrv"),
        "resting_hr_bpm": num("restingHR"),
        "sleep_min": None if sleep_s is None else sleep_s / 60,
        "sleep_score": num("sleepScore"),
        "readiness": num("readiness"),
        "ctl": num("ctl"),
        "atl": num("atl"),
        "ramp_rate": num("rampRate"),
        "updated_at": datetime.fromisoformat(updated.replace("Z", "+00:00")) if updated else None,
    }


def parse_activity(athlete_id: str, a: dict) -> dict:
    secs = a.get("moving_time")
    load = a.get("icu_training_load")
    paired = a.get("paired_event_id")
    return {
        "athlete_id": athlete_id,
        "activity_id": str(a["id"]),
        "date": date.fromisoformat(a["start_date_local"][:10]),
        "sport": a.get("type"),
        "moving_min": None if secs is None else secs / 60,
        "training_load": None if load is None else float(load),
        "paired_event_id": None if paired is None else int(paired),
    }


def _intensity(ev: dict, title: str, description: str, minutes: float | None) -> Intensity:
    if str(ev.get("category", "")).startswith("RACE"):
        return Intensity.HARD
    est = estimate_intensity(title, description, minutes)
    if est is not Intensity.UNKNOWN:
        return est
    pct = ev.get("icu_intensity")
    if pct:
        if pct >= HARD_IF:
            return Intensity.HARD
        return Intensity.MODERATE if pct >= MODERATE_IF else Intensity.EASY
    return Intensity.UNKNOWN


def parse_event(ev: dict) -> FeedEvent:
    title = (ev.get("name") or ev.get("type") or "Workout").strip()
    description = (ev.get("description") or "").strip()
    secs = ev.get("moving_time") or ev.get("time_target")
    minutes = None if not secs else secs / 60
    load = ev.get("icu_training_load") or ev.get("load_target")
    return FeedEvent(
        uid=f"icu-{ev['id']}",
        date=date.fromisoformat(ev["start_date_local"][:10]),
        title=title,
        description=description,
        duration_min=minutes,
        planned_tss=None if load is None else float(load),
        intensity_est=_intensity(ev, title, description, minutes),
        sport=ev.get("type"),
        tags=session_tags(title),
    )


# --- ingest -----------------------------------------------------------------------------


class IntervalsIngest:
    def __init__(
        self,
        db: Database,
        api: IntervalsApi,
        athlete_id: str,
        intervals_id: str,
        tz: ZoneInfo,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.db = db
        self.api = api
        self.athlete_id = athlete_id
        self.intervals_id = intervals_id
        self.tz = tz
        self.now = now

    def _today(self) -> date:
        return self.now().astimezone(self.tz).date()

    def sync_wellness(self, backfill_days: int = 120, overlap_days: int = 7) -> int:
        """First run loads backfill_days; later runs re-read overlap_days so values
        that arrive late (a watch synced at noon) replace the earlier ones."""
        today = self._today()
        last = self.db.last_sync(self.athlete_id, SOURCE, "wellness")
        if last is None:
            oldest = today - timedelta(days=backfill_days)
        else:
            oldest = min(last.astimezone(self.tz).date(), today) - timedelta(days=overlap_days)
        recs = self.api.get(
            f"/athlete/{self.intervals_id}/wellness",
            "read wellness",
            oldest=oldest.isoformat(),
            newest=today.isoformat(),
            fields=WELLNESS_FIELDS,
        )
        self.db.append_raw(self.athlete_id, SOURCE, "wellness", recs)
        self.db.upsert("intervals_wellness", [parse_wellness(self.athlete_id, r) for r in recs])
        self.db.set_sync_state(self.athlete_id, SOURCE, "wellness", self.now())
        return len(recs)

    def sync_activities(self, backfill_days: int = 120, overlap_days: int = 7) -> int:
        """Completed activities: hours and training load per day."""
        today = self._today()
        last = self.db.last_sync(self.athlete_id, SOURCE, "activities")
        if last is None:
            oldest = today - timedelta(days=backfill_days)
        else:
            oldest = min(last.astimezone(self.tz).date(), today) - timedelta(days=overlap_days)
        acts = self.api.get(
            f"/athlete/{self.intervals_id}/activities",
            "read activities",
            oldest=oldest.isoformat(),
            newest=today.isoformat(),
            fields=ACTIVITY_FIELDS,
        )
        self.db.append_raw(self.athlete_id, SOURCE, "activities", acts)
        rows = [parse_activity(self.athlete_id, a) for a in acts if a.get("start_date_local")]
        # An activity deleted in intervals.icu disappears from our window too.
        self.db.con.execute(
            "DELETE FROM intervals_activity WHERE athlete_id = ? AND date BETWEEN ? AND ?",
            [self.athlete_id, oldest, today],
        )
        self.db.upsert("intervals_activity", rows)
        self.db.set_sync_state(self.athlete_id, SOURCE, "activities", self.now())
        return len(rows)

    def sync_plan(self) -> SyncResult:
        """Planned workouts and races from 5 days back to 14 ahead. The API answer is
        complete for that window, so a session missing from it was removed."""
        now = self.now()
        today = self._today()
        lo, hi = today - timedelta(days=PLAN_BACK_DAYS), today + timedelta(days=PLAN_AHEAD_DAYS)
        evs = self.api.get(
            f"/athlete/{self.intervals_id}/events",
            "read planned workouts",
            oldest=lo.isoformat(),
            newest=hi.isoformat(),
            category=PLAN_CATEGORIES,
        )
        self.db.append_raw(self.athlete_id, SOURCE, "events", evs)
        events = [parse_event(e) for e in evs if not e.get("for_week")]
        res = store_events(
            self.db, self.athlete_id, SOURCE, events, (lo, hi), now, today, trust_empty=True
        )
        self.db.set_sync_state(self.athlete_id, SOURCE, "events", now)
        return res


class IntervalsRecoverySource:
    """Reads ingested intervals.icu wellness from the database. Does not call the API."""

    name = SOURCE

    def __init__(self, db: Database) -> None:
        self.db = db

    def fetch(self, athlete_id: str, start: date, end: date) -> list[RecoveryDay]:
        rows = self.db.query(
            "SELECT * FROM intervals_wellness WHERE athlete_id = ? AND date BETWEEN ? AND ? "
            "ORDER BY date",
            [athlete_id, start, end],
        )
        return [
            RecoveryDay(
                athlete_id=athlete_id,
                date=r["date"],
                source=SOURCE,
                # A day counts once both HRV and resting HR have arrived.
                scored=r["hrv_rmssd_ms"] is not None and r["resting_hr_bpm"] is not None,
                hrv_rmssd_ms=r["hrv_rmssd_ms"],
                resting_hr_bpm=r["resting_hr_bpm"],
                recovery_score=r["readiness"],
                sleep_asleep_min=r["sleep_min"],
            )
            for r in rows
        ]
