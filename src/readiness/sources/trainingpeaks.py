"""TrainingPeaks Premium calendar feed (.ics): fetch, parse, keep history.

Read-only. The feed URL is a per-athlete secret (READINESS_ATHLETE_<ID>__TP_ICS_URL)
and is never logged or stored. The feed covers a sliding window (5 days back,
14 ahead); moves and removals are only inferred inside that window.

The help-centre articles could not be read from here (bot protection), so the
parser relies on RFC 5545 only and treats every TrainingPeaks-specific detail
(planned time and TSS in the description) as optional.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from icalendar import Calendar

from readiness.sources.base import Intensity, PlannedSession
from readiness.storage.db import Database

log = logging.getLogger(__name__)

SOURCE = "trainingpeaks"
WINDOW_BACK_DAYS = 5
WINDOW_AHEAD_DAYS = 14


class FeedError(RuntimeError):
    pass


# --- fetch --------------------------------------------------------------------------


def fetch_feed(
    url: str,
    http: httpx.Client,
    attempts: int = 3,
    sleep: Callable[[float], None] = time.sleep,
) -> bytes:
    if url.startswith("webcal://"):
        url = "https://" + url.removeprefix("webcal://")
    last = ""
    for i in range(1, attempts + 1):
        try:
            r = http.get(url, follow_redirects=True)
        except httpx.TransportError as exc:
            last = type(exc).__name__
        else:
            if r.status_code == 200:
                if b"BEGIN:VCALENDAR" not in r.content[:2048]:
                    raise FeedError("response is not an iCalendar feed")
                return r.content
            last = f"HTTP {r.status_code}"
            if r.status_code < 500 and r.status_code != 429:
                break
        if i < attempts:
            sleep(2.0 * i)
    # never include the URL: it is a bearer secret
    raise FeedError(f"feed download failed ({last})")


# --- parse --------------------------------------------------------------------------

_PLANNED_TIME = re.compile(
    r"planned\s*(?:time|duration)\s*[:=]?\s*(\d{1,2}):(\d{2})(?::(\d{2}))?", re.I
)
_TSS = re.compile(r"\b(?:planned\s*)?tss\s*[:=]?\s*(\d+(?:\.\d+)?)", re.I)


def _duration_from_text(text: str) -> float | None:
    if m := _PLANNED_TIME.search(text):
        h, mnt, s = int(m[1]), int(m[2]), int(m[3] or 0)
        return h * 60 + mnt + s / 60
    return None


_ACTUAL_LINE = re.compile(
    r"^\s*(actual\b[^:\n]*|speed|avg\b[^:\n]*|average\b[^:\n]*|max\b[^:\n]*|calories|"
    r"elevation\b[^:\n]*|pace)\s*:.*$\n?",
    re.I | re.M,
)
_ACTUAL_TIME = re.compile(r"actual\s*time\s*:\s*(\d{1,2}):(\d{2})(?::(\d{2}))?", re.I)
_WORKOUT_TYPE = re.compile(r"^\s*workout\s*type\s*:\s*(.+?)\s*$", re.I | re.M)


def split_actuals(text: str) -> tuple[str, float | None]:
    """Remove completed-workout lines from a description. Returns the planned text
    and the actual duration in minutes (None if not completed)."""
    actual = None
    if m := _ACTUAL_TIME.search(text):
        actual = int(m[1]) * 60 + int(m[2]) + int(m[3] or 0) / 60
    return _ACTUAL_LINE.sub("", text).strip(), actual


# Session tags: stress that is separate from intensity. Read from the title only:
# descriptions mention other sessions in passing ("los van je hittesessie" means
# "separate from your heat session"), which made description matching unreliable.
TAG_RULES: dict[str, re.Pattern[str]] = {
    "heat": re.compile(r"\b(heat|hitte\w*)\b", re.I),
}


def session_tags(title: str, description: str = "") -> list[str]:
    return [tag for tag, pattern in TAG_RULES.items() if pattern.search(title)]


def _sport(title: str, text: str) -> str | None:
    if m := _WORKOUT_TYPE.search(text):
        return m[1]
    if ":" in title and not _RACE_PREFIX.match(title):
        return title.split(":", 1)[0].strip() or None
    return None


def _tss_from_text(text: str) -> float | None:
    m = _TSS.search(text)
    return float(m[1]) if m else None


@dataclass
class FeedEvent:
    uid: str
    date: date
    title: str
    description: str
    duration_min: float | None
    planned_tss: float | None
    intensity_est: Intensity
    sport: str | None = None
    completed: bool = False
    actual_duration_min: float | None = None
    tags: list[str] = field(default_factory=list)


def parse_feed(ics: bytes, tz: ZoneInfo) -> list[FeedEvent]:
    try:
        cal = Calendar.from_ical(ics)
    except ValueError as exc:
        raise FeedError(f"unparseable feed: {exc}") from exc
    out: dict[str, FeedEvent] = {}
    for ev in cal.walk("VEVENT"):
        if "UID" not in ev or "DTSTART" not in ev:
            log.warning("skipping event without UID or DTSTART")
            continue
        if str(ev.get("STATUS", "")).upper() == "CANCELLED":
            continue
        start = ev.decoded("DTSTART")
        if isinstance(start, datetime):
            start_local = start.astimezone(tz) if start.tzinfo else start.replace(tzinfo=tz)
            day = start_local.date()
        else:
            day = start
        title = str(ev.get("SUMMARY", "")).strip()
        desc, actual = split_actuals(str(ev.get("DESCRIPTION", "")).strip())
        duration = _duration_from_text(desc)
        if duration is None and isinstance(start, datetime) and "DTEND" in ev:
            end = ev.decoded("DTEND")
            if isinstance(end, datetime):
                mins = (end - start).total_seconds() / 60
                duration = mins if 0 < mins < 24 * 60 else None
        uid = str(ev["UID"])
        out[uid] = FeedEvent(
            uid=uid,
            date=day,
            title=title,
            description=desc,
            duration_min=duration,
            planned_tss=_tss_from_text(desc),
            intensity_est=estimate_intensity(title, desc, duration),
            sport=_sport(title, desc),
            completed=actual is not None,
            actual_duration_min=actual,
            tags=session_tags(title, desc),
        )
    return list(out.values())


# --- intensity ---------------------------------------------------------------------
#
# Order: race marker, then highest training zone, then % targets, then keywords
# (English and Dutch). The title (the coach's summary) is read first; the
# description is used only when the title gives no signal, because descriptions
# mix warm-up, recovery and prose ("hoger tempo" in a Fatmax ride is not tempo).

_RACE_PREFIX = re.compile(r"^\s*[ABC]\s*:", re.I)  # A/B/C priority race events
_ZONE = re.compile(r"\b(?:z|zone\s*)([1-7])(?:[a-z]{1,2})?\b", re.I)  # Z2U, Z5S, Zone 3
_PCT = re.compile(r"(\d{2,3})\s*(?:-\s*(\d{2,3}))?\s*%")
HARD_ZONE = 4  # Z4 threshold and above
MODERATE_ZONE = 3
HARD_PCT = 95
MODERATE_PCT = 85

_HARD = re.compile(
    r"\b(race|wedstrijd|koers|criterium|crit|vo2\s*max|vo2|aeroob\s*maximum|anaeroob|"
    r"anaerobic|threshold|ftp\s*test|sprints?|max\s*effort|over[-\s]?unders?|"
    r"hill\s*repeats?)\b",
    re.I,
)
_MODERATE = re.compile(
    r"\b(sweet\s*spot|tempo|steady\s*state|strength|gym|weights|muscular\s*endurance|"
    r"fartlek|krachttraining)\b",
    re.I,
)
_EASY = re.compile(
    r"\b(recovery|easy|endurance|aerobic|base|spin|rest|day\s*off|mobility|yoga|"
    r"stretch(?:ing)?|walk|conversational|fatmax|herstel\w*|rust\w*|duur\w*)\b",
    re.I,
)


_RANK = {Intensity.UNKNOWN: 0, Intensity.EASY: 1, Intensity.MODERATE: 2, Intensity.HARD: 3}


def _structured(text: str) -> Intensity:
    """Zones, else % targets. Explicit numbers from the coach."""
    zones = [int(z) for z in _ZONE.findall(text)]
    if zones:
        top = max(zones)
        if top >= HARD_ZONE:
            return Intensity.HARD
        return Intensity.MODERATE if top >= MODERATE_ZONE else Intensity.EASY
    pcts = [int(b or a) for a, b in _PCT.findall(text)]
    if pcts:
        top = max(pcts)
        if top >= HARD_PCT:
            return Intensity.HARD
        return Intensity.MODERATE if top >= MODERATE_PCT else Intensity.EASY
    return Intensity.UNKNOWN


def _keywords(text: str) -> Intensity:
    for pattern, level in (
        (_HARD, Intensity.HARD),
        (_MODERATE, Intensity.MODERATE),
        (_EASY, Intensity.EASY),
    ):
        if pattern.search(text):
            return level
    return Intensity.UNKNOWN


def estimate_intensity(title: str, description: str, duration_min: float | None) -> Intensity:
    """1. race marker; 2. zones or % in the title (decisive); 3. the higher of the
    title keywords and the description's zones or %; 4. description keywords."""
    if _RACE_PREFIX.match(title):
        return Intensity.HARD
    if (t := _structured(title)) is not Intensity.UNKNOWN:
        return t
    best = max(_keywords(title), _structured(description), key=_RANK.__getitem__)
    return best if best is not Intensity.UNKNOWN else _keywords(description)


# --- store ------------------------------------------------------------------------


@dataclass
class SyncResult:
    as_of: date
    seen: int = 0
    added: list[str] = field(default_factory=list)
    moved: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    restored: list[str] = field(default_factory=list)


def window(as_of: date) -> tuple[date, date]:
    return as_of - timedelta(days=WINDOW_BACK_DAYS), as_of + timedelta(days=WINDOW_AHEAD_DAYS)


def removal_window(as_of: date) -> tuple[date, date]:
    """Feed window shrunk by a day at each edge: the server's "today" may be in
    another timezone, so edge days can drop out without being removed."""
    lo, hi = window(as_of)
    return lo + timedelta(days=1), hi - timedelta(days=1)


def _content_key(e: FeedEvent) -> tuple:
    return (e.title, e.description, e.duration_min, e.planned_tss)


def store_feed(
    db: Database,
    athlete_id: str,
    ics: bytes,
    tz: ZoneInfo,
    now: datetime | None = None,
) -> SyncResult:
    """Parse the feed, keep the raw text, and store the events."""
    now = now or datetime.now(UTC)
    as_of = now.astimezone(tz).date()
    events = parse_feed(ics, tz)
    db.append_raw(athlete_id, SOURCE, "ics", {"ics": ics.decode("utf-8", "replace")})
    res = store_events(
        db, athlete_id, SOURCE, events, removal_window(as_of), now, as_of, trust_empty=False
    )
    db.set_sync_state(athlete_id, SOURCE, "ics", now)
    return res


def store_events(
    db: Database,
    athlete_id: str,
    source: str,
    events: list[FeedEvent],
    removal: tuple[date, date],
    now: datetime,
    as_of: date,
    trust_empty: bool = False,
) -> SyncResult:
    """Upsert planned sessions from one source, record history, and mark sessions
    of that source that disappeared inside the removal window. Sessions from other
    sources are never touched. With trust_empty False, an empty list is treated as
    a fetch problem rather than "everything was removed"."""
    lo, hi = removal
    res = SyncResult(as_of=as_of, seen=len(events))
    existing = {
        r["uid"]: r
        for r in db.query(
            "SELECT * FROM planned_session WHERE athlete_id = ? "
            "AND coalesce(source, 'trainingpeaks') = ?",
            [athlete_id, source],
        )
    }
    history: list[dict] = []
    rows: list[dict] = []
    for e in events:
        old = existing.get(e.uid)
        if old is None:
            change = "added"
            res.added.append(e.uid)
            first_seen = now
        else:
            first_seen = old["first_seen_at"]
            if old["removed_at"] is not None:
                change = "restored"
                res.restored.append(e.uid)
            elif old["date"] != e.date:
                change = "moved"
                res.moved.append(e.uid)
            elif (
                old["title"],
                old["description"],
                old["duration_min"],
                old["planned_tss"],
            ) != _content_key(e):
                change = "changed"
                res.changed.append(e.uid)
            else:
                change = None
        rows.append(
            {
                "athlete_id": athlete_id,
                "uid": e.uid,
                "date": e.date,
                "title": e.title,
                "description": e.description,
                "duration_min": e.duration_min,
                "planned_tss": e.planned_tss,
                "intensity_est": e.intensity_est.value,
                "sport": e.sport,
                "completed": e.completed,
                "actual_duration_min": e.actual_duration_min,
                "tags": e.tags,
                "source": source,
                "first_seen_at": first_seen,
                "last_seen_at": now,
                "removed_at": None,
            }
        )
        if change:
            history.append(
                {
                    "athlete_id": athlete_id,
                    "uid": e.uid,
                    "seen_at": now,
                    "change": change,
                    "date": e.date,
                    "previous_date": old["date"] if old else None,
                    "title": e.title,
                    "duration_min": e.duration_min,
                    "intensity_est": e.intensity_est.value,
                }
            )

    seen_uids = {e.uid for e in events}
    if events or trust_empty:
        for uid, old in existing.items():
            if old["removed_at"] is None and uid not in seen_uids and lo <= old["date"] <= hi:
                rows.append({**old, "source": source, "removed_at": now})
                res.removed.append(uid)
                history.append(
                    {
                        "athlete_id": athlete_id,
                        "uid": uid,
                        "seen_at": now,
                        "change": "removed",
                        "date": old["date"],
                        "previous_date": None,
                        "title": old["title"],
                        "duration_min": old["duration_min"],
                        "intensity_est": old["intensity_est"],
                    }
                )
    elif existing:
        log.warning(
            "%s plan for %s is empty; not marking any session as removed", source, athlete_id
        )

    db.upsert("planned_session", rows)
    db.upsert("planned_session_history", history)
    return res


class TrainingPeaksPlanSource:
    """Active (not removed) planned sessions from the database, whatever their source."""

    name = SOURCE

    def __init__(self, db: Database) -> None:
        self.db = db

    def fetch(self, athlete_id: str, start: date, end: date) -> list[PlannedSession]:
        rows = self.db.query(
            "SELECT * FROM planned_session WHERE athlete_id = ? AND removed_at IS NULL "
            "AND date BETWEEN ? AND ? ORDER BY date, title",
            [athlete_id, start, end],
        )
        return [
            PlannedSession(
                athlete_id=athlete_id,
                uid=r["uid"],
                date=r["date"],
                title=r["title"],
                description=r["description"] or "",
                duration_min=r["duration_min"],
                planned_tss=r["planned_tss"],
                intensity_est=Intensity(r["intensity_est"]),
                tags=list(r["tags"] or []),
            )
            for r in rows
        ]
