"""Rolling baselines from daily recovery data. Pure functions, no I/O.

Windows, for an evaluation date D (all inclusive, by wake-up date):
- recent:   the `recent_days` days ending on D
- baseline: the `baseline_days` days ending the day before the recent window,
            so a bad week does not pull down its own baseline
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from readiness.config import HistoryRules
from readiness.sources.base import RecoveryDay


@dataclass(frozen=True)
class Comparison:
    recent_mean: float
    baseline_mean: float
    baseline_sd: float
    recent_n: int
    baseline_n: int

    @property
    def delta(self) -> float:
        return self.recent_mean - self.baseline_mean

    @property
    def z(self) -> float | None:
        return None if self.baseline_sd == 0 else self.delta / self.baseline_sd


@dataclass(frozen=True)
class SleepSummary:
    last_night_ratio: float | None  # asleep / need for the night ending on D
    three_night_ratio: float | None  # sum asleep / sum need over the 3 nights ending on D
    last_night_asleep_min: float | None
    last_night_need_min: float | None
    nights_available: int


def windows(as_of: date, h: HistoryRules) -> tuple[tuple[date, date], tuple[date, date]]:
    recent = (as_of - timedelta(days=h.recent_days - 1), as_of)
    base_end = recent[0] - timedelta(days=1)
    baseline = (base_end - timedelta(days=h.baseline_days - 1), base_end)
    return recent, baseline


def _values(
    days: Sequence[RecoveryDay], lo: date, hi: date, attr: str, transform=lambda v: v
) -> list[float]:
    out = []
    for d in days:
        if lo <= d.date <= hi and d.scored:
            v = getattr(d, attr)
            if v is not None and v > 0:
                out.append(transform(v))
    return out


def compare(
    days: Sequence[RecoveryDay], as_of: date, h: HistoryRules, attr: str, log: bool = False
) -> Comparison | None:
    """Recent mean vs baseline. None when either window is too thin."""
    (r_lo, r_hi), (b_lo, b_hi) = windows(as_of, h)
    tf = math.log if log else (lambda v: v)
    recent = _values(days, r_lo, r_hi, attr, tf)
    base = _values(days, b_lo, b_hi, attr, tf)
    if len(recent) < h.min_recent_days or len(base) < max(2, h.min_days - h.recent_days):
        return None
    return Comparison(
        recent_mean=statistics.fmean(recent),
        baseline_mean=statistics.fmean(base),
        baseline_sd=statistics.stdev(base),
        recent_n=len(recent),
        baseline_n=len(base),
    )


def history_days(days: Sequence[RecoveryDay], as_of: date, h: HistoryRules) -> int:
    """Scored days available in the recent plus baseline windows."""
    (_, r_hi), (b_lo, _) = windows(as_of, h)
    return sum(1 for d in days if b_lo <= d.date <= r_hi and d.scored)


def sleep_summary(
    days: Sequence[RecoveryDay],
    as_of: date,
    fallback_need_min: float,
    use_baseline_need: bool = True,
) -> SleepSummary:
    by_date = {d.date: d for d in days}

    def night(dt: date) -> tuple[float, float] | None:
        d = by_date.get(dt)
        if d is None or d.sleep_asleep_min is None:
            return None
        need = d.sleep_need_baseline_min if use_baseline_need else d.sleep_need_min
        if not need or need <= 0:
            need = fallback_need_min
        return d.sleep_asleep_min, need

    last = night(as_of)
    nights = [n for i in range(3) if (n := night(as_of - timedelta(days=i))) is not None]
    three = sum(a for a, _ in nights) / sum(n for _, n in nights) if len(nights) == 3 else None
    return SleepSummary(
        last_night_ratio=None if last is None else last[0] / last[1],
        three_night_ratio=three,
        last_night_asleep_min=None if last is None else last[0],
        last_night_need_min=None if last is None else last[1],
        nights_available=len(nights),
    )
