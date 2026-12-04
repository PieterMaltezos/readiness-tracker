"""Athlete monitoring beyond the numbers: what athletes say, when they are sick or
injured, and how much they eat against what they burn. All from intervals.icu.

Like training load, this is shown next to the status and does not change it.
A day without a nutrition entry stays empty: missing logging never reads as zero.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from readiness.storage.db import Database

FEEL = {1: "strong", 2: "good", 3: "normal", 4: "poor", 5: "weak"}  # intervals.icu scale
WEIGHT_MAX_AGE_DAYS = 30


# --- comments ---------------------------------------------------------------------------


@dataclass
class Comment:
    at: datetime | date
    kind: str  # "wellness" | "activity"
    text: str
    author: str | None = None
    by_athlete: bool = True
    session: str | None = None


@dataclass
class SessionFeel:
    date: date
    session: str
    feel: int | None
    rpe: int | None

    @property
    def feel_label(self) -> str | None:
        return FEEL.get(self.feel) if self.feel else None

    @property
    def rough(self) -> bool:
        """Felt poor or weak, or an RPE of 9 or 10."""
        return (self.feel or 0) >= 4 or (self.rpe or 0) >= 9


def comments(db: Database, athlete_id: str, start: date, end: date) -> list[Comment]:
    """Wellness comments and activity comments, newest first."""
    out = [
        Comment(at=r["date"], kind="wellness", text=r["comments"])
        for r in db.query(
            "SELECT date, comments FROM intervals_wellness WHERE athlete_id = ? "
            "AND date BETWEEN ? AND ? AND comments IS NOT NULL",
            [athlete_id, start, end],
        )
    ]
    out += [
        Comment(
            at=r["created_at"],
            kind="activity",
            text=r["content"],
            author=r["author"],
            by_athlete=r["by_athlete"],
            session=r["name"] or r["sport"],
        )
        for r in db.query(
            "SELECT m.created_at, m.content, m.author, m.by_athlete, a.name, a.sport "
            "FROM intervals_message m LEFT JOIN intervals_activity a "
            "ON a.athlete_id = m.athlete_id AND a.activity_id = m.activity_id "
            "WHERE m.athlete_id = ? AND CAST(m.created_at AS DATE) BETWEEN ? AND ?",
            [athlete_id, start, end],
        )
    ]

    def key(c: Comment) -> datetime:
        if isinstance(c.at, datetime):
            return c.at.replace(tzinfo=None)
        return datetime.combine(c.at, datetime.min.time())

    return sorted(out, key=key, reverse=True)


def session_feels(db: Database, athlete_id: str, start: date, end: date) -> list[SessionFeel]:
    return [
        SessionFeel(r["date"], r["name"] or r["sport"] or "Session", r["feel"], r["rpe"])
        for r in db.query(
            "SELECT date, name, sport, feel, rpe FROM intervals_activity WHERE athlete_id = ? "
            "AND date BETWEEN ? AND ? AND (feel IS NOT NULL OR rpe IS NOT NULL) "
            "ORDER BY date DESC",
            [athlete_id, start, end],
        )
    ]


# --- health -----------------------------------------------------------------------------


@dataclass
class HealthCase:
    category: str  # SICK | INJURED
    start: date
    end: date | None
    name: str | None
    description: str | None

    @property
    def label(self) -> str:
        return "sick" if self.category == "SICK" else "injured"

    def active(self, on: date) -> bool:
        return self.start <= on and (self.end is None or on <= self.end)

    def days(self, as_of: date) -> int:
        last = min(self.end or as_of, as_of)
        return max((last - self.start).days + 1, 0)


def health_cases(db: Database, athlete_id: str, as_of: date, back_days: int = 365) -> list:
    rows = db.query(
        "SELECT * FROM intervals_health WHERE athlete_id = ? AND start_date BETWEEN ? AND ? "
        "ORDER BY start_date DESC",
        [athlete_id, as_of - timedelta(days=back_days), as_of + timedelta(days=60)],
    )
    return [
        HealthCase(r["category"], r["start_date"], r["end_date"], r["name"], r["description"])
        for r in rows
    ]


# --- energy balance -------------------------------------------------------------------


@dataclass
class EnergyDay:
    date: date
    burned_kcal: float = 0.0  # activities only (not basal or daily living)
    work_kj: float = 0.0
    carbs_used_g: float = 0.0
    carbs_on_bike_g: float | None = None
    eaten_kcal: float | None = None  # None: nothing logged
    carbs_g: float | None = None
    protein_g: float | None = None
    fat_g: float | None = None
    weight_kg: float | None = None  # latest known, at most 30 days old

    @property
    def logged(self) -> bool:
        return self.eaten_kcal is not None or self.carbs_g is not None

    @property
    def carbs_g_per_kg(self) -> float | None:
        if self.carbs_g is None or not self.weight_kg:
            return None
        return self.carbs_g / self.weight_kg


@dataclass
class EnergySummary:
    days: list[EnergyDay] = field(default_factory=list)

    @property
    def yesterday(self) -> EnergyDay | None:
        return self.days[-2] if len(self.days) >= 2 else None

    def _avg(self, attr: str, n: int = 7) -> float | None:
        vals = [
            v for d in self.days[-n - 1 : -1] if d.logged and (v := getattr(d, attr)) is not None
        ]
        return sum(vals) / len(vals) if vals else None

    @property
    def logged_days_7(self) -> int:
        return sum(d.logged for d in self.days[-8:-1])

    @property
    def avg_eaten_kcal(self) -> float | None:
        return self._avg("eaten_kcal")

    @property
    def avg_carbs_g_per_kg(self) -> float | None:
        return self._avg("carbs_g_per_kg")

    @property
    def available(self) -> bool:
        return any(d.logged or d.burned_kcal for d in self.days)


def energy(db: Database, athlete_id: str, as_of: date, n_days: int = 56) -> EnergySummary:
    """Per day up to as_of: burned (activities) and eaten (wellness log)."""
    start = as_of - timedelta(days=n_days - 1)
    look = start - timedelta(days=WEIGHT_MAX_AGE_DAYS)
    well = {
        r["date"]: r
        for r in db.query(
            "SELECT date, kcal_consumed, carbs_g, protein_g, fat_g, weight_kg "
            "FROM intervals_wellness WHERE athlete_id = ? AND date BETWEEN ? AND ?",
            [athlete_id, look, as_of],
        )
    }
    acts = {
        r["date"]: r
        for r in db.query(
            "SELECT date, sum(kcal) AS kcal, sum(work_kj) AS kj, sum(carbs_used_g) AS used, "
            "sum(carbs_ingested_g) AS ingested FROM intervals_activity "
            "WHERE athlete_id = ? AND date BETWEEN ? AND ? GROUP BY date",
            [athlete_id, start, as_of],
        )
    }
    weight, weight_on = None, None
    d = look
    days = []
    while d <= as_of:
        w = well.get(d, {})
        if w.get("weight_kg"):
            weight, weight_on = w["weight_kg"], d
        if d >= start:
            a = acts.get(d, {})
            fresh = weight_on is not None and (d - weight_on).days <= WEIGHT_MAX_AGE_DAYS
            days.append(
                EnergyDay(
                    date=d,
                    burned_kcal=a.get("kcal") or 0.0,
                    work_kj=a.get("kj") or 0.0,
                    carbs_used_g=a.get("used") or 0.0,
                    carbs_on_bike_g=a.get("ingested"),
                    eaten_kcal=w.get("kcal_consumed"),
                    carbs_g=w.get("carbs_g"),
                    protein_g=w.get("protein_g"),
                    fat_g=w.get("fat_g"),
                    weight_kg=weight if fresh else None,
                )
            )
        d += timedelta(days=1)
    return EnergySummary(days)
