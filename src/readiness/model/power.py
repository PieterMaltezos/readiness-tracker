"""Power profile from intervals.icu: best power per duration and critical power.

Three periods ending on the fetch day: the last 6 weeks, the 6 weeks before them,
and the last 12 months (season best). Critical power (CP) and W′ come from
intervals.icu's 2-parameter model (MS_2P) fitted to each period's best efforts.
Rides only. Like training load, this is context; it never changes the status.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from readiness.storage.db import Database

DURATIONS = [  # (seconds, label) shown in tables and on the chart axis
    (5, "5 s"),
    (15, "15 s"),
    (30, "30 s"),
    (60, "1 min"),
    (120, "2 min"),
    (300, "5 min"),
    (600, "10 min"),
    (1200, "20 min"),
    (1800, "30 min"),
    (3600, "60 min"),
]
PERIODS = ("recent", "previous", "season")
CP_MODEL = "MS_2P"
STALE_DAYS = 2


@dataclass
class CurvePoint:
    secs: int
    watts: float
    wkg: float | None = None
    activity_id: str | None = None


@dataclass
class Curve:
    period: str
    start: date
    end: date
    points: dict[int, CurvePoint] = field(default_factory=dict)

    def at(self, secs: int) -> CurvePoint | None:
        return self.points.get(secs)


@dataclass
class CPModel:
    as_of: date
    cp: int | None
    w_prime: int | None  # J
    weight_kg: float | None = None

    @property
    def cp_wkg(self) -> float | None:
        return None if not self.cp or not self.weight_kg else self.cp / self.weight_kg


def _pct(new: float | None, old: float | None) -> float | None:
    return None if not new or not old else 100 * (new - old) / old


@dataclass
class ProfileRow:
    secs: int
    label: str
    recent: CurvePoint | None
    previous: CurvePoint | None
    season: CurvePoint | None

    @property
    def change_pct(self) -> float | None:
        """Last 6 weeks against the 6 weeks before."""
        return _pct(self.recent and self.recent.watts, self.previous and self.previous.watts)

    @property
    def of_season_pct(self) -> float | None:
        if self.recent is None or self.season is None:
            return None
        return 100 * self.recent.watts / self.season.watts


@dataclass
class PowerProfile:
    fetched: date | None = None  # day the curves were fetched for
    curves: dict[str, Curve] = field(default_factory=dict)
    models: dict[str, CPModel] = field(default_factory=dict)  # by period, as fetched
    cp_history: list[CPModel] = field(default_factory=list)  # recent period, by day

    @property
    def available(self) -> bool:
        return bool(self.curves.get("recent") or self.curves.get("season"))

    def stale(self, as_of: date) -> bool:
        return self.fetched is not None and (as_of - self.fetched).days > STALE_DAYS

    @property
    def recent_cp(self) -> CPModel | None:
        return self.models.get("recent")

    @property
    def cp_change_pct(self) -> float | None:
        prev = self.models.get("previous")
        now = self.recent_cp
        return _pct(now and now.cp, prev and prev.cp)

    @property
    def w_prime_change_pct(self) -> float | None:
        prev = self.models.get("previous")
        now = self.recent_cp
        return _pct(now and now.w_prime, prev and prev.w_prime)

    def rows(self) -> list[ProfileRow]:
        def at(period: str, secs: int) -> CurvePoint | None:
            c = self.curves.get(period)
            return c.at(secs) if c else None

        return [
            ProfileRow(s, label, at("recent", s), at("previous", s), at("season", s))
            for s, label in DURATIONS
        ]


def power_profile(db: Database, athlete_id: str, as_of: date) -> PowerProfile:
    """The latest fetched curves on or before as_of, and the CP trend up to as_of."""
    prof = PowerProfile()
    rows = db.query(
        "SELECT * FROM intervals_power_curve WHERE athlete_id = ? AND as_of <= ? "
        "ORDER BY period, secs",
        [athlete_id, as_of],
    )
    for r in rows:
        c = prof.curves.setdefault(r["period"], Curve(r["period"], r["start_date"], r["end_date"]))
        c.points[r["secs"]] = CurvePoint(r["secs"], r["watts"], r["wkg"], r["activity_id"])
        prof.fetched = r["as_of"]
    models = db.query(
        "SELECT as_of, period, cp, w_prime, weight_kg FROM intervals_power_model "
        "WHERE athlete_id = ? AND model = ? AND as_of <= ? ORDER BY as_of",
        [athlete_id, CP_MODEL, as_of],
    )
    for m in models:
        cp = CPModel(m["as_of"], m["cp"], m["w_prime"], m["weight_kg"])
        if m["period"] == "recent":
            prof.cp_history.append(cp)
        if prof.fetched is not None and m["as_of"] == prof.fetched:
            prof.models[m["period"]] = cp
    return prof
