"""Everything the dashboard shows, computed without Streamlit so it can be tested."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, timedelta

from readiness.config import Athlete, Rules
from readiness.model.baselines import compare
from readiness.model.durability import Durability, durability
from readiness.model.equipment import Incident, Setup, TodayTyres, incidents, setups, today_tyres
from readiness.model.gear import GearItem, gear
from readiness.model.load import LoadSummary, load_summary
from readiness.model.monitor import (
    Comment,
    EnergySummary,
    HealthCase,
    SessionFeel,
    comments,
    energy,
    health_cases,
    session_feels,
)
from readiness.model.power import PowerProfile, power_profile
from readiness.model.rating import CoachRating, latest, ratings, week_start
from readiness.model.rules import Level, Readiness, Status, evaluate
from readiness.model.season import SeasonView, season
from readiness.model.weather import Conditions, place_of, race_weather, session_weather
from readiness.sources import registry
from readiness.sources.base import PlannedSession, RecoveryDay
from readiness.storage.db import Database

TREND_DAYS = 56  # 8 weeks
AHEAD_DAYS = 7
TEAM_DAYS = 28  # status history shown per athlete on the team page
RECENT_DAYS = 7  # comments and session feel on the team page
FEED_DAYS = 14  # comments and session feel on the athlete page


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
class WeekView:
    """One week: the coach's rating next to the mix of automatic daily statuses."""

    start: date
    rating: CoachRating | None = None
    statuses: dict[str, int] = field(default_factory=dict)  # status value: days


@dataclass
class DashboardData:
    athlete: Athlete
    as_of: date
    today: Readiness
    sessions_today: list[PlannedSession]
    upcoming: list[PlannedSession]  # the next AHEAD_DAYS days after today
    trends: list[TrendPoint] = field(default_factory=list)
    load: LoadSummary | None = None
    comments: list[Comment] = field(default_factory=list)
    feels: list[SessionFeel] = field(default_factory=list)
    health: list[HealthCase] = field(default_factory=list)
    energy: EnergySummary | None = None
    weeks: list[WeekView] = field(default_factory=list)  # oldest first, this week last
    power: PowerProfile | None = None
    durability: Durability | None = None
    season: SeasonView | None = None
    gear: list[GearItem] | None = None  # None: nobody has gear in intervals.icu
    unregistered_bikes: list[str] = field(default_factory=list)
    weather_home: str | None = None  # the home place's label; None: not set up
    weather_today: Conditions | None = None
    weather_days: dict[date, Conditions] = field(default_factory=dict)  # the next days
    race_weather: dict[int, tuple[str | None, Conditions | None]] = field(default_factory=dict)
    tyres: TodayTyres | None = None
    setups: list[Setup] = field(default_factory=list)
    incidents: list[Incident] = field(default_factory=list)  # the last 12 months

    @property
    def this_week(self) -> WeekView | None:
        return self.weeks[-1] if self.weeks else None

    @property
    def active_health(self) -> list[HealthCase]:
        return [h for h in self.health if h.active(self.as_of)]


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


def _days(db: Database, athlete: Athlete, rules: Rules, as_of: date, n: int) -> list[RecoveryDay]:
    h = rules.history
    lookback = timedelta(days=n + h.baseline_days + h.recent_days)
    return registry.recovery_days(db, athlete, as_of - lookback, as_of)


def load(db: Database, athlete: Athlete, rules: Rules, as_of: date) -> DashboardData:
    has = registry.has_recovery(athlete)
    days = _days(db, athlete, rules, as_of, TREND_DAYS)
    today = evaluate(athlete.id, as_of, days, rules, athlete.sleep_need_hours, has)
    sessions_today = registry.planned(db, athlete, as_of, as_of)
    upcoming = registry.planned(
        db, athlete, as_of + timedelta(days=1), as_of + timedelta(days=AHEAD_DAYS)
    )
    trends = trend_points(days, as_of, rules, athlete.sleep_need_hours) if has else []
    home = place_of(db, athlete.id, "home")
    weather_days = {}
    for d in (as_of + timedelta(days=i) for i in range(AHEAD_DAYS + 1)):
        mins = sum(s.duration_min or 0 for s in [*sessions_today, *upcoming] if s.date == d)
        w = session_weather(db, athlete.id, d, mins or None, athlete.tz, rules.weather)
        if w is not None:
            weather_days[d] = w
    today_w = weather_days.get(as_of)
    return DashboardData(
        tyres=today_tyres(
            db,
            athlete.id,
            sessions_today,
            today_w is not None and today_w.wet(rules.weather),
            as_of,
            rules.tyres,
        ),
        setups=setups(db, athlete.id),
        incidents=incidents(db, athlete.id, as_of - timedelta(days=365)),
        weather_home=home and home[1],
        weather_today=weather_days.pop(as_of, None),
        weather_days=weather_days,
        weeks=week_views(db, athlete.id, as_of, trends),
        athlete=athlete,
        as_of=as_of,
        today=today,
        sessions_today=sessions_today,
        upcoming=upcoming,
        trends=trends,
        load=load_summary(db, athlete.id, as_of, upcoming, n_days=TREND_DAYS),
        comments=comments(db, athlete.id, as_of - timedelta(days=FEED_DAYS - 1), as_of),
        feels=session_feels(db, athlete.id, as_of - timedelta(days=FEED_DAYS - 1), as_of),
        health=health_cases(db, athlete.id, as_of),
        energy=energy(db, athlete.id, as_of, n_days=TREND_DAYS),
        power=(power := power_profile(db, athlete.id, as_of) if athlete.intervals_id() else None),
        durability=(
            durability(db, athlete.id, as_of, rules.fatigue.after_kj, power)
            if power is not None
            else None
        ),
        season=(
            sv := season(db, athlete.id, as_of, rules.races) if athlete.intervals_id() else None
        ),
        race_weather={
            r.race.event_id: race_weather(
                db, athlete.id, r.race.event_id, r.race.date, athlete.tz, rules.weather
            )
            for r in (sv.races if sv else [])
        },
        gear=g.current(athlete.id) if (g := gear(db, as_of)) else None,
        unregistered_bikes=[
            f"{u.label} ({u.rides} rides)" for u in (g.unregistered(athlete.id) if g else [])
        ],
    )


def week_views(
    db: Database, athlete_id: str, as_of: date, trends: list[TrendPoint], n_weeks: int = 8
) -> list[WeekView]:
    first = week_start(as_of) - timedelta(weeks=n_weeks - 1)
    by_week = {r.week_start: r for r in ratings(db, athlete_id, first, as_of)}
    weeks = {
        first + timedelta(weeks=i): WeekView(first + timedelta(weeks=i)) for i in range(n_weeks)
    }
    for w in weeks.values():
        w.rating = by_week.get(w.start)
    for p in trends:
        w = weeks.get(week_start(p.date))
        if w is not None:
            w.statuses[p.status] = w.statuses.get(p.status, 0) + 1
    return list(weeks.values())


@dataclass
class TeamRow:
    athlete: Athlete
    today: Readiness
    sessions_today: list[PlannedSession]
    history: list[tuple[date, str]]  # (date, status) for the last TEAM_DAYS days
    latest_data: date | None  # last day with scored recovery
    load: LoadSummary
    health: list[HealthCase] = field(default_factory=list)  # active today
    comments_7d: int = 0
    rough_sessions_7d: int = 0
    feel_sessions_7d: int = 0
    energy: EnergySummary | None = None
    rating: CoachRating | None = None  # this week's, or else last week's
    power: PowerProfile | None = None
    durability: tuple[int, float] | None = None  # (after kJ, CP drop %), last 6 weeks
    season: SeasonView | None = None
    gear: tuple[int, int] | None = None  # (overdue, due soon); None: no gear
    weather: Conditions | None = None  # today's training window at home

    @property
    def rating_is_current(self) -> bool:
        return self.rating is not None and self.rating.week_start == week_start(self.today.date)

    @property
    def flags(self) -> list[str]:
        """Short versions of the flagged reasons, for the team table."""
        m = self.today.metrics
        short = {
            "hrv": lambda: f"HRV z {m['hrv']['z']:+.1f}",
            "resting_hr": lambda: f"RHR {m['resting_hr']['delta_bpm']:+.0f} bpm",
            "sleep_last": lambda: f"sleep {m['sleep']['last_night_ratio']:.0%} last night",
            "sleep_3n": lambda: f"sleep {m['sleep']['three_night_ratio']:.0%} over 3 nights",
        }
        out = []
        for r in self.today.reasons:
            if r.level in (Level.TALK, Level.CAUTION):
                try:
                    out.append(short[r.check]())
                except (KeyError, TypeError):
                    out.append(r.text)
        return out


STATUS_ORDER = [Status.TALK_TO_COACH, Status.CAUTION, Status.INSUFFICIENT, Status.GO]


def load_team(
    db: Database,
    athletes: list[Athlete],
    rules: Rules,
    as_of: date,
    team_gear_athlete: str | None = None,
) -> list[TeamRow]:
    """Every athlete's day at a glance, the ones to look at first on top. The team
    gear account's items are team equipment, not that athlete's own gear."""
    rows = []
    g = gear(db, as_of)
    for a in athletes:
        has = registry.has_recovery(a)
        days = _days(db, a, rules, as_of, TEAM_DAYS)
        today = evaluate(a.id, as_of, days, rules, a.sleep_need_hours, has)
        history = [
            (dt, evaluate(a.id, dt, days, rules, a.sleep_need_hours, has).status.value)
            for dt in (as_of - timedelta(days=i) for i in range(TEAM_DAYS - 1, -1, -1))
        ]
        scored = [d.date for d in days if d.scored]
        week = as_of - timedelta(days=RECENT_DAYS - 1)
        feels = session_feels(db, a.id, week, as_of)
        upcoming = registry.planned(
            db, a, as_of + timedelta(days=1), as_of + timedelta(days=AHEAD_DAYS)
        )
        rows.append(
            TeamRow(
                athlete=a,
                today=today,
                sessions_today=(today_sessions := registry.planned(db, a, as_of, as_of)),
                history=history,
                latest_data=max(scored) if scored else None,
                load=load_summary(db, a.id, as_of, upcoming, n_days=TEAM_DAYS),
                health=[h for h in health_cases(db, a.id, as_of) if h.active(as_of)],
                comments_7d=len(comments(db, a.id, week, as_of)),
                rough_sessions_7d=sum(f.rough for f in feels),
                feel_sessions_7d=len(feels),
                energy=energy(db, a.id, as_of, n_days=RECENT_DAYS + 1),
                rating=latest(db, a.id, as_of),
                power=(power := power_profile(db, a.id, as_of)),
                durability=durability(db, a.id, as_of, rules.fatigue.after_kj, power).headline(),
                season=season(db, a.id, as_of, rules.races),
                weather=session_weather(
                    db,
                    a.id,
                    as_of,
                    sum(s.duration_min or 0 for s in today_sessions) or None,
                    a.tz,
                    rules.weather,
                ),
                gear=(
                    g.attention(a.id)
                    if g and a.id != team_gear_athlete and g.current(a.id)
                    else None
                ),
            )
        )
    rows.sort(key=lambda r: (STATUS_ORDER.index(r.today.status), r.athlete.display_name))
    return rows


STATUS_STYLE = {
    # status: (icon, label, colour from the reference status palette)
    Status.GO.value: ("✓", "Go", "#0aac23"),
    Status.CAUTION.value: ("!", "Caution", "#fbb315"),
    Status.TALK_TO_COACH.value: ("✕", "Talk to coach", "#dc3c3d"),
    Status.INSUFFICIENT.value: ("?", "Insufficient data", "#9c9c9c"),
}


def team_kit(db: Database, athletes: list[Athlete], team_athlete: str | None, as_of: date):
    """The team's own equipment: the gear of the athlete set as the team account."""
    g = gear(db, as_of)
    if g is None or not team_athlete or team_athlete not in {a.id for a in athletes}:
        return []
    return g.current(team_athlete)
