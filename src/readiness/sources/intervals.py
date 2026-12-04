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
- GET /api/v1/athlete/{id}/power-curves.json?type=Ride&curves=r.<from>.<to>,...
      (checked 2026-12-04) {"list": [curve], "activities": {...}}. A curve's id is
      the requested string; secs, watts (same as values) and watts_per_kg are
      parallel lists; activity_id per point; weight; powerModels: MS_2P,
      MORTON_3P, FFT_CURVES, ECP with criticalPower, wPrime (J), pMax, ftp. The
      date range includes its end date. An athlete without ride power gets an
      empty list. Rides synced from Strava are not available through the API.
- Wellness for future dates (checked 2026-12-04) carries intervals.icu's own
      projection of ctl and atl from the planned workouts: it follows
      x += (load - x) * (1 - exp(-1/42)) for ctl and 1/7 for atl on the summed
      icu_training_load of WORKOUT events (within 0.2), up to the last calendar
      event. Race events (RACE_A/B/C) carry no projection of their own.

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
WELLNESS_FIELDS = (
    "id,hrv,restingHR,sleepSecs,sleepScore,readiness,ctl,atl,rampRate,updated,"
    "kcalConsumed,carbohydrates,protein,fatTotal,weight,comments"
)
ACTIVITY_FIELDS = (
    "id,start_date_local,type,name,moving_time,icu_training_load,paired_event_id,"
    "icu_joules,calories,carbs_used,carbs_ingested,feel,icu_rpe"
)
HEALTH_CATEGORIES = "SICK,INJURED"
HEALTH_BACK_DAYS = 365
HEALTH_AHEAD_DAYS = 60
MESSAGE_DAYS = 14  # comments are read for activities of the last two weeks
MESSAGE_BACKFILL_DAYS = 120  # once per athlete, so older lactate comments are found too
MESSAGE_BACKFILL_STATE = "messages.backfill.v2"  # v2: comments linked to their activity
# Bump when WELLNESS_FIELDS or ACTIVITY_FIELDS grow: the next sync then reloads the
# whole backfill window, so older rows get the new fields too.
FIELDS_VERSION = 2
WELLNESS_STATE = f"wellness.v{FIELDS_VERSION}"
ACTIVITY_STATE = f"activities.v{FIELDS_VERSION}"
PLAN_CATEGORIES = "WORKOUT,RACE_A,RACE_B,RACE_C"
PLAN_BACK_DAYS = 5
PLAN_AHEAD_DAYS = 14
RACE_CATEGORIES = "RACE_A,RACE_B,RACE_C"
SEASON_BACK_DAYS = 365
SEASON_AHEAD_DAYS = 365
PROJECTION_MIN_DAYS = 56  # project at least 8 weeks ahead, races or not
POWER_SPORT = "Ride"
POWER_WINDOW_DAYS = 42
POWER_SEASON_DAYS = 365
POWER_STATE = "power"
FATIGUE_STATE = "fatigue"
FATIGUE_FIELDS = "id,start_date_local,type,icu_joules"
FATIGUE_MAX_STREAMS = 250  # per athlete per run; the rest follow on the next run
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
        "kcal_consumed": num("kcalConsumed"),
        "carbs_g": num("carbohydrates"),
        "protein_g": num("protein"),
        "fat_g": num("fatTotal"),
        "weight_kg": num("weight"),
        "comments": (rec.get("comments") or "").strip() or None,
        "updated_at": datetime.fromisoformat(updated.replace("Z", "+00:00")) if updated else None,
    }


def parse_activity(athlete_id: str, a: dict) -> dict:
    secs = a.get("moving_time")
    load = a.get("icu_training_load")
    paired = a.get("paired_event_id")

    def num(key: str, scale: float = 1.0) -> float | None:
        v = a.get(key)
        return None if v is None else float(v) * scale

    def small_int(key: str, hi: int) -> int | None:
        v = a.get(key)
        return int(v) if isinstance(v, int | float) and 1 <= v <= hi else None

    return {
        "athlete_id": athlete_id,
        "activity_id": str(a["id"]),
        "date": date.fromisoformat(a["start_date_local"][:10]),
        "sport": a.get("type"),
        "moving_min": None if secs is None else secs / 60,
        "training_load": None if load is None else float(load),
        "paired_event_id": None if paired is None else int(paired),
        "name": a.get("name"),
        "work_kj": num("icu_joules", 1 / 1000),
        "kcal": num("calories"),
        "carbs_used_g": num("carbs_used"),
        "carbs_ingested_g": num("carbs_ingested"),
        "feel": small_int("feel", 5),
        "rpe": small_int("icu_rpe", 10),
    }


INDOOR_SPORTS = {"VirtualRide", "VirtualRun"}
GEAR_FIELDS = "id,start_date_local,type,distance,moving_time,gear,trainer"
GEAR_OVERLAP_DAYS = 14
GEAR_RIDE_DAYS = 365


def _day(v) -> date | None:
    return date.fromisoformat(str(v)[:10]) if v else None


def parse_gear(athlete_id: str, g: dict) -> dict | None:
    """One item of /athlete/{id}/gear.json. Distance is in metres, time in seconds
    (checked against a real gear list, 2026-12-04)."""
    if not g.get("id"):
        return None
    dist, secs = g.get("distance"), g.get("time")
    return {
        "athlete_id": athlete_id,
        "gear_id": str(g["id"]),
        "type": g.get("type"),
        "name": (g.get("name") or "").strip() or None,
        "component": bool(g.get("component")),
        "component_ids": [str(c) for c in (g.get("component_ids") or [])],
        "km": None if dist is None else float(dist) / 1000,
        "hours": None if secs is None else float(secs) / 3600,
        "rides": g.get("activities"),
        "purchased": _day(g.get("purchased")),
        "retired": _day(g.get("retired")),
    }


def parse_gear_reminder(athlete_id: str, gear_id: str, r: dict) -> dict | None:
    """A reminder with its limits and what is used. Use is read from the *_used
    fields, not percent_used, so its scale does not matter."""
    if r.get("id") is None:
        return None

    def km(key: str) -> float | None:
        v = r.get(key)
        return None if v is None else float(v) / 1000

    def hours(key: str) -> float | None:
        v = r.get(key)
        return None if v is None else float(v) / 3600

    return {
        "athlete_id": athlete_id,
        "gear_id": gear_id,
        "reminder_id": int(r["id"]),
        "name": r.get("name"),
        "km": km("distance"),
        "hours": hours("time"),
        "rides": r.get("activities"),
        "days": r.get("days"),
        "km_used": km("distance_used"),
        "hours_used": hours("time_used"),
        "rides_used": r.get("activities_used"),
        "days_used": r.get("days_used"),
        "snoozed_until": _day(r.get("snoozed_until")),
    }


def parse_gear_ride(athlete_id: str, a: dict) -> dict | None:
    """A ride with its bike. Activities synced from Strava carry no data (no type)."""
    if not a.get("type") or not a.get("start_date_local"):
        return None
    dist, secs = a.get("distance"), a.get("moving_time")
    return {
        "athlete_id": athlete_id,
        "activity_id": str(a["id"]),
        "date": date.fromisoformat(a["start_date_local"][:10]),
        "sport": a["type"],
        "indoor": bool(a.get("trainer")) or a["type"] in INDOOR_SPORTS,
        "gear_id": (a.get("gear") or {}).get("id"),
        "distance_km": None if dist is None else float(dist) / 1000,
        "moving_h": None if secs is None else secs / 3600,
    }


def parse_message(
    athlete_id: str, intervals_id: str, m: dict, activity_id: str | None = None
) -> dict | None:
    """activity_id: the activity whose comments were read. The API's own
    activity_id field is null on comments (checked 2026-12-04)."""
    content = (m.get("content") or "").strip()
    activity_id = activity_id or m.get("activity_id")
    if m.get("deleted") or not content:
        return None
    return {
        "athlete_id": athlete_id,
        "message_id": int(m["id"]),
        "activity_id": str(activity_id),
        "created_at": datetime.fromisoformat(m["created"].replace("Z", "+00:00")),
        "author": m.get("name"),
        "by_athlete": m.get("athlete_id") == intervals_id,
        "content": content,
    }


def parse_health(athlete_id: str, ev: dict) -> dict:
    end = ev.get("end_date_local")
    start = date.fromisoformat(ev["start_date_local"][:10])
    end_d = date.fromisoformat(end[:10]) if end else None
    # intervals.icu stores multi-day events with an exclusive end at midnight
    if end_d is not None and end_d > start and end[10:].strip("T0:") == "":
        end_d -= timedelta(days=1)
    return {
        "athlete_id": athlete_id,
        "event_id": int(ev["id"]),
        "category": ev["category"],
        "start_date": start,
        "end_date": end_d,
        "name": ev.get("name"),
        "description": (ev.get("description") or "").strip() or None,
    }


def parse_race(athlete_id: str, ev: dict) -> dict:
    return {
        "athlete_id": athlete_id,
        "event_id": int(ev["id"]),
        "priority": ev["category"].removeprefix("RACE_"),
        "date": date.fromisoformat(ev["start_date_local"][:10]),
        "name": ev.get("name") or None,
        "sport": ev.get("type") or None,
        "description": ev.get("description") or None,
    }


def parse_projection(
    athlete_id: str, today: date, end: date, wellness: list[dict], workouts: list[dict]
) -> list[dict]:
    """Future wellness rows (intervals.icu's projection) with the day's planned load."""
    planned: dict[date, float] = {}
    for w in workouts:
        if w.get("for_week") or not w.get("start_date_local") or w.get("category") != "WORKOUT":
            continue
        d = date.fromisoformat(w["start_date_local"][:10])
        planned[d] = planned.get(d, 0.0) + float(w.get("icu_training_load") or 0)
    out = []
    for r in wellness:
        d = date.fromisoformat(r["id"][:10])
        if today <= d <= end:
            out.append(
                {
                    "athlete_id": athlete_id,
                    "date": d,
                    "fetched_on": today,
                    "ctl": r.get("ctl"),
                    "atl": r.get("atl"),
                    "planned_load": planned.get(d, 0.0),
                }
            )
    return out


def power_periods(as_of: date) -> dict[str, tuple[date, date]]:
    """recent: the last 42 days; previous: the 42 days before; season: 365 days."""
    w = timedelta(days=POWER_WINDOW_DAYS)
    return {
        "recent": (as_of - w + timedelta(days=1), as_of),
        "previous": (as_of - 2 * w + timedelta(days=1), as_of - w),
        "season": (as_of - timedelta(days=POWER_SEASON_DAYS - 1), as_of),
    }


def curve_id(lo: date, hi: date) -> str:
    return f"r.{lo.isoformat()}.{hi.isoformat()}"


def parse_power_curve(
    athlete_id: str, period: str, lo: date, hi: date, as_of: date, c: dict
) -> tuple[list[dict], list[dict]]:
    """Curve points and model rows. Points without positive power are dropped."""
    secs = c.get("secs") or []
    watts = c.get("watts") or c.get("values") or []
    wkg = c.get("watts_per_kg") or []
    acts = c.get("activity_id") or []
    points = {}
    for i, s in enumerate(secs):
        w = watts[i] if i < len(watts) else None
        if not isinstance(s, int) or s <= 0 or not isinstance(w, int | float) or w <= 0:
            continue
        k = wkg[i] if i < len(wkg) and isinstance(wkg[i], int | float) and wkg[i] > 0 else None
        points[s] = {
            "athlete_id": athlete_id,
            "period": period,
            "secs": s,
            "as_of": as_of,
            "start_date": lo,
            "end_date": hi,
            "watts": float(w),
            "wkg": None if k is None else float(k),
            "activity_id": None if i >= len(acts) or acts[i] is None else str(acts[i]),
        }
    weight = c.get("weight")
    weight = float(weight) if isinstance(weight, int | float) and weight > 0 else None
    models = []
    for m in c.get("powerModels") or []:
        if not m.get("type"):
            continue

        def pos(key: str, m=m) -> int | None:
            v = m.get(key)
            return round(v) if isinstance(v, int | float) and v > 0 else None

        models.append(
            {
                "athlete_id": athlete_id,
                "as_of": as_of,
                "period": period,
                "model": m["type"],
                "cp": pos("criticalPower"),
                "w_prime": pos("wPrime"),
                "p_max": pos("pMax"),
                "ftp": pos("ftp"),
                "weight_kg": weight,
            }
        )
    return list(points.values()), models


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


def store_fatigue(
    db: Database,
    athlete_id: str,
    activity_id: str,
    day: date,
    watts: list,
    after_kj: list[int],
    now: datetime,
) -> None:
    """One ride's fatigued bests (model.durability). A ride without power is kept
    with no bests, so its stream is not read again."""
    from readiness.model.durability import best_after, thresholds_key, work_kj

    best = best_after(watts, after_kj) if watts else {}
    db.con.execute(
        "DELETE FROM fatigue_best WHERE athlete_id = ? AND activity_id = ?",
        [athlete_id, activity_id],
    )
    db.upsert(
        "fatigue_ride",
        [
            {
                "athlete_id": athlete_id,
                "activity_id": activity_id,
                "date": day,
                "work_kj": work_kj(watts) if watts else None,
                "thresholds": thresholds_key(after_kj),
                "computed_at": now,
            }
        ],
    )
    db.upsert(
        "fatigue_best",
        [
            {
                "athlete_id": athlete_id,
                "activity_id": activity_id,
                "after_kj": kj,
                "secs": s,
                "watts": w,
            }
            for kj, pts in best.items()
            for s, w in pts.items()
        ],
    )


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
        last = self.db.last_sync(self.athlete_id, SOURCE, WELLNESS_STATE)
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
        self.db.set_sync_state(self.athlete_id, SOURCE, WELLNESS_STATE, self.now())
        return len(recs)

    def sync_activities(self, backfill_days: int = 120, overlap_days: int = 7) -> int:
        """Completed activities: hours and training load per day."""
        today = self._today()
        last = self.db.last_sync(self.athlete_id, SOURCE, ACTIVITY_STATE)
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
        self.db.set_sync_state(self.athlete_id, SOURCE, ACTIVITY_STATE, self.now())
        return len(rows)

    def sync_messages(self, days: int = MESSAGE_DAYS) -> int:
        """Comments on the athlete's recent activities (one call per activity). The
        first run per athlete reaches back MESSAGE_BACKFILL_DAYS."""
        backfill = self.db.last_sync(self.athlete_id, SOURCE, MESSAGE_BACKFILL_STATE) is None
        if backfill:
            days = max(days, MESSAGE_BACKFILL_DAYS)
            # Comments stored before v2 have no activity ("None"): read them again.
            self.db.con.execute(
                "DELETE FROM intervals_message WHERE athlete_id = ? AND activity_id = 'None'",
                [self.athlete_id],
            )
        since = self._today() - timedelta(days=days)
        acts = self.db.query(
            "SELECT activity_id FROM intervals_activity WHERE athlete_id = ? AND date >= ?",
            [self.athlete_id, since],
        )
        rows = []
        for a in acts:
            msgs = self.api.get(f"/activity/{a['activity_id']}/messages", "read comments")
            rows += [
                row
                for m in msgs
                if (row := parse_message(self.athlete_id, self.intervals_id, m, a["activity_id"]))
            ]
            self.db.con.execute(
                "DELETE FROM intervals_message WHERE athlete_id = ? AND activity_id = ?",
                [self.athlete_id, a["activity_id"]],
            )
        self.db.upsert("intervals_message", rows)
        if backfill:
            self.db.set_sync_state(self.athlete_id, SOURCE, MESSAGE_BACKFILL_STATE, self.now())
        return len(rows)

    def sync_gear(self, ride_days: int = GEAR_RIDE_DAYS) -> tuple[int, int]:
        """The athlete's gear list (bikes, components, reminders; intervals.icu counts
        the use), bike names from the profile, and rides with their bike: the first
        run reaches back ride_days, later runs the last two weeks. Returns
        (gear items, rides read)."""
        today = self._today()
        items = self.api.get(f"/athlete/{self.intervals_id}/gear.json", "read gear")
        gear = [g for x in items if (g := parse_gear(self.athlete_id, x))]
        reminders = [
            r
            for x in items
            for rm in (x.get("reminders") or [])
            if (r := parse_gear_reminder(self.athlete_id, str(x["id"]), rm))
        ]
        for table in ("intervals_gear", "intervals_gear_reminder"):  # the list is complete
            self.db.con.execute(f"DELETE FROM {table} WHERE athlete_id = ?", [self.athlete_id])
        self.db.upsert("intervals_gear", gear)
        self.db.upsert("intervals_gear_reminder", reminders)

        prof = self.api.profile(self.intervals_id)
        bikes = [
            {"athlete_id": self.athlete_id, "gear_id": str(b["id"]), "name": b.get("name")}
            for b in (prof.get("bikes") or [])
            if b.get("id")
        ]
        self.db.upsert("intervals_bike", bikes)  # kept when a bike is retired there

        first = not self.db.query("SELECT 1 FROM gear_sync WHERE athlete_id = ?", [self.athlete_id])
        start = today - timedelta(days=ride_days if first else GEAR_OVERLAP_DAYS)
        acts = self.api.get(
            f"/athlete/{self.intervals_id}/activities",
            "read rides",
            oldest=start.isoformat(),
            newest=today.isoformat(),
            fields=GEAR_FIELDS,
        )
        rows = [r for a in acts if (r := parse_gear_ride(self.athlete_id, a))]
        self.db.con.execute(  # the window is complete: deleted rides disappear too
            "DELETE FROM gear_ride WHERE athlete_id = ? AND date >= ?", [self.athlete_id, start]
        )
        self.db.upsert("gear_ride", rows)
        self.db.upsert(
            "gear_sync",
            [{"athlete_id": self.athlete_id, "oldest": start, "synced_at": self.now()}],
        )
        return len(gear), len(rows)

    def sync_health(self) -> int:
        """Sick and injured periods: the calendar is complete for the window, so the
        window is replaced as a whole (a deleted entry disappears here too)."""
        today = self._today()
        lo = today - timedelta(days=HEALTH_BACK_DAYS)
        hi = today + timedelta(days=HEALTH_AHEAD_DAYS)
        evs = self.api.get(
            f"/athlete/{self.intervals_id}/events",
            "read sick and injured days",
            oldest=lo.isoformat(),
            newest=hi.isoformat(),
            category=HEALTH_CATEGORIES,
        )
        self.db.append_raw(self.athlete_id, SOURCE, "health", evs)
        self.db.con.execute(
            "DELETE FROM intervals_health WHERE athlete_id = ? AND start_date BETWEEN ? AND ?",
            [self.athlete_id, lo, hi],
        )
        rows = [parse_health(self.athlete_id, e) for e in evs if e.get("start_date_local")]
        self.db.upsert("intervals_health", rows)
        return len(rows)

    def sync_power(self) -> int:
        """Ride power curves and CP models for three periods ending today. Replaces
        the stored curves; the models are kept per day for a CP trend."""
        as_of = self._today()
        periods = power_periods(as_of)
        ids = {curve_id(lo, hi): name for name, (lo, hi) in periods.items()}
        body = self.api.get(
            f"/athlete/{self.intervals_id}/power-curves.json",
            "read power curves",
            type=POWER_SPORT,
            curves=",".join(ids),
        )
        curves = (body.get("list") or []) if isinstance(body, dict) else []
        self.db.append_raw(self.athlete_id, SOURCE, "power-curves", curves)
        points, models = [], []
        for c in curves:
            period = ids.get(c.get("id"))
            if period is None:
                continue
            lo, hi = periods[period]
            p, m = parse_power_curve(self.athlete_id, period, lo, hi, as_of, c)
            points += p
            models += m
        self.db.con.execute(
            "DELETE FROM intervals_power_curve WHERE athlete_id = ?", [self.athlete_id]
        )
        self.db.con.execute(
            "DELETE FROM intervals_power_model WHERE athlete_id = ? AND as_of = ?",
            [self.athlete_id, as_of],
        )
        self.db.upsert("intervals_power_curve", points)
        self.db.upsert("intervals_power_model", models)
        self.db.set_sync_state(self.athlete_id, SOURCE, POWER_STATE, self.now())
        return len(points)

    def sync_fatigue(
        self, after_kj: list[int], max_streams: int = FATIGUE_MAX_STREAMS
    ) -> tuple[int, int]:
        """Fatigued power per ride (model.durability) for the last 12 months. Rides
        with at least the lowest threshold of work have their power stream read
        once, newest first; rides that left the window or were deleted are dropped.
        Returns (rides worked out now, rides left for the next run)."""
        from readiness.model.durability import thresholds_key

        today = self._today()
        oldest = today - timedelta(days=POWER_SEASON_DAYS - 1)
        acts = self.api.get(
            f"/athlete/{self.intervals_id}/activities",
            "read rides",
            oldest=oldest.isoformat(),
            newest=today.isoformat(),
            fields=FATIGUE_FIELDS,
        )
        key = thresholds_key(after_kj)
        low = min(after_kj) * 1000
        rides = {
            str(a["id"]): a
            for a in acts
            if a.get("id") is not None
            and a.get("start_date_local")
            and "Ride" in (a.get("type") or "")
            and (a.get("icu_joules") or 0) >= low
        }
        stored = {
            r["activity_id"]: r["thresholds"]
            for r in self.db.query(
                "SELECT activity_id, thresholds FROM fatigue_ride WHERE athlete_id = ?",
                [self.athlete_id],
            )
        }
        stale = [aid for aid, t in stored.items() if aid not in rides or t != key]
        for table in ("fatigue_best", "fatigue_ride") if stale else ():
            self.db.con.executemany(
                f"DELETE FROM {table} WHERE athlete_id = ? AND activity_id = ?",
                [[self.athlete_id, aid] for aid in stale],
            )
        done = {aid for aid, t in stored.items() if t == key and aid in rides}
        todo = sorted(
            (a for aid, a in rides.items() if aid not in done),
            key=lambda a: a["start_date_local"],
            reverse=True,
        )
        batch = todo[:max_streams]
        failed: list[str] = []
        for a in batch:
            aid = str(a["id"])
            try:
                streams = self.api.get(f"/activity/{aid}/streams.json", "read power", types="watts")
            except Exception as exc:  # retried on the next run
                log.warning("%s: power for ride %s: %s", self.athlete_id, aid, exc)
                failed.append(str(exc))
                continue
            watts = next(
                (
                    s.get("data") or []
                    for s in streams
                    if isinstance(s, dict) and s.get("type") == "watts"
                ),
                [],
            )
            day = date.fromisoformat(a["start_date_local"][:10])
            store_fatigue(self.db, self.athlete_id, aid, day, watts, after_kj, self.now())
        if batch and len(failed) == len(batch):
            raise IntervalsError(f"no ride's power could be read: {failed[-1]}")
        self.db.set_sync_state(self.athlete_id, SOURCE, FATIGUE_STATE, self.now())
        return len(batch) - len(failed), len(todo) - len(batch)

    def sync_season(self) -> tuple[int, int]:
        """Races a year back and ahead, and intervals.icu's fitness projection from
        today to the last race (at least 8 weeks). Returns (races, projected days)."""
        today = self._today()
        lo = today - timedelta(days=SEASON_BACK_DAYS)
        hi = today + timedelta(days=SEASON_AHEAD_DAYS)
        evs = self.api.get(
            f"/athlete/{self.intervals_id}/events",
            "read races",
            oldest=lo.isoformat(),
            newest=hi.isoformat(),
            category=RACE_CATEGORIES,
        )
        self.db.append_raw(self.athlete_id, SOURCE, "races", evs)
        races = [
            parse_race(self.athlete_id, e)
            for e in evs
            if e.get("start_date_local") and str(e.get("category", "")).startswith("RACE_")
        ]
        last = max((r["date"] for r in races if r["date"] >= today), default=today)
        end = min(max(last, today + timedelta(days=PROJECTION_MIN_DAYS)), hi)
        workouts = self.api.get(
            f"/athlete/{self.intervals_id}/events",
            "read planned workouts",
            oldest=today.isoformat(),
            newest=end.isoformat(),
            category="WORKOUT",
        )
        rows = self.api.get(
            f"/athlete/{self.intervals_id}/wellness",
            "read the fitness projection",
            oldest=today.isoformat(),
            newest=end.isoformat(),
            fields="id,ctl,atl",
        )
        self.db.append_raw(self.athlete_id, SOURCE, "projection", rows)
        projection = parse_projection(self.athlete_id, today, end, rows, workouts)
        self.db.con.execute(
            "DELETE FROM intervals_race WHERE athlete_id = ? AND date BETWEEN ? AND ?",
            [self.athlete_id, lo, hi],
        )
        self.db.con.execute(
            "DELETE FROM intervals_projection WHERE athlete_id = ?", [self.athlete_id]
        )
        self.db.upsert("intervals_race", races)
        self.db.upsert("intervals_projection", projection)
        return len(races), len(projection)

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
