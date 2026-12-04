"""Fresh vs fatigued power (durability).

Fatigued power is the best power per duration from efforts that start only once a
ride's work has reached a threshold (1,000 and 2,000 kJ by default; rules.yaml).
It shows how much of a rider's power is left late in a long race.

intervals.icu can do this itself (`fatigue=kj0`), but only once each athlete has
set the thresholds in their own sport settings, which this tool never writes. So
the best efforts are worked out here from each ride's power stream, once per
ride (sources.intervals.sync_fatigue), and combined per period here.

Fresh power is intervals.icu's power curve (model.power). Critical power and W′
are fitted the same way, a 2-parameter work-time fit on the 2 to 20 minute
bests, to both, so the drop compares like with like. intervals.icu's own CP
(MS_2P, shown in the power tiles) can differ by a few watts.

Context only: this never changes the daily status.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta

import numpy as np

from readiness.model.power import DURATIONS, PERIODS, PowerProfile
from readiness.storage.db import Database

FIT_SECS = (120, 300, 600, 1200)  # durations used for the CP fit
MIN_FIT_POINTS = 3
WINDOW_DAYS = 42  # same as model.power's recent period
SEASON_DAYS = 365
TREND_STEP_DAYS = 7


def periods(as_of: date) -> dict[str, tuple[date, date]]:
    """recent: the last 42 days; previous: the 42 days before; season: 365 days.
    The same periods as the power profile."""
    w = timedelta(days=WINDOW_DAYS)
    one = timedelta(days=1)
    return {
        "recent": (as_of - w + one, as_of),
        "previous": (as_of - 2 * w + one, as_of - w),
        "season": (as_of - timedelta(days=SEASON_DAYS) + one, as_of),
    }


# --- one ride ---------------------------------------------------------------------------


def best_after(
    watts: Sequence[float | None],
    after_kj: Sequence[int],
    secs: Sequence[int] = tuple(s for s, _ in DURATIONS),
) -> dict[int, dict[int, float]]:
    """{after_kj: {secs: best mean power}} for efforts that start once the ride's
    work reaches after_kj. Samples are one second apart (intervals.icu streams);
    missing power counts as 0 W. A threshold the ride never reaches, or a duration
    longer than what is left of it, is left out."""
    w = np.asarray(list(watts), dtype=float)
    w = np.where(np.isfinite(w) & (w > 0), w, 0.0)
    cs = np.concatenate(([0.0], np.cumsum(w)))  # cs[k]: joules after k samples
    n = len(w)
    out: dict[int, dict[int, float]] = {}
    for kj in after_kj:
        start = int(np.searchsorted(cs, kj * 1000.0, side="left"))
        best: dict[int, float] = {}
        for s in secs:
            if start + s > n:
                continue
            sums = cs[start + s : n + 1] - cs[start : n - s + 1]
            top = float(sums.max()) / s
            if top > 0:
                best[s] = round(top, 1)
        out[kj] = best
    return out


def work_kj(watts: Sequence[float | None]) -> float:
    w = np.asarray(list(watts), dtype=float)
    return float(np.where(np.isfinite(w) & (w > 0), w, 0.0).sum()) / 1000


# --- critical power ---------------------------------------------------------------------


@dataclass
class CPFit:
    cp: float  # W
    w_prime: float  # J


def fit_cp(points: dict[int, float]) -> CPFit | None:
    """Work = CP · t + W′, least squares over the 2 to 20 minute bests."""
    use = [(s, points[s]) for s in FIT_SECS if points.get(s)]
    if len(use) < MIN_FIT_POINTS:
        return None
    t = np.array([s for s, _ in use], dtype=float)
    work = np.array([s * p for s, p in use], dtype=float)
    cp, w_prime = np.polyfit(t, work, 1)
    if cp <= 0 or w_prime <= 0:
        return None
    return CPFit(float(cp), float(w_prime))


def _pct(new: float | None, old: float | None) -> float | None:
    return None if not new or not old else 100 * (new - old) / old


# --- the profile ------------------------------------------------------------------------


@dataclass
class Effort:
    watts: float
    activity_id: str
    date: date


@dataclass
class FatigueCurve:
    after_kj: int
    rides: int  # rides in the period that reached after_kj
    points: dict[int, Effort] = field(default_factory=dict)

    @property
    def cp(self) -> CPFit | None:
        return fit_cp({s: e.watts for s, e in self.points.items()})


@dataclass
class DurabilityRow:
    secs: int
    label: str
    fresh: float | None
    fatigued: dict[int, Effort | None]

    def drop_pct(self, kj: int) -> float | None:
        e = self.fatigued.get(kj)
        return _pct(e and e.watts, self.fresh)


@dataclass
class Durability:
    after_kj: list[int]
    as_of: date
    rides: list[dict]  # fatigue_ride rows with a "best" dict {after_kj: {secs: watts}}
    fresh: dict[str, dict[int, float]] = field(default_factory=dict)  # period: secs: W

    @property
    def available(self) -> bool:
        return any(any(r["best"].values()) for r in self.rides)

    def _in(self, lo: date, hi: date) -> list[dict]:
        return [r for r in self.rides if lo <= r["date"] <= hi]

    def _curve(self, rides: list[dict], kj: int) -> FatigueCurve:
        c = FatigueCurve(kj, sum(1 for r in rides if r["best"].get(kj)))
        for r in rides:
            for s, w in r["best"].get(kj, {}).items():
                if s not in c.points or w > c.points[s].watts:
                    c.points[s] = Effort(w, r["activity_id"], r["date"])
        return c

    def curve(self, period: str, kj: int) -> FatigueCurve:
        lo, hi = periods(self.as_of)[period]
        return self._curve(self._in(lo, hi), kj)

    def fresh_cp(self, period: str) -> CPFit | None:
        return fit_cp(self.fresh.get(period, {}))

    def cp_drop_pct(self, period: str, kj: int) -> float | None:
        f, c = self.fresh_cp(period), self.curve(period, kj).cp
        return _pct(c and c.cp, f and f.cp)

    def rows(self, period: str) -> list[DurabilityRow]:
        curves = {kj: self.curve(period, kj) for kj in self.after_kj}
        fresh = self.fresh.get(period, {})
        return [
            DurabilityRow(s, label, fresh.get(s), {kj: c.points.get(s) for kj, c in curves.items()})
            for s, label in DURATIONS
        ]

    def headline(self, period: str = "recent") -> tuple[int, float] | None:
        """(after_kj, CP drop %) at the highest threshold with a fit, for the team table."""
        for kj in sorted(self.after_kj, reverse=True):
            pct = self.cp_drop_pct(period, kj)
            if pct is not None:
                return kj, pct
        return None

    def trend(self, kj: int) -> list[tuple[date, float]]:
        """Fatigued CP over rolling 6-week windows, a point a week, for the last year."""
        out = []
        end = self.as_of
        first = self.as_of - timedelta(days=SEASON_DAYS - WINDOW_DAYS)
        while end >= first:
            lo = end - timedelta(days=WINDOW_DAYS - 1)
            fit = self._curve(self._in(lo, end), kj).cp
            if fit is not None:
                out.append((end, fit.cp))
            end -= timedelta(days=TREND_STEP_DAYS)
        return out[::-1]


def durability(
    db: Database,
    athlete_id: str,
    as_of: date,
    after_kj: list[int],
    power: PowerProfile | None = None,
) -> Durability:
    """The rides worked out for the current thresholds, up to as_of."""
    key = thresholds_key(after_kj)
    rides = db.query(
        "SELECT activity_id, date, work_kj FROM fatigue_ride "
        "WHERE athlete_id = ? AND thresholds = ? AND date <= ? ORDER BY date",
        [athlete_id, key, as_of],
    )
    by_id = {r["activity_id"]: {**r, "best": {}} for r in rides}
    for b in db.query(
        "SELECT activity_id, after_kj, secs, watts FROM fatigue_best WHERE athlete_id = ?",
        [athlete_id],
    ):
        r = by_id.get(b["activity_id"])
        if r is not None and b["after_kj"] in after_kj:
            r["best"].setdefault(b["after_kj"], {})[b["secs"]] = b["watts"]
    fresh = {}
    if power is not None:
        for p in PERIODS:
            c = power.curves.get(p)
            if c is not None:
                fresh[p] = {s: pt.watts for s, pt in c.points.items()}
    return Durability(sorted(after_kj), as_of, list(by_id.values()), fresh)


def thresholds_key(after_kj: Sequence[int]) -> str:
    """Stored with each ride, so a change in rules.yaml works the rides out again."""
    return ",".join(str(k) for k in sorted(after_kj))
