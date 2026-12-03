"""Training load context from intervals.icu: fitness, fatigue, form, hours and load.

Shown next to the readiness status; it does not change the status. intervals.icu
computes fitness (CTL, 42-day average of daily load) and fatigue (ATL, 7-day
average). Form is fitness minus fatigue. Form zones follow intervals.icu's
convention on form as a percentage of fitness.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from readiness.sources.base import PlannedSession
from readiness.storage.db import Database

# (lower bound of form % of fitness, label), checked top-down
FORM_ZONES = [
    (20.0, "transition"),
    (5.0, "fresh"),
    (-10.0, "grey zone"),
    (-30.0, "optimal"),
    (float("-inf"), "high risk"),
]
WEEKS_COMPARED = 4


def form_zone(form_pct: float | None) -> str | None:
    if form_pct is None:
        return None
    return next(label for lo, label in FORM_ZONES if form_pct >= lo)


@dataclass
class LoadDay:
    date: date
    ctl: float | None = None
    atl: float | None = None
    hours: float = 0.0
    load: float = 0.0


@dataclass
class LoadSummary:
    as_of: date
    fitness: float | None = None  # CTL
    fatigue: float | None = None  # ATL
    ramp_rate: float | None = None
    hours_7d: float = 0.0
    load_7d: float = 0.0
    hours_weekly_avg: float | None = None  # the 4 weeks before the last 7 days
    load_weekly_avg: float | None = None
    planned_hours_7d: float | None = None  # the next 7 days
    planned_load_7d: float | None = None
    days: list[LoadDay] = field(default_factory=list)

    @property
    def available(self) -> bool:
        return self.fitness is not None or any(d.hours for d in self.days)

    @property
    def form(self) -> float | None:
        if self.fitness is None or self.fatigue is None:
            return None
        return self.fitness - self.fatigue

    @property
    def form_pct(self) -> float | None:
        if self.form is None or not self.fitness:
            return None
        return 100 * self.form / self.fitness

    @property
    def zone(self) -> str | None:
        return form_zone(self.form_pct)


def load_summary(
    db: Database,
    athlete_id: str,
    as_of: date,
    upcoming: list[PlannedSession] | None = None,
    n_days: int = 56,
) -> LoadSummary:
    start = as_of - timedelta(days=max(n_days, 7 * (WEEKS_COMPARED + 1)) - 1)
    wellness = {
        r["date"]: r
        for r in db.query(
            "SELECT date, ctl, atl, ramp_rate FROM intervals_wellness "
            "WHERE athlete_id = ? AND date BETWEEN ? AND ?",
            [athlete_id, start, as_of],
        )
    }
    acts = db.query(
        "SELECT date, sum(moving_min) AS minutes, sum(training_load) AS load "
        "FROM intervals_activity WHERE athlete_id = ? AND date BETWEEN ? AND ? GROUP BY date",
        [athlete_id, start, as_of],
    )
    per_day = {r["date"]: r for r in acts}
    days = []
    d = start
    while d <= as_of:
        w = wellness.get(d, {})
        a = per_day.get(d, {})
        days.append(
            LoadDay(
                date=d,
                ctl=w.get("ctl"),
                atl=w.get("atl"),
                hours=(a.get("minutes") or 0.0) / 60,
                load=a.get("load") or 0.0,
            )
        )
        d += timedelta(days=1)

    s = LoadSummary(as_of=as_of, days=days[-n_days:])
    latest = next((x for x in reversed(days) if x.ctl is not None), None)
    if latest is not None and latest.date >= as_of - timedelta(days=2):
        s.fitness, s.fatigue = latest.ctl, latest.atl
        s.ramp_rate = wellness[latest.date]["ramp_rate"]
    last7 = days[-7:]
    s.hours_7d = sum(x.hours for x in last7)
    s.load_7d = sum(x.load for x in last7)
    # Weekly averages over the 4 weeks before the last 7 days, counting only days
    # since the athlete's data starts (a new athlete has no zero-filled weeks).
    known = set(wellness) | set(per_day)
    before = [x for x in days[-7 * (WEEKS_COMPARED + 1) : -7] if known and x.date >= min(known)]
    if len(before) >= 7:
        weeks = len(before) / 7
        s.hours_weekly_avg = sum(x.hours for x in before) / weeks
        s.load_weekly_avg = sum(x.load for x in before) / weeks
    if upcoming is not None:
        s.planned_hours_7d = sum((p.duration_min or 0) for p in upcoming) / 60
        tss = [p.planned_tss for p in upcoming if p.planned_tss is not None]
        s.planned_load_7d = sum(tss) if tss else None
    return s
