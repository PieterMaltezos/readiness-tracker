"""Everything the dashboard shows, computed without Streamlit so it can be tested."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, timedelta

from readiness.config import Athlete, RecoverySourceKind, Rules
from readiness.model.baselines import compare
from readiness.model.rules import Readiness, Status, evaluate
from readiness.sources.base import NutritionTarget, PlannedSession, RecoveryDay
from readiness.sources.trainingpeaks import TrainingPeaksPlanSource
from readiness.sources.whoop import WhoopRecoverySource
from readiness.storage.db import Database

TREND_DAYS = 56  # 8 weeks
AHEAD_DAYS = 7


@dataclass
class TrendPoint:
    date: date
    status: str
    hrv_ms: float | None = None
    hrv_mean7_ms: float | None = None
    hrv_base_ms: float | None = None
    hrv_base_lo_ms: float | None = None  # baseline mean - 1 SD (log scale)
    hrv_base_hi_ms: float | None = None
    rhr_bpm: float | None = None
    rhr_mean7_bpm: float | None = None
    rhr_base_bpm: float | None = None
    asleep_h: float | None = None
    need_h: float | None = None


@dataclass
class DashboardData:
    athlete: Athlete
    as_of: date
    today: Readiness
    sessions_today: list[PlannedSession]
    upcoming: list[PlannedSession]  # the next AHEAD_DAYS days after today
    nutrition_today: NutritionTarget | None
    trends: list[TrendPoint] = field(default_factory=list)


def _round(v: float | None, n: int = 1) -> float | None:
    return None if v is None else round(v, n)


def trend_points(
    days: list[RecoveryDay],
    as_of: date,
    rules: Rules,
    sleep_need_hours: float,
    n_days: int = TREND_DAYS,
) -> list[TrendPoint]:
    by_date = {d.date: d for d in days}
    use_base = rules.sleep.need_basis.value == "baseline"
    out = []
    for i in range(n_days - 1, -1, -1):
        dt = as_of - timedelta(days=i)
        r = evaluate("_", dt, days, rules, sleep_need_hours)
        p = TrendPoint(date=dt, status=r.status.value)
        d = by_date.get(dt)
        if d is not None:
            if d.scored:
                p.hrv_ms = d.hrv_rmssd_ms
                p.rhr_bpm = d.resting_hr_bpm
            if d.sleep_asleep_min is not None:
                p.asleep_h = round(d.sleep_asleep_min / 60, 2)
            need = d.sleep_need_baseline_min if use_base else d.sleep_need_min
            p.need_h = round((need or sleep_need_hours * 60) / 60, 2)
        hrv = compare(days, dt, rules.history, "hrv_rmssd_ms", log=True)
        if hrv is not None:
            p.hrv_mean7_ms = _round(math.exp(hrv.recent_mean))
            p.hrv_base_ms = _round(math.exp(hrv.baseline_mean))
            p.hrv_base_lo_ms = _round(math.exp(hrv.baseline_mean - hrv.baseline_sd))
            p.hrv_base_hi_ms = _round(math.exp(hrv.baseline_mean + hrv.baseline_sd))
        rhr = compare(days, dt, rules.history, "resting_hr_bpm")
        if rhr is not None:
            p.rhr_mean7_bpm = _round(rhr.recent_mean)
            p.rhr_base_bpm = _round(rhr.baseline_mean)
        out.append(p)
    return out


def load(db: Database, athlete: Athlete, rules: Rules, as_of: date) -> DashboardData:
    h = rules.history
    has_recovery = athlete.recovery_source is RecoverySourceKind.WHOOP
    lookback = timedelta(days=TREND_DAYS + h.baseline_days + h.recent_days)
    days = (
        WhoopRecoverySource(db).fetch(athlete.id, as_of - lookback, as_of) if has_recovery else []
    )
    today = evaluate(athlete.id, as_of, days, rules, athlete.sleep_need_hours, has_recovery)
    plans = TrainingPeaksPlanSource(db)
    sessions_today = plans.fetch(athlete.id, as_of, as_of)
    upcoming = plans.fetch(
        athlete.id, as_of + timedelta(days=1), as_of + timedelta(days=AHEAD_DAYS)
    )
    trends = trend_points(days, as_of, rules, athlete.sleep_need_hours) if has_recovery else []
    return DashboardData(
        athlete=athlete,
        as_of=as_of,
        today=today,
        sessions_today=sessions_today,
        upcoming=upcoming,
        nutrition_today=None,  # Phase 5
        trends=trends,
    )


STATUS_STYLE = {
    # status: (icon, label, colour from the reference status palette)
    Status.GO.value: ("✓", "Go", "#0aac23"),
    Status.CAUTION.value: ("!", "Caution", "#fbb315"),
    Status.TALK_TO_COACH.value: ("✕", "Talk to coach", "#dc3c3d"),
    Status.INSUFFICIENT.value: ("?", "Insufficient data", "#9c9c9c"),
}
