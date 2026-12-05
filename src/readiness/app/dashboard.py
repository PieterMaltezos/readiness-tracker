"""Streamlit dashboard. It reads the local database; its only write is the coach's
weekly rating, to that same local database. It never writes to any service.

uv run readiness dashboard                  # team overview, then any athlete
uv run readiness dashboard --athlete me     # open on one athlete
uv run readiness dashboard --fixtures       # synthetic data
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta

import altair as alt
import duckdb
import pandas as pd
import streamlit as st

from readiness.app.data import (
    STATUS_STYLE,
    TEAM_DAYS,
    DashboardData,
    TeamRow,
    WeekView,
    load,
    load_team,
    team_kit,
)
from readiness.config import Athlete, Rules, Settings, WeatherRules, load_athletes, load_rules
from readiness.model.durability import Durability
from readiness.model.equipment import (
    CONDITIONS,
    INCIDENT_KINDS,
    WHERE,
    Incident,
    Setup,
    TodayTyres,
    add_incident,
    delete_incident,
    delete_setup,
    incidents,
    save_setup,
)
from readiness.model.gear import STATUS_STYLE as GEAR_STATUS
from readiness.model.gear import GearItem, gear
from readiness.model.load import LoadSummary
from readiness.model.monitor import EnergySummary
from readiness.model.power import DURATIONS, PowerProfile
from readiness.model.rating import NOTE_MAX, RATING_STYLE, RATINGS, clear_rating, set_rating
from readiness.model.rules import Level
from readiness.model.season import RaceReadiness, SeasonView
from readiness.model.weather import Conditions
from readiness.sources.base import PlannedSession
from readiness.sources.openmeteo import FORECAST_DAYS
from readiness.storage.db import Database

# Reference palette: categorical slot 1 for the measured series, neutrals for context.
SERIES = "#257de0"
FATIGUE = "#f47230"  # categorical slot 2
NEUTRAL = "#9c9c9c"
BAND = "#cfcfcf"
NEED = "#444444"  # reads over the blue bars
INTENSITY_LABEL = {"easy": "Easy", "moderate": "Moderate", "hard": "Hard", "unknown": "Unknown"}


TEAM = "Team"


def _args() -> argparse.Namespace:
    p = argparse.ArgumentParser()
    p.add_argument("--athlete")
    p.add_argument("--fixtures", action="store_true")
    p.add_argument("--date")
    return p.parse_known_args(sys.argv[1:])[0]


@st.cache_resource
def _fixture_db() -> Database:
    from readiness.app.fixtures import fixture_database

    return fixture_database("me")


def _context(args: argparse.Namespace) -> tuple[list[Athlete], Rules, date, Database]:
    settings = Settings()
    rules = load_rules(settings.rules_file)
    if args.fixtures:
        from readiness.app.fixtures import FIXTURE_AS_OF, fixture_roster

        as_of = date.fromisoformat(args.date) if args.date else FIXTURE_AS_OF
        return fixture_roster(), rules, as_of, _fixture_db()
    athletes = load_athletes(settings.athletes_file).athletes
    tz = athletes[0].tz if athletes else None
    as_of = date.fromisoformat(args.date) if args.date else datetime.now(tz).date()
    path = settings.data_dir / "readiness.duckdb"
    if not path.exists():
        st.error(f"No database at {path}. Run `readiness morning` first.")
        st.stop()
    try:
        # Bring an older database up to the current schema, then read only, so the
        # dashboard never blocks the morning job for longer than one page load.
        Database(path).close()
        return athletes, rules, as_of, Database(path, read_only=True)
    except (duckdb.IOException, duckdb.ConnectionException):
        # Another process (the morning job) or a rating being saved holds the file.
        st.warning("The morning job is updating the data. Reload in a minute.")
        st.stop()


@contextmanager
def _writable(args: argparse.Namespace) -> Iterator[Database]:
    """A short-lived write connection, for the coach rating only."""
    if args.fixtures:
        yield _fixture_db()
        return
    db = Database(Settings().data_dir / "readiness.duckdb")
    try:
        yield db
    finally:
        db.close()


# --- pieces -------------------------------------------------------------------------------


def _session_line(s: PlannedSession) -> str:
    kind = " · ".join([INTENSITY_LABEL[s.intensity_est.value], *s.tags])
    dur = f"{s.duration_min:.0f} min" if s.duration_min else "no duration"
    return f"**{s.title}**  \n{kind} · {dur}"


def _fmt(v: float | None, fmt: str = "{:.0f}") -> str:
    return "–" if v is None else fmt.format(v)


def load_tiles(ls: LoadSummary) -> None:
    st.subheader("Training load")
    if not ls.available:
        st.write("No training load yet: set an intervals.icu athlete id for this athlete.")
        return
    c = st.columns(6)
    ramp = None if ls.ramp_rate is None else f"{ls.ramp_rate:+.1f} ramp"
    c[0].metric("Fitness (CTL)", _fmt(ls.fitness), ramp, delta_color="off", delta_arrow="off")
    c[1].metric("Fatigue (ATL)", _fmt(ls.fatigue))
    form = None if ls.form is None else f"{ls.form:+.0f}"
    zone = None if ls.zone is None else f"{ls.form_pct:+.0f}% · {ls.zone}"
    c[2].metric("Form (TSB)", form or "–", zone, delta_color="off", delta_arrow="off")
    avg_h = None if ls.hours_weekly_avg is None else f"avg {ls.hours_weekly_avg:.1f} h/wk"
    c[3].metric(
        "Hours, last 7 days", f"{ls.hours_7d:.1f}", avg_h, delta_color="off", delta_arrow="off"
    )
    avg_l = None if ls.load_weekly_avg is None else f"avg {ls.load_weekly_avg:.0f}/wk"
    c[4].metric(
        "Load, last 7 days", f"{ls.load_7d:.0f}", avg_l, delta_color="off", delta_arrow="off"
    )
    planned = None if ls.planned_load_7d is None else f"load {ls.planned_load_7d:.0f}"
    c[5].metric(
        "Planned, next 7 days",
        f"{ls.planned_hours_7d or 0:.1f} h",
        planned,
        delta_color="off",
        delta_arrow="off",
    )


def load_chart(ls: LoadSummary) -> alt.LayerChart:
    df = pd.DataFrame([vars(d) for d in ls.days])
    df["date"] = pd.to_datetime(df["date"])
    df["date_end"] = df["date"] + pd.Timedelta(days=1)
    lines = df.melt(id_vars=["date"], value_vars=["ctl", "atl"], var_name="m", value_name="v")
    lines["m"] = lines["m"].map({"ctl": "Fitness", "atl": "Fatigue"})
    x = alt.X("date:T", title=None, axis=alt.Axis(format="%-d %b", grid=False))
    bars = (
        alt.Chart(df)
        .mark_rect(color=BAND, stroke="white", strokeWidth=1)
        .encode(
            x=x,
            x2="date_end:T",
            y=alt.Y("load:Q", title="load"),
            y2=alt.datum(0),
            tooltip=[
                alt.Tooltip("date:T", format="%a %-d %b"),
                alt.Tooltip("load:Q", title="Load", format=".0f"),
                alt.Tooltip("hours:Q", title="Hours", format=".1f"),
            ],
        )
    )
    curves = (
        alt.Chart(lines)
        .mark_line(strokeWidth=2.5)
        .encode(
            x=x,
            y="v:Q",
            color=alt.Color(
                "m:N",
                scale=alt.Scale(domain=["Fitness", "Fatigue"], range=[SERIES, FATIGUE]),
                legend=alt.Legend(title=None, orient="top"),
            ),
            tooltip=[
                alt.Tooltip("date:T", format="%a %-d %b"),
                "m:N",
                alt.Tooltip("v:Q", title="Value", format=".0f"),
            ],
        )
    )
    return alt.layer(bars, curves, title="Fitness, fatigue and daily load").properties(height=300)


VERDICT_STYLE = {  # verdict: (icon, colour from the reference status palette)
    "on track": ("🟢", "#0aac23"),
    "too tired": ("🔴", "#dc3c3d"),
    "too fresh": ("🟠", "#fbb315"),
    "not planned yet": ("⚪", "#9c9c9c"),
    "no data": ("⚪", "#9c9c9c"),
    "done": ("✓", "#9c9c9c"),
}
PRIORITY_SIZE = {"A": 320, "B": 160, "C": 70}


def _verdict(r: RaceReadiness) -> str:
    return f"{VERDICT_STYLE[r.verdict][0]} {r.verdict}"


def _shown(r: RaceReadiness) -> bool:
    """Past the plan the projection is only rest: its numbers would mislead."""
    return r.verdict != "not planned yet"


def _form_text(r: RaceReadiness) -> str:
    if r.form_pct is None or not _shown(r):
        return "–"
    return f"{r.form_pct:+.0f}% {r.zone}"


def _fitness_text(r: RaceReadiness) -> str:
    return _fmt(r.fitness) if _shown(r) else "–"


def _when(days: int) -> str:
    if days == 0:
        return "today"
    return f"in {days} d" if days > 0 else f"{-days} d ago"


def season_tiles(v: SeasonView) -> None:
    st.subheader("Season and races")
    if not v.races:
        st.write("No A, B or C races in the intervals.icu calendar for the coming year.")
    focus = v.next_a_race or v.next_race
    if focus is not None:
        off = {"delta_color": "off", "delta_arrow": "off"}
        r = focus
        c = st.columns(4)
        c[0].metric(
            f"Next {'A race' if r.race.priority == 'A' else 'race'}",
            r.race.title,
            f"{r.race.priority} · {r.race.date:%a %-d %b %Y} · {_when(r.days_to_go)}",
            **off,
        )
        today_ctl = next((d.ctl for d in reversed(v.days) if not d.projected), None)
        c[1].metric(
            "Fitness on race morning",
            _fitness_text(r),
            None if today_ctl is None else f"today {today_ctl:.0f}",
            **off,
        )
        lo, hi = r.target
        c[2].metric(
            "Form on race morning", _form_text(r), f"target {lo:+.0f}% to {hi:+.0f}%", **off
        )
        note = {
            "not planned yet": f"plan ends {v.plan_end:%-d %b}" if v.plan_end else "no plan",
            "too tired": "more taper needed",
            "too fresh": "losing fitness before the race",
        }.get(r.verdict)
        c[3].metric("Race readiness", _verdict(r), note, **off)
    if v.stale():
        st.caption(f"Projection from {v.fetched_on:%-d %b}: the last season sync did not run.")


def season_chart(v: SeasonView) -> alt.LayerChart:
    """Measured, then projected up to two weeks past the plan (at least 8 weeks)."""
    last = v.as_of + timedelta(days=56)
    if v.plan_end is not None:
        last = max(last, v.plan_end + timedelta(days=14))
    rows = []
    for d in (d for d in v.days if d.date <= last):
        for key, label in (("ctl", "Fitness"), ("atl", "Fatigue")):
            val = getattr(d, key)
            if val is not None:
                rows.append(
                    {
                        "date": d.date,
                        "m": label,
                        "v": val,
                        "kind": "projected" if d.projected else "measured",
                    }
                )
    df = pd.DataFrame(rows)
    df["date"] = pd.to_datetime(df["date"])
    end = df["date"].max()
    x = alt.X("date:T", title=None, axis=alt.Axis(format="%-d %b", grid=False))
    lines = (
        alt.Chart(df)
        .mark_line(strokeWidth=2.5)
        .encode(
            x=x,
            y=alt.Y("v:Q", title="load"),
            color=alt.Color(
                "m:N",
                scale=alt.Scale(domain=["Fitness", "Fatigue"], range=[SERIES, FATIGUE]),
                legend=alt.Legend(title=None, orient="top"),
            ),
            strokeDash=alt.StrokeDash(
                "kind:N",
                scale=alt.Scale(domain=["measured", "projected"], range=[[1, 0], [6, 4]]),
                legend=alt.Legend(title=None, orient="top"),
            ),
            detail="kind:N",
            tooltip=[
                alt.Tooltip("date:T", format="%a %-d %b"),
                "m:N",
                alt.Tooltip("v:Q", title="Value", format=".0f"),
                "kind:N",
            ],
        )
    )
    layers = [lines]
    races = pd.DataFrame(
        [
            {
                "date": r.race.date,
                "label": f"{r.race.priority} · {r.race.title}",
                "verdict": r.verdict,
            }
            for r in v.races
            if pd.Timestamp(r.race.date) <= end and r.race.date >= v.days[0].date
        ]
    )
    if not races.empty:
        races["date"] = pd.to_datetime(races["date"])
        base = alt.Chart(races).encode(x="date:T")
        layers.append(
            base.mark_rule(color=NEUTRAL, strokeWidth=1.5).encode(
                tooltip=[alt.Tooltip("date:T", format="%a %-d %b"), "label:N", "verdict:N"]
            )
        )
        layers.append(
            base.mark_text(
                align="left", dx=4, dy=-6, color=NEUTRAL, fontSize=11, baseline="top"
            ).encode(y=alt.value(0), text="label:N")
        )
    if v.plan_end is not None and pd.Timestamp(v.plan_end) < end:
        pe = pd.DataFrame([{"date": pd.Timestamp(v.plan_end), "label": "plan ends"}])
        layers.append(
            alt.Chart(pe)
            .mark_rule(color=NEUTRAL, strokeDash=[2, 3])
            .encode(x="date:T", tooltip=["label:N", alt.Tooltip("date:T", format="%-d %b")])
        )
    title = "Fitness and fatigue: measured, then projected from the plan"
    return alt.layer(*layers, title=title).properties(height=300)


def _race_weather_cell(rw: tuple[str | None, Conditions | None] | None, r: RaceReadiness) -> str:
    place, w = rw or (None, None)
    if place is None:
        return "–"
    if w is not None:
        return f"{place}: {w.text}"
    if r.days_to_go >= FORECAST_DAYS:
        return f"{place}: forecast from {r.race.date - timedelta(days=FORECAST_DAYS - 1):%-d %b}"
    return f"{place}: –"


def race_table(v: SeasonView, weather: dict | None = None) -> None:
    weather = weather or {}
    rows = [
        {
            "Date": f"{r.race.date:%a %-d %b %Y}",
            "Race": r.race.title,
            "Priority": r.race.priority,
            "When": _when(r.days_to_go),
            "Fitness": _fitness_text(r),
            "Form": _form_text(r),
            "Target": f"{r.target[0]:+.0f}% to {r.target[1]:+.0f}%",
            "Readiness": _verdict(r),
            "Weather": _race_weather_cell(weather.get(r.race.event_id), r),
        }
        for r in [*v.upcoming, *reversed(v.past)]
    ]
    df = pd.DataFrame(rows)
    if not any(p for p, _ in weather.values()) and "Weather" in df:
        df = df.drop(columns="Weather")
    st.dataframe(
        df,
        hide_index=True,
        width="stretch",
        column_config={"Weather": st.column_config.TextColumn(width="large")},
    )
    if any(w for _, w in weather.values()):
        st.caption(
            "Race weather: the place from race_places in config/athletes.yaml, "
            "from the race start in config/rules.yaml. " + WEATHER_CREDIT
        )


PERIOD_LABEL = {
    "recent": "Last 6 weeks",
    "previous": "6 weeks before",
    "season": "Last 12 months",
}


def _pct_text(v: float | None, suffix: str = "") -> str | None:
    return None if v is None else f"{v:+.0f}%{suffix}"


def power_tiles(p: PowerProfile, as_of: date) -> None:
    st.subheader("Power profile")
    if not p.available:
        st.write(
            "No ride power in intervals.icu for the last 12 months. Rides without a "
            "power meter have none, and rides synced from Strava are not available "
            "through the intervals.icu API."
        )
        return
    off = {"delta_color": "off", "delta_arrow": "off"}
    cp = p.recent_cp
    c = st.columns(4)
    cp_delta = _pct_text(p.cp_change_pct, " vs 6 wks before")
    if cp is not None and cp.cp_wkg is not None:
        cp_delta = f"{cp.cp_wkg:.2f} W/kg" + (f" · {cp_delta}" if cp_delta else "")
    c[0].metric("Critical power", _fmt(cp and cp.cp, "{:.0f} W"), cp_delta, **off)
    c[1].metric(
        "W′",
        _fmt(cp and cp.w_prime and cp.w_prime / 1000, "{:.1f} kJ"),
        _pct_text(p.w_prime_change_pct, " vs 6 wks before"),
        **off,
    )
    rows = {r.secs: r for r in p.rows()}
    for col, secs, label in ((c[2], 300, "Best 5 min"), (c[3], 1200, "Best 20 min")):
        r = rows[secs]
        if r.recent is None:
            col.metric(label, "–")
            continue
        wkg = None if r.recent.wkg is None else f"{r.recent.wkg:.2f} W/kg"
        season = None if r.of_season_pct is None else f"{r.of_season_pct:.0f}% of 12-mo best"
        col.metric(
            label,
            f"{r.recent.watts:.0f} W",
            " · ".join(x for x in (wkg, season) if x) or None,
            **off,
        )
    if p.stale(as_of):
        st.caption(f"Power data as of {p.fetched:%-d %b}: the last power sync did not run.")


def power_chart(p: PowerProfile) -> alt.LayerChart:
    rows = [
        {
            "period": PERIOD_LABEL[c.period],
            "secs": pt.secs,
            "watts": pt.watts,
            "wkg": pt.wkg,
        }
        for c in p.curves.values()
        for pt in c.points.values()
        if pt.secs <= 7200
    ]
    df = pd.DataFrame(rows)
    ticks = [s for s, _ in DURATIONS] + [7200]
    labels = {s: lab for s, lab in DURATIONS} | {7200: "2 h"}
    expr = " : ".join(f"datum.value == {s} ? '{labels[s]}'" for s in ticks) + " : ''"
    domain = list(PERIOD_LABEL.values())
    return (
        alt.Chart(df, title="Best power by duration")
        .mark_line(strokeWidth=2.5, interpolate="monotone")
        .encode(
            x=alt.X(
                "secs:Q",
                title=None,
                scale=alt.Scale(type="log", domain=[1, 7200]),
                axis=alt.Axis(values=ticks, labelExpr=expr, grid=False),
            ),
            y=alt.Y("watts:Q", title="W", scale=alt.Scale(zero=False)),
            color=alt.Color(
                "period:N",
                scale=alt.Scale(domain=domain, range=[SERIES, FATIGUE, NEUTRAL]),
                legend=alt.Legend(title=None, orient="top"),
            ),
            strokeDash=alt.StrokeDash(
                "period:N",
                scale=alt.Scale(domain=domain, range=[[1, 0], [1, 0], [5, 4]]),
                legend=None,
            ),
            tooltip=[
                "period:N",
                alt.Tooltip("secs:Q", title="Seconds"),
                alt.Tooltip("watts:Q", title="W", format=".0f"),
                alt.Tooltip("wkg:Q", title="W/kg", format=".2f"),
            ],
        )
        .properties(height=300)
    )


def power_table(p: PowerProfile) -> None:
    def w(pt) -> str:
        return "–" if pt is None else f"{pt.watts:.0f}"

    out = [
        {
            "Duration": r.label,
            "Last 6 weeks (W)": w(r.recent),
            "W/kg": "–" if r.recent is None or r.recent.wkg is None else f"{r.recent.wkg:.2f}",
            "6 weeks before (W)": w(r.previous),
            "Change": _pct_text(r.change_pct) or "–",
            "12-month best (W)": w(r.season),
            "% of best": "–" if r.of_season_pct is None else f"{r.of_season_pct:.0f}%",
        }
        for r in p.rows()
    ]
    st.dataframe(pd.DataFrame(out), hide_index=True, width="stretch")


def cp_trend_chart(p: PowerProfile) -> alt.Chart:
    df = pd.DataFrame([{"date": m.as_of, "cp": m.cp} for m in p.cp_history if m.cp])
    df["date"] = pd.to_datetime(df["date"])
    return (
        alt.Chart(df, title="Critical power, rolling 6 weeks")
        .mark_line(color=SERIES, strokeWidth=2.5, point=True)
        .encode(
            x=alt.X("date:T", title=None, axis=alt.Axis(format="%-d %b", grid=False)),
            y=alt.Y("cp:Q", title="W", scale=alt.Scale(zero=False)),
            tooltip=[alt.Tooltip("date:T", format="%a %-d %b"), alt.Tooltip("cp:Q", title="CP")],
        )
        .properties(height=200)
    )


FATIGUE_DASH = [[1, 0], [6, 3], [2, 2]]  # first, second and third threshold


def _kj(kj: int) -> str:
    return f"{kj:,} kJ"


def durability_tiles(d: Durability, period: str) -> None:
    fresh = d.fresh_cp(period)
    c = st.columns(1 + len(d.after_kj))
    off = {"delta_color": "off", "delta_arrow": "off"}
    c[0].metric(
        "CP fresh",
        _fmt(fresh and fresh.cp, "{:.0f} W"),
        _fmt(fresh and fresh.w_prime / 1000, "W′ {:.1f} kJ") if fresh else None,
        **off,
    )
    for col, kj in zip(c[1:], d.after_kj, strict=True):
        curve = d.curve(period, kj)
        fit = curve.cp
        drop = _pct_text(d.cp_drop_pct(period, kj))
        rides = f"{curve.rides} ride{'s' * (curve.rides != 1)}"
        wp = None if fit is None else f"W′ {fit.w_prime / 1000:.1f} kJ"
        col.metric(
            f"CP after {_kj(kj)}",
            _fmt(fit and fit.cp, "{:.0f} W"),
            " · ".join(x for x in (drop, wp, rides) if x),
            **off,
        )


def durability_chart(d: Durability, period: str) -> alt.Chart:
    rows = [
        {"curve": "Fresh", "secs": s, "watts": w, "date": None}
        for s, w in d.fresh.get(period, {}).items()
        if s in dict(DURATIONS)
    ]
    for kj in d.after_kj:
        for s, e in d.curve(period, kj).points.items():
            rows.append({"curve": f"After {_kj(kj)}", "secs": s, "watts": e.watts, "date": e.date})
    df = pd.DataFrame(rows)
    df["date"] = pd.to_datetime(df["date"])
    ticks = [s for s, _ in DURATIONS]
    labels = dict(DURATIONS)
    expr = " : ".join(f"datum.value == {s} ? '{labels[s]}'" for s in ticks) + " : ''"
    domain = ["Fresh"] + [f"After {_kj(k)}" for k in d.after_kj]
    return (
        alt.Chart(df, title=f"Fresh vs fatigued power, {PERIOD_LABEL[period].lower()}")
        .mark_line(strokeWidth=2.5, interpolate="monotone", point=True, clip=True)
        .encode(
            x=alt.X(
                "secs:Q",
                title=None,
                scale=alt.Scale(type="log", domain=[5, 3600]),
                axis=alt.Axis(values=ticks, labelExpr=expr, grid=False),
            ),
            y=alt.Y("watts:Q", title="W", scale=alt.Scale(zero=False)),
            color=alt.Color(
                "curve:N",
                scale=alt.Scale(domain=domain, range=[SERIES] + [FATIGUE] * len(d.after_kj)),
                legend=alt.Legend(title=None, orient="top"),
            ),
            strokeDash=alt.StrokeDash(
                "curve:N",
                scale=alt.Scale(domain=domain, range=[[1, 0]] + FATIGUE_DASH[: len(d.after_kj)]),
                legend=None,
            ),
            tooltip=[
                "curve:N",
                alt.Tooltip("secs:Q", title="Seconds"),
                alt.Tooltip("watts:Q", title="W", format=".0f"),
                alt.Tooltip("date:T", title="Ride", format="%a %-d %b %Y"),
            ],
        )
        .properties(height=300)
    )


def durability_table(d: Durability, period: str) -> None:
    out = []
    for r in d.rows(period):
        row = {"Duration": r.label, "Fresh (W)": _fmt(r.fresh)}
        for kj in d.after_kj:
            e = r.fatigued.get(kj)
            row[f"After {_kj(kj)} (W)"] = _fmt(e and e.watts)
            row[f"Drop at {_kj(kj)}"] = _pct_text(r.drop_pct(kj)) or "–"
        out.append(row)
    st.dataframe(pd.DataFrame(out), hide_index=True, width="stretch")


def durability_trend_chart(d: Durability) -> alt.Chart | None:
    rows = [
        {"curve": f"After {_kj(kj)}", "date": day, "cp": cp}
        for kj in d.after_kj
        for day, cp in d.trend(kj)
    ]
    if len(rows) < 4:
        return None
    df = pd.DataFrame(rows)
    df["date"] = pd.to_datetime(df["date"])
    domain = [f"After {_kj(k)}" for k in d.after_kj]
    return (
        alt.Chart(df, title="Fatigued critical power, rolling 6 weeks")
        .mark_line(strokeWidth=2.5, point=alt.OverlayMarkDef(color=FATIGUE), color=FATIGUE)
        .encode(
            x=alt.X("date:T", title=None, axis=alt.Axis(format="%-d %b", grid=False)),
            y=alt.Y("cp:Q", title="W", scale=alt.Scale(zero=False)),
            strokeDash=alt.StrokeDash(
                "curve:N",
                scale=alt.Scale(domain=domain, range=FATIGUE_DASH[: len(d.after_kj)]),
                legend=alt.Legend(title=None, orient="top"),
            ),
            tooltip=[
                "curve:N",
                alt.Tooltip("date:T", title="6 weeks to", format="%a %-d %b"),
                alt.Tooltip("cp:Q", title="CP", format=".0f"),
            ],
        )
        .properties(height=200)
    )


def durability_section(d: Durability) -> None:
    st.subheader("Fresh vs fatigued power")
    if not d.available:
        st.write(
            f"No rides with power and at least {_kj(d.after_kj[0])} of work in the last "
            "12 months yet. Long rides are worked out in the morning job, or with "
            "`readiness fatigue`."
        )
        return
    period = st.radio(
        "Period",
        ["recent", "season"],
        format_func=PERIOD_LABEL.get,
        horizontal=True,
        key="durability_period",
        label_visibility="collapsed",
    )
    durability_tiles(d, period)
    st.altair_chart(durability_chart(d, period), width="stretch")
    durability_table(d, period)
    st.caption(
        "Fatigued: the best efforts that started after the rider had already done "
        f"{' or '.join(_kj(k) for k in d.after_kj)} of work in the ride, worked out "
        "from each ride's power stream. Fresh: intervals.icu's power curve. CP and W′ "
        "here are fitted the same way to both (2 to 20 minute bests), so they can "
        "differ from intervals.icu's CP above. A small drop means power that holds up "
        "late in a race; a big one can also mean there were no hard efforts late in "
        "long rides. When late efforts were short ones, fatigued CP can even come out "
        "above fresh, with a much lower W′: read the two together, and the table per "
        "duration. Thresholds are in config/rules.yaml."
    )
    trend = durability_trend_chart(d)
    if trend is not None:
        st.altair_chart(trend, width="stretch")


def status_card(data: DashboardData) -> None:
    icon, label, colour = STATUS_STYLE[data.today.status.value]
    st.markdown(
        f"""<div style="border-left:6px solid {colour};padding:0.6rem 1rem;
        border-radius:6px;background:rgba(127,127,127,0.08)">
        <div style="font-size:0.85rem;opacity:0.7">Readiness · {data.as_of:%A %-d %B}</div>
        <div style="font-size:2rem;font-weight:600">
          <span aria-hidden="true">{icon}</span> {label}</div>
        <div style="font-size:0.8rem;opacity:0.6">rules {data.today.rule_version}</div>
        </div>""",
        unsafe_allow_html=True,
    )
    marks = {Level.TALK: "✕", Level.CAUTION: "!", Level.OK: "✓", Level.INFO: "·"}
    st.markdown("\n".join(f"- {marks[r.level]} {r.text}" for r in data.today.reasons))


WEATHER_CREDIT = "Weather: [Open-Meteo.com](https://open-meteo.com/) (CC BY 4.0)."


def weather_line(w: Conditions | None, home: str | None, rules: WeatherRules) -> None:
    if home is None:
        st.caption(
            "No weather: set `home:` for this athlete in config/athletes.yaml (a place "
            "name or [latitude, longitude])."
        )
        return
    if w is None:
        st.caption(f"No weather for {home} yet: it comes with the next morning run.")
        return
    flags = w.flags(rules)
    st.markdown(f"**Weather** ({home}, {w.start:%H:%M}–{w.end:%H:%M}): {w.text}")
    if flags:
        st.markdown(" ".join(f"`{f}`" for f in flags))
    st.caption(
        "Sessions have no start time in the plan: "
        f"{rules.session_start:%H:%M} is assumed (config/rules.yaml). " + WEATHER_CREDIT
    )


def plan_today(data: DashboardData, rules: WeatherRules) -> None:
    st.subheader("Planned today")
    if not data.sessions_today:
        st.write("Nothing planned.")
    for s in data.sessions_today:
        st.markdown(_session_line(s))
    weather_line(data.weather_today, data.weather_home, rules)
    if data.tyres is not None:
        tyre_line(data.tyres)


def tyre_line(t: TodayTyres) -> None:
    if t.surface is None:
        return
    p = t.pressure
    if p is None:
        st.markdown(f"**Tyre pressure**: – ({t.reason})")
        return
    s = p.setup
    widths = (
        f"{s.tyre_front_mm:.0f} mm"
        if s.tyre_front_mm == s.tyre_rear_mm
        else f"{s.tyre_front_mm:.0f}/{s.tyre_rear_mm:.0f} mm"
    )
    st.markdown(
        f"**Tyre pressure** ({s.name}, {widths}, {t.surface}{', wet' if t.wet else ''}): {p.text}"
    )
    if p.source == "baseline":
        base = (
            f"From your baseline for '{s.name}' ({s.baseline_front_psi:.0f}/"
            f"{s.baseline_rear_psi:.0f} psi, dry and decent tarmac)"
        )
    else:
        base = (
            f"Starting point from Frank Berto's 15% tyre drop for {p.system_kg:.0f} kg "
            f"(rider {p.rider_kg:.0f} kg + bike + extra); set a baseline on the set-up "
            "to use your own"
        )
    st.caption(
        base
        + "".join(f"; {n}" for n in p.notes)
        + ". Surface from the session's title. Adjustments in config/rules.yaml (tyres)."
    )


def _trend_frame(data: DashboardData) -> pd.DataFrame:
    df = pd.DataFrame([vars(p) for p in data.trends])
    df["date"] = pd.to_datetime(df["date"])
    df["date_end"] = df["date"] + pd.Timedelta(days=1)  # rects on a time axis need an end
    df["datum_lo"], df["datum_hi"] = 0, 1  # full-height cells in the status strip
    df["status_label"] = df["status"].map(lambda s: STATUS_STYLE[s][1])
    return df


def status_strip(df: pd.DataFrame) -> alt.Chart:  # configured, so not layerable
    labels = [v[1] for v in STATUS_STYLE.values()]
    colours = [v[2] for v in STATUS_STYLE.values()]
    return (
        alt.Chart(df)
        .mark_rect(cornerRadius=2, stroke="white", strokeWidth=2)
        .encode(
            x=alt.X("date:T", title=None, axis=alt.Axis(format="%-d %b", grid=False)),
            x2="date_end:T",
            y=alt.Y("datum_lo:Q", axis=None, scale=alt.Scale(domain=[0, 1])),
            y2="datum_hi:Q",
            color=alt.Color(
                "status_label:N",
                scale=alt.Scale(domain=labels, range=colours),
                legend=alt.Legend(title=None, orient="bottom", direction="horizontal"),
            ),
            tooltip=[
                alt.Tooltip("date:T", format="%a %-d %b"),
                alt.Tooltip("status_label:N", title="Status"),
            ],
        )
        .properties(height=120)  # Streamlit sizes the whole chart: 120 leaves ~30 px of cells
        .configure(background="transparent")
        .configure_axis(labelColor=NEUTRAL, domain=False, ticks=False)
        .configure_legend(labelColor=NEUTRAL)
        .configure_view(strokeWidth=0)
    )


def metric_chart(
    df: pd.DataFrame,
    title: str,
    unit: str,
    daily: str,
    mean7: str,
    base: str,
    lo: str | None = None,
    hi: str | None = None,
) -> alt.LayerChart:
    base_enc = alt.Chart(df).encode(
        x=alt.X("date:T", title=None, axis=alt.Axis(format="%-d %b", grid=False))
    )
    layers = []
    if lo and hi:
        layers.append(
            base_enc.mark_area(color=BAND, opacity=0.45).encode(
                y=alt.Y(f"{lo}:Q", title=unit, scale=alt.Scale(zero=False)), y2=f"{hi}:Q"
            )
        )
    layers += [
        base_enc.mark_line(color=NEUTRAL, strokeDash=[4, 3], strokeWidth=1.5).encode(
            y=alt.Y(f"{base}:Q", title=unit, scale=alt.Scale(zero=False))
        ),
        base_enc.mark_circle(color=NEUTRAL, size=36, opacity=0.8).encode(y=f"{daily}:Q"),
        base_enc.mark_line(color=SERIES, strokeWidth=2.5).encode(y=f"{mean7}:Q"),
    ]
    hover = alt.selection_point(fields=["date"], nearest=True, on="pointerover", empty=False)
    tips = [
        alt.Tooltip("date:T", format="%a %-d %b"),
        alt.Tooltip(f"{daily}:Q", title="Day"),
        alt.Tooltip(f"{mean7}:Q", title="7-day mean"),
        alt.Tooltip(f"{base}:Q", title="Baseline"),
    ]
    layers += [
        base_enc.mark_rule(color=NEUTRAL)
        .encode(opacity=alt.condition(hover, alt.value(0.6), alt.value(0)), tooltip=tips)
        .add_params(hover),
    ]
    return alt.layer(*layers, title=title).properties(height=190)


def sleep_chart(df: pd.DataFrame) -> alt.LayerChart:
    enc = alt.Chart(df).encode(
        x=alt.X("date:T", title=None, axis=alt.Axis(format="%-d %b", grid=False))
    )
    tips = [
        alt.Tooltip("date:T", format="%a %-d %b"),
        alt.Tooltip("asleep_h:Q", title="Asleep (h)", format=".1f"),
        alt.Tooltip("need_h:Q", title="Need (h)", format=".1f"),
    ]
    bars = enc.mark_rect(
        color=SERIES, cornerRadiusTopLeft=3, cornerRadiusTopRight=3, stroke="white", strokeWidth=2
    ).encode(x2="date_end:T", y=alt.Y("asleep_h:Q", title="hours"), y2=alt.datum(0), tooltip=tips)
    need = enc.mark_line(
        color=NEED, strokeDash=[5, 3], strokeWidth=2, interpolate="step-after"
    ).encode(y="need_h:Q", tooltip=tips)
    return alt.layer(bars, need, title="Sleep").properties(height=170)


def upcoming_table(data: DashboardData) -> None:
    if not data.upcoming:
        st.write("Nothing planned in the next 7 days.")
        return
    rows = [
        {
            "Day": f"{s.date:%a %-d %b}",
            "Session": s.title,
            "Minutes": None if s.duration_min is None else round(s.duration_min),
            "Intensity": INTENSITY_LABEL[s.intensity_est.value],
            "Tags": ", ".join(s.tags),
            "Weather": w.text if (w := data.weather_days.get(s.date)) else "–",
        }
        for s in data.upcoming
    ]
    df = pd.DataFrame(rows)
    if not data.weather_days:
        df = df.drop(columns="Weather")
    st.dataframe(
        df,
        hide_index=True,
        width="stretch",
        column_config={"Weather": st.column_config.TextColumn(width="large")},
    )
    if data.weather_days:
        st.caption(WEATHER_CREDIT)


# --- team ---------------------------------------------------------------------------------

STATUS_DOT = {"go": "🟢", "caution": "🟠", "talk to coach": "🔴", "insufficient data": "⚪"}


def _carbs_yday(e: EnergySummary | None) -> str:
    y = e.yesterday if e else None
    if y is None or y.carbs_g is None:
        return "–"
    if y.carbs_g_per_kg is None:
        return f"{y.carbs_g:.0f} g"
    return f"{y.carbs_g_per_kg:.1f} g/kg"


def _coach_cell(r: TeamRow) -> str:
    if r.rating is None:
        return "–"
    text = f"{r.rating.icon} {r.rating.label}"
    if not r.rating_is_current:
        text += " (last wk)"
    return text


def _race_cell(v: SeasonView | None) -> str:
    r = v.next_race if v is not None else None
    if r is None:
        return "–"
    title = r.race.title if len(r.race.title) <= 18 else r.race.title[:17] + "…"
    return f"{r.race.priority} · {title} · {_when(r.days_to_go)} · {_verdict(r)}"


def season_strip(rows: list[TeamRow], as_of: date) -> alt.Chart | None:
    races = [
        {
            "athlete": r.athlete.display_name,
            "date": x.race.date,
            "race": x.race.title,
            "priority": x.race.priority,
            "verdict": x.verdict,
            "when": _when(x.days_to_go),
            "form": _form_text(x),
        }
        for r in rows
        if r.season is not None
        for x in r.season.upcoming
    ]
    if not races:
        return None
    df = pd.DataFrame(races)
    df["date"] = pd.to_datetime(df["date"])
    verdicts = [v for v in VERDICT_STYLE if v != "done"]  # upcoming races only
    return (
        alt.Chart(df)
        .mark_circle(opacity=0.9, stroke="white", strokeWidth=1)
        .encode(
            x=alt.X(
                "date:T",
                title=None,
                scale=alt.Scale(
                    domain=[pd.Timestamp(as_of), pd.Timestamp(as_of + timedelta(days=365))]
                ),
                axis=alt.Axis(
                    format="%b %Y",
                    tickCount={"interval": "month", "step": 1},
                    labelOverlap=True,
                    grid=True,
                    gridColor="#e6e6e6",
                ),
            ),
            y=alt.Y("athlete:N", title=None, sort=[r.athlete.display_name for r in rows]),
            size=alt.Size(
                "priority:N",
                scale=alt.Scale(domain=list(PRIORITY_SIZE), range=list(PRIORITY_SIZE.values())),
                legend=alt.Legend(title="Priority", orient="bottom", direction="horizontal"),
            ),
            color=alt.Color(
                "verdict:N",
                scale=alt.Scale(domain=verdicts, range=[VERDICT_STYLE[v][1] for v in verdicts]),
                legend=alt.Legend(title=None, orient="bottom", direction="horizontal"),
            ),
            tooltip=[
                "athlete:N",
                "race:N",
                "priority:N",
                alt.Tooltip("date:T", format="%a %-d %b %Y"),
                "when:N",
                alt.Tooltip("form:N", title="Form on race morning"),
                "verdict:N",
            ],
        )
        .properties(height=40 * len(rows) + 80)
        .configure(background="transparent")
        .configure_axis(labelColor=NEUTRAL, domain=False, ticks=False)
        .configure_legend(labelColor=NEUTRAL, titleColor=NEUTRAL)
        .configure_view(strokeWidth=0)
    )


def _durability_cell(d: tuple[int, float] | None) -> str:
    return "–" if d is None else f"{d[1]:+.0f}% after {_kj(d[0])}"


def _cp_cell(p: PowerProfile | None) -> str:
    cp = p.recent_cp if p is not None else None
    if cp is None or not cp.cp:
        return "–"
    change = _pct_text(p.cp_change_pct)
    return f"{cp.cp} W" + (f" ({change})" if change else "")


HEALTH_ICON = {"SICK": "🤒", "INJURED": "🩹"}


def _why(r: TeamRow, as_of: date) -> str:
    parts = [f"{h.label} since {h.start:%-d %b}" for h in r.health]
    if r.today.status.value != "go":
        parts += r.flags or [r.today.reasons[0].text]
    if r.latest_data is not None and (as_of - r.latest_data).days > 1:
        parts.append(f"no recovery data since {r.latest_data:%-d %b}")
    return " · ".join(parts)


def _gear_cell(g: tuple[int, int] | None) -> str:
    if g is None:
        return "–"
    overdue, soon = g
    parts = []
    if overdue:
        parts.append(f"🔴 {overdue} overdue")
    if soon:
        parts.append(f"🟠 {soon} due")
    return " · ".join(parts) or "✓"


def gear_table(items: list[GearItem], as_of: date, names: dict[str, str] | None = None) -> None:
    """names: athlete id -> name, to add an Athlete column (team overview)."""
    rows = []
    for i in items:
        status = i.status(as_of)
        used = i.used(as_of)
        w = i.worst(as_of)
        rides = i.is_bike or i.component or i.rides
        rows.append(
            {
                "Status": f"{GEAR_STATUS[status][0]} {status}",
                **({"Athlete": names.get(i.athlete_id, i.athlete_id)} if names else {}),
                "Item": i.name,
                "Type": i.type,
                "Bike": i.bike or "",
                "Used": "" if used is None else f"{used:.0%}",
                "Reminder": w.text if w else "",
                "km": f"{i.km:,.0f}" if rides else "",
                "Hours": f"{i.hours:,.0f}" if rides else "",
                "Rides": str(i.rides) if rides else "",
                "Since": f"{i.purchased:%-d %b %Y}" if i.purchased else "",
            }
        )
    df = pd.DataFrame(rows)
    df = df.loc[:, (df != "").any() | df.columns.isin(["Status", "Item", "Type"])]
    st.dataframe(df, hide_index=True, width="stretch")


def gear_section(data: DashboardData) -> None:
    st.subheader("Gear")
    if data.gear:
        gear_table(data.gear, data.as_of)
    else:
        st.write("No gear on this athlete's Gear page in intervals.icu.")
    if data.unregistered_bikes:
        st.warning(
            "Bikes on rides in the last year that are not on the Gear page in "
            "intervals.icu: " + ", ".join(data.unregistered_bikes) + ".",
            icon=":material/pedal_bike:",
        )
    st.caption(
        "From the athlete's Gear page in intervals.icu: use counted there, status from "
        "its reminders (due soon from 90%). Components count the rides of the bike they "
        "are attached to."
    )


def _equipment_msg() -> None:
    msg = st.session_state.pop("equip_msg", None)
    if msg:
        (st.success if msg[0] == "success" else st.error)(msg[1])


def _equip_write(args: argparse.Namespace, fn, ok: str) -> None:
    try:
        with _writable(args) as db:
            fn(db)
    except duckdb.Error:
        st.session_state.equip_msg = (
            "error",
            "Could not save: the morning job (or another dashboard tab) is using the "
            "database. Try again in a minute.",
        )
        return
    except ValueError as e:
        st.session_state.equip_msg = ("error", str(e))
        return
    st.session_state.equip_msg = ("success", ok)


def _save_setup(args: argparse.Namespace, athlete_id: str, setup_id: int) -> None:
    def k(name: str, default=None):
        return st.session_state.get(f"eq_{name}_{athlete_id}_{setup_id}", default)

    s = Setup(
        athlete_id,
        setup_id,
        k("name", ""),
        k("condition", "any"),
        k("front", 28.0),
        k("rear", 28.0),
        k("bike", 8.0),
        k("hookless", False),
        k("rider") or None,
        k("notes", ""),
        k("base_front") or None,
        k("base_rear") or None,
    )
    _equip_write(args, lambda db: save_setup(db, s, datetime.now(UTC)), f"Set-up '{s.name}' saved.")


def _delete_setup(args: argparse.Namespace, athlete_id: str, setup: Setup) -> None:
    _equip_write(
        args, lambda db: delete_setup(db, athlete_id, setup.setup_id), f"'{setup.name}' deleted."
    )


def _add_incident(args: argparse.Namespace, athlete_id: str, today: date) -> None:
    k = st.session_state
    i = Incident(
        athlete_id,
        0,
        k.get("inc_date", today),
        k.get("inc_kind", "puncture"),
        k.get("inc_where", "–"),
        "" if k.get("inc_setup", "–") == "–" else k.get("inc_setup"),
        k.get("inc_notes", ""),
    )
    _equip_write(args, lambda db: add_incident(db, i, today, datetime.now(UTC)), "Incident logged.")


def _delete_incident(args: argparse.Namespace, incident_id: int) -> None:
    _equip_write(args, lambda db: delete_incident(db, incident_id), "Incident deleted.")


def equipment_section(data: DashboardData, args: argparse.Namespace) -> None:
    st.subheader("Equipment set-ups and incidents")
    _equipment_msg()
    left, right = st.columns(2, gap="large")
    with left:
        st.markdown("**Set-ups**")
        if data.setups:
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Set-up": s.name,
                            "For": s.condition,
                            "Tyres (mm)": f"{s.tyre_front_mm:.0f} / {s.tyre_rear_mm:.0f}",
                            "Bike": f"{s.bike_kg:.1f} kg",
                            "Baseline (psi)": (
                                f"{s.baseline_front_psi:.0f} / {s.baseline_rear_psi:.0f}"
                                if s.has_baseline
                                else "estimated"
                            ),
                            "Hookless": "yes" if s.hookless else "no",
                            "Rider": "intervals.icu"
                            if s.rider_kg is None
                            else f"{s.rider_kg:.0f} kg",
                            "Notes": s.notes,
                        }
                        for s in data.setups
                    ]
                ),
                hide_index=True,
                width="stretch",
            )
        else:
            st.write("None yet. Add one for the tyre pressure advice.")
        by_name = {s.name: s for s in data.setups}
        pick = st.selectbox(
            "Add or change", ["New set-up", *by_name], key=f"eq_pick_{data.athlete.id}"
        )
        cur = by_name.get(pick) or Setup(data.athlete.id, 0, "")
        sfx = f"{data.athlete.id}_{cur.setup_id}"
        with st.form(f"eq_form_{data.athlete.id}_{cur.setup_id}", border=True):
            st.text_input("Name", cur.name, key=f"eq_name_{sfx}", max_chars=60)
            st.selectbox(
                "For conditions",
                CONDITIONS,
                index=CONDITIONS.index(cur.condition),
                key=f"eq_condition_{sfx}",
                help="dry, wet, rough (gravel, cobbles, cyclocross) or any",
            )
            c = st.columns(3)
            c[0].number_input(
                "Front tyre (mm)",
                15.0,
                80.0,
                cur.tyre_front_mm,
                1.0,
                key=f"eq_front_{sfx}",
                format="%.0f",
            )
            c[1].number_input(
                "Rear tyre (mm)",
                15.0,
                80.0,
                cur.tyre_rear_mm,
                1.0,
                key=f"eq_rear_{sfx}",
                format="%.0f",
            )
            c[2].number_input(
                "Bike (kg)", 3.0, 25.0, cur.bike_kg, 0.1, key=f"eq_bike_{sfx}", format="%.1f"
            )
            c = st.columns([1, 2])
            c[0].checkbox("Hookless rims", cur.hookless, key=f"eq_hookless_{sfx}")
            c[1].number_input(
                "Rider (kg), blank: from intervals.icu",
                30.0,
                150.0,
                cur.rider_kg,
                0.5,
                key=f"eq_rider_{sfx}",
                format="%.1f",
            )
            c = st.columns(2)
            c[0].number_input(
                "Baseline front (psi)",
                15.0,
                150.0,
                cur.baseline_front_psi,
                1.0,
                key=f"eq_base_front_{sfx}",
                format="%.0f",
                help="Your pressure for dry weather on decent tarmac. Blank: estimated.",
            )
            c[1].number_input(
                "Baseline rear (psi)",
                15.0,
                150.0,
                cur.baseline_rear_psi,
                1.0,
                key=f"eq_base_rear_{sfx}",
                format="%.0f",
            )
            st.text_input("Notes", cur.notes, key=f"eq_notes_{sfx}", max_chars=300)
            st.form_submit_button(
                "Save set-up", on_click=_save_setup, args=(args, data.athlete.id, cur.setup_id)
            )
        if pick in by_name:
            st.button(
                f"Delete '{pick}'",
                key=f"eq_del_{cur.setup_id}",
                on_click=_delete_setup,
                args=(args, data.athlete.id, cur),
            )
        st.caption("Measure tyre widths on the rim: they are often wider than printed.")
    with right:
        st.markdown("**Incidents, last 12 months**")
        if data.incidents:
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Date": f"{i.date:%a %-d %b}",
                            "What": i.kind,
                            "Where": i.where,
                            "Set-up": i.setup or "–",
                            "Notes": i.notes,
                        }
                        for i in data.incidents
                    ]
                ),
                hide_index=True,
                width="stretch",
            )
        else:
            st.write("None logged.")
        with st.form(f"inc_form_{data.athlete.id}", clear_on_submit=True, border=True):
            c = st.columns(3)
            c[0].date_input("Date", data.as_of, max_value=data.as_of, key="inc_date")
            c[1].selectbox("What", INCIDENT_KINDS, key="inc_kind")
            c[2].selectbox("Where", WHERE, index=WHERE.index("–"), key="inc_where")
            st.selectbox("Set-up", ["–", *by_name], key="inc_setup")
            st.text_input("Notes", key="inc_notes", max_chars=300)
            st.form_submit_button(
                "Log incident", on_click=_add_incident, args=(args, data.athlete.id, data.as_of)
            )
        if data.incidents:
            labels = {
                f"{i.date:%-d %b} {i.kind}" + (f" ({i.notes[:30]})" if i.notes else ""): i
                for i in data.incidents
            }
            c = st.columns([3, 1], vertical_alignment="bottom")
            gone = c[0].selectbox(
                "Remove an incident", list(labels), key=f"inc_pick_{data.athlete.id}"
            )
            c[1].button(
                "Delete",
                key=f"inc_del_{data.athlete.id}",
                on_click=_delete_incident,
                args=(args, labels[gone].incident_id),
            )
    st.caption("Kept only in the local database; nothing is sent anywhere.")


def team_incidents(db: Database, athletes: list[Athlete], as_of: date) -> None:
    names = {a.id: a.display_name for a in athletes}
    recent = [i for i in incidents(db, None, as_of - timedelta(days=29)) if i.athlete_id in names]
    if not recent:
        return
    st.markdown(f"**Incidents, last 30 days ({len(recent)})**")
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "Date": f"{i.date:%a %-d %b}",
                    "Athlete": names[i.athlete_id],
                    "What": i.kind,
                    "Where": i.where,
                    "Set-up": i.setup or "–",
                    "Notes": i.notes,
                }
                for i in recent
            ]
        ),
        hide_index=True,
        width="stretch",
    )


def team_gear_section(
    db: Database, athletes: list[Athlete], team_account: str | None, as_of: date
) -> None:
    """All athletes' gear on the team page: what needs attention first, the rest
    folded away, bikes missing from Gear pages, and the team's own equipment."""
    g = gear(db, as_of)
    if g is None:
        return
    names = {a.id: a.display_name for a in athletes}
    riders = [i for i in g.current() if i.athlete_id in names and i.athlete_id != team_account]
    st.divider()
    st.header("Gear")
    due = [i for i in riders if i.status(as_of) in ("overdue", "due soon")]
    if due:
        st.markdown("**Needs attention**")
        gear_table(due, as_of, names)
    elif riders:
        st.write("🟢 Nothing overdue or due soon.")
    else:
        st.write("No athlete has gear on their Gear page in intervals.icu yet.")
    missing = [
        u for u in g.unregistered() if u.athlete_id in names and u.athlete_id != team_account
    ]
    if missing:
        st.warning(
            "Bikes on rides in the last year that are not on the athlete's Gear page in "
            "intervals.icu: "
            + "; ".join(f"{names[u.athlete_id]}: {u.label} ({u.rides} rides)" for u in missing)
            + ".",
            icon=":material/pedal_bike:",
        )
    if riders:
        with st.expander(f"All gear ({len(riders)} items)"):
            gear_table(riders, as_of, names)
    kit = team_kit(db, athletes, team_account, as_of)
    if kit:
        st.markdown("**Team equipment**")
        gear_table(kit, as_of)
    st.caption(
        "From each athlete's Gear page in intervals.icu: use counted there, status from "
        "its reminders (due soon from 90%). Components count the rides of the bike they "
        "are attached to."
    )


def team_table(rows: list[TeamRow], as_of: date) -> None:
    out = []
    for r in rows:
        ls = r.load
        st_ = r.today.status.value
        icons = "".join(HEALTH_ICON[h.category] for h in r.health)
        feel = (
            "–" if not r.feel_sessions_7d else f"{r.rough_sessions_7d}/{r.feel_sessions_7d} rough"
        )
        if r.comments_7d:
            feel += f" · 💬 {r.comments_7d}"
        out.append(
            {
                "Status": f"{STATUS_DOT[st_]} {STATUS_STYLE[st_][1]}",
                "Athlete": f"{r.athlete.display_name} {icons}".strip(),
                "Coach": _coach_cell(r),
                "Why": _why(r, as_of),
                "Today": " + ".join(s.title for s in r.sessions_today) or "–",
                "Fitness": _fmt(ls.fitness),
                "Fatigue": _fmt(ls.fatigue),
                "Form": "–" if ls.form_pct is None else f"{ls.form_pct:+.0f}% {ls.zone}",
                "Last 7 days": f"{ls.hours_7d:.1f} h · {ls.load_7d:.0f}" if ls.available else "–",
                "CP": _cp_cell(r.power),
                "Fatigued CP": _durability_cell(r.durability),
                "Next race": _race_cell(r.season),
                "Gear": _gear_cell(r.gear),
                "Weather": "–" if r.weather is None else r.weather.short,
                "Feel · notes": feel,
                "Carbs yday": _carbs_yday(r.energy),
            }
        )
    st.dataframe(
        pd.DataFrame(out),
        hide_index=True,
        width="stretch",
        column_config={
            "Why": st.column_config.TextColumn(width="large"),
        },
    )


def team_strip(rows: list[TeamRow]) -> alt.Chart:
    labels = [v[1] for v in STATUS_STYLE.values()]
    colours = [v[2] for v in STATUS_STYLE.values()]
    df = pd.DataFrame(
        [
            {"athlete": r.athlete.display_name, "date": d, "status": STATUS_STYLE[s][1]}
            for r in rows
            for d, s in r.history
        ]
    )
    df["date"] = pd.to_datetime(df["date"])
    df["date_end"] = df["date"] + pd.Timedelta(days=1)
    order = [r.athlete.display_name for r in rows]
    return (
        alt.Chart(df)
        .mark_rect(cornerRadius=2, stroke="white", strokeWidth=2)
        .encode(
            x=alt.X("date:T", title=None, axis=alt.Axis(format="%-d %b", grid=False)),
            x2="date_end:T",
            y=alt.Y("athlete:N", title=None, sort=order),
            color=alt.Color(
                "status:N",
                scale=alt.Scale(domain=labels, range=colours),
                legend=alt.Legend(title=None, orient="bottom", direction="horizontal"),
            ),
            tooltip=["athlete:N", alt.Tooltip("date:T", format="%a %-d %b"), "status:N"],
        )
        .properties(height=34 * len(rows) + 70)
        .configure(background="transparent")
        .configure_axis(labelColor=NEUTRAL, domain=False, ticks=False)
        .configure_legend(labelColor=NEUTRAL)
        .configure_view(strokeWidth=0)
    )


def _status_counts(rows: list[TeamRow]) -> str:
    counts = {s: sum(r.today.status.value == s for r in rows) for s in STATUS_DOT}
    return "  ".join(
        f"{STATUS_DOT[s]} **{n}** {STATUS_STYLE[s][1].lower()}" for s, n in counts.items() if n
    )


def team_page(rows: list[TeamRow], as_of: date) -> None:
    st.title(f"Team · {as_of:%A %-d %B}")
    st.markdown(_status_counts(rows))
    team_table(rows, as_of)
    st.caption(
        "Athletes to look at first are on top. Coach: your weekly rating (notes "
        "on the athlete page); last week's shows until you rate the new week. "
        "Form is (fitness − fatigue) as % of fitness. Last 7 days: hours · load. "
        "CP: critical power over the last 6 weeks (change vs the 6 weeks before). "
        "Fatigued CP: how much lower CP is late in long rides, last 6 weeks. "
        "Next race: priority, when, and readiness on race morning. "
        "Gear: items overdue or due soon for service. "
        "Weather: at home for today's training (Open-Meteo.com, CC BY 4.0). "
        "Rough: sessions felt poor or weak, or "
        "RPE 9–10, out of sessions with feel entered; 💬 comments. 🤒 sick, 🩹 injured. "
        "Load, health, comments and nutrition are context; they do not change the "
        "status. Pick an athlete above for details."
    )
    st.markdown(f"**Status, last {TEAM_DAYS} days**")
    st.altair_chart(team_strip(rows), width="stretch", theme=None)
    chart = season_strip(rows, as_of)
    if chart is not None:
        st.markdown("**Races, next 12 months**")
        st.altair_chart(chart, width="stretch", theme=None)
        st.caption(
            "Dot size: race priority. Colour: readiness from form on race morning in "
            "the projection of the planned workouts."
        )


def _report_maker(
    args: argparse.Namespace, athletes: list[Athlete], rules: Rules, start: date
) -> Callable[[], bytes]:
    """Built on click, on its own thread, with its own read-only connection."""

    def make() -> bytes:
        from readiness.report import build_report

        now = datetime.now(athletes[0].tz if athletes else UTC)
        if args.fixtures:
            return build_report(_fixture_db(), athletes, rules, start, now).encode()
        try:
            db = Database(Settings().data_dir / "readiness.duckdb", read_only=True)
        except duckdb.Error:
            return b"<p>The morning job is updating the data. Try again in a minute.</p>"
        try:
            return build_report(db, athletes, rules, start, now).encode()
        finally:
            db.close()

    return make


def report_button(
    args: argparse.Namespace, athletes: list[Athlete], rules: Rules, as_of: date
) -> None:
    from readiness.report import last_full_week

    start = last_full_week(as_of)
    st.divider()
    st.download_button(
        f"Weekly report, {start:%-d %b} to {start + timedelta(days=6):%-d %b}",
        data=_report_maker(args, athletes, rules, start),
        file_name=f"week-{start:%Y-%m-%d}.html",
        mime="text/html",
        icon=":material/description:",
    )
    st.caption(
        "One page per athlete for the last full week, to print or forward. The morning "
        "job also saves it every Monday in data/reports/."
    )


def _refresh(args: argparse.Namespace, athletes: list[Athlete]) -> None:
    """Runs before the next page load, while no read connection is open. Gear first,
    so the lactate rows show the newest kit."""
    import httpx

    from readiness.gear import refresh as refresh_gear
    from readiness.lactate import refresh as refresh_lactate
    from readiness.weather import refresh as refresh_weather

    settings = Settings()
    now = datetime.now(UTC)
    try:
        with httpx.Client(timeout=30) as http, _writable(args) as db:
            g = refresh_gear(settings, db, athletes, http, now)
            lac = refresh_lactate(settings, db, athletes, http, now, sync_comments=True)
            w = refresh_weather(settings, db, load_athletes(settings.athletes_file), http, now)
    except duckdb.Error:
        st.session_state.refresh_msg = (
            "error",
            "The morning job (or another dashboard tab) is using the database. "
            "Try again in a minute.",
        )
        return
    sheet = (
        f"{lac.sheet_rows} rows in {settings.lactate_sheet_tab}"
        if lac.sheet_skipped is None
        else f"sheet skipped ({lac.sheet_skipped})"
    )
    lines = [
        f"Gear: {g.items} items.",
        f"Lactate: {lac.readings} readings, {sheet}.",
        f"Weather: {w.places} places.",
    ]
    errors = g.errors + lac.errors + w.errors
    st.session_state.refresh_msg = ("error" if errors else "success", "  \n".join(lines + errors))


def refresh_button(args: argparse.Namespace, athletes: list[Athlete]) -> None:
    settings = Settings()
    if not (args.fixtures or settings.intervals_api_key):
        return
    left, right = st.columns([1, 3], vertical_alignment="center")
    left.button(
        "Refresh gear, lactate and weather",
        icon=":material/sync:",
        disabled=args.fixtures,
        on_click=_refresh,
        args=(args, athletes),
    )
    if args.fixtures:
        right.caption("Not with fixture data.")
    else:
        sheet = ""
        if settings.lactate_sheet_id:
            url = f"https://docs.google.com/spreadsheets/d/{settings.lactate_sheet_id}/edit"
            sheet = f" and rewrites the [{settings.lactate_sheet_tab}]({url}) tab"
        right.caption(
            "Reads gear, new comments and rides from intervals.icu" + sheet + ". "
            "The morning job does this daily."
        )
    msg = st.session_state.pop("refresh_msg", None)
    if msg:
        (st.success if msg[0] == "success" else st.error)(msg[1])


# --- page ---------------------------------------------------------------------------------


def health_banner(data: DashboardData) -> None:
    for h in data.active_health:
        until = f" until {h.end:%-d %b}" if h.end else ""
        what = f": {h.name}" if h.name else ""
        st.warning(
            f"**{h.label.capitalize()}** since {h.start:%-d %b}{until}{what}"
            + (f"  \n{h.description}" if h.description else ""),
            icon="🩹" if h.category == "INJURED" else "🤒",
        )


def athlete_voice(data: DashboardData) -> None:
    st.subheader("What the athlete says")
    left, right = st.columns([3, 2], gap="large")
    with left:
        if not data.comments:
            st.write("No comments in the last 14 days.")
        for c in data.comments[:12]:
            when = f"{c.at:%a %-d %b}"
            if c.kind == "wellness":
                who = "Wellness note"
            else:
                who = c.author or ("Athlete" if c.by_athlete else "Coach")
                if not c.by_athlete and "coach" not in who.lower():
                    who += " (coach)"
                who += f" on {c.session}" if c.session else ""
            st.markdown(f"**{who}** · {when}  \n{c.text}")
    with right:
        if not data.feels:
            st.write("No feel or RPE entered in the last 14 days.")
        else:
            rows = [
                {
                    "Day": f"{f.date:%a %-d %b}",
                    "Session": f.session,
                    "Feel": (f.feel_label or "–").capitalize(),
                    "RPE": "–" if f.rpe is None else str(f.rpe),
                }
                for f in data.feels
            ]
            st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
            st.caption("Feel uses intervals.icu's scale: strong, good, normal, poor, weak.")


def energy_tiles(e: EnergySummary) -> None:
    st.subheader("Energy balance")
    if not e.available:
        st.write("No activity energy or nutrition entries in intervals.icu yet.")
        return
    y = e.yesterday
    off = {"delta_color": "off", "delta_arrow": "off"}
    c = st.columns(5)
    if y is not None and y.logged:
        c[0].metric("Eaten yesterday", _fmt(y.eaten_kcal, "{:.0f} kcal"))
        gkg = None if y.carbs_g_per_kg is None else f"{y.carbs_g_per_kg:.1f} g/kg"
        c[1].metric("Carbs yesterday", _fmt(y.carbs_g, "{:.0f} g"), gkg, **off)
    else:
        c[0].metric("Eaten yesterday", "not logged")
        c[1].metric("Carbs yesterday", "–")
    if y is not None:
        work = f"{y.work_kj:.0f} kJ work" if y.work_kj else None
        c[2].metric("Burned in training yesterday", f"{y.burned_kcal:.0f} kcal", work, **off)
    avg_g = None if e.avg_carbs_g_per_kg is None else f"{e.avg_carbs_g_per_kg:.1f} g/kg carbs"
    c[3].metric("Eaten, 7-day average", _fmt(e.avg_eaten_kcal, "{:.0f} kcal"), avg_g, **off)
    c[4].metric("Days logged, last 7", f"{e.logged_days_7} of 7")


def energy_chart(e: EnergySummary) -> alt.LayerChart:
    df = pd.DataFrame(
        [
            {
                "date": d.date,
                "eaten": d.eaten_kcal,
                "burned": d.burned_kcal or None,
                "carbs_gkg": d.carbs_g_per_kg,
            }
            for d in e.days
        ]
    )
    df["date"] = pd.to_datetime(df["date"])
    df["date_end"] = df["date"] + pd.Timedelta(days=1)
    x = alt.X("date:T", title=None, axis=alt.Axis(format="%-d %b", grid=False))
    tips = [
        alt.Tooltip("date:T", format="%a %-d %b"),
        alt.Tooltip("eaten:Q", title="Eaten (kcal)", format=".0f"),
        alt.Tooltip("burned:Q", title="Burned in training (kcal)", format=".0f"),
        alt.Tooltip("carbs_gkg:Q", title="Carbs (g/kg)", format=".1f"),
    ]
    eaten = (
        alt.Chart(df)
        .mark_rect(color=SERIES, stroke="white", strokeWidth=1, opacity=0.85)
        .encode(
            x=x, x2="date_end:T", y=alt.Y("eaten:Q", title="kcal"), y2=alt.datum(0), tooltip=tips
        )
    )
    burned = (
        alt.Chart(df)
        .mark_point(color=FATIGUE, filled=True, size=45, shape="diamond")
        .encode(x=x, y="burned:Q", tooltip=tips)
    )
    title = "Eaten (bars) and burned in training (diamonds)"
    return alt.layer(eaten, burned, title=title).properties(height=240)


def health_log(data: DashboardData) -> None:
    if not data.health:
        return
    with st.expander(f"Sick and injured, last 12 months ({len(data.health)})"):
        rows = [
            {
                "What": h.label.capitalize(),
                "From": f"{h.start:%-d %b %Y}",
                "To": "open" if h.end is None else f"{h.end:%-d %b %Y}",
                "Days": h.days(data.as_of),
                "Note": " – ".join(x for x in (h.name, h.description) if x),
            }
            for h in data.health
        ]
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")


def _rating_keys(data: DashboardData) -> tuple[str, str]:
    base = f"rate_{data.athlete.id}_{data.this_week.start:%Y%m%d}"
    return base + "_rating", base + "_note"


def _save_rating(args: argparse.Namespace, data: DashboardData, clear: bool) -> None:
    rating_key, note_key = _rating_keys(data)
    rating = st.session_state.get(rating_key)
    week = data.this_week.start
    try:
        with _writable(args) as db:
            if clear:
                clear_rating(db, data.athlete.id, week)
            elif rating is None:
                st.session_state.rating_msg = ("error", "Pick green, amber or red first.")
                return
            else:
                note = st.session_state.get(note_key)
                set_rating(db, data.athlete.id, week, rating, note, datetime.now(UTC))
    except duckdb.Error:
        st.session_state.rating_msg = (
            "error",
            "Could not save: the morning job (or another dashboard tab) is using the "
            "database. Try again in a minute.",
        )
        return
    except ValueError as e:
        st.session_state.rating_msg = ("error", str(e))
        return
    if clear:
        st.session_state.pop(rating_key, None)
        st.session_state.pop(note_key, None)
    st.session_state.rating_msg = ("success", "Rating cleared." if clear else "Rating saved.")


def _status_mix(w: WeekView) -> str:
    return (
        " ".join(f"{STATUS_DOT[s]}{w.statuses[s]}" for s in STATUS_DOT if w.statuses.get(s)) or "–"
    )


def coach_rating(args: argparse.Namespace, data: DashboardData) -> None:
    st.subheader("Coach rating this week")
    week = data.this_week
    if week is None:
        return
    current = week.rating
    rating_key, note_key = _rating_keys(data)
    left, right = st.columns([2, 3], gap="large")
    with left:
        with st.form(f"form_{rating_key}", border=False):
            st.radio(
                f"Week of {week.start:%-d %b}",
                RATINGS,
                index=None if current is None else RATINGS.index(current.rating),
                format_func=lambda r: f"{RATING_STYLE[r][0]} {RATING_STYLE[r][1]}",
                horizontal=True,
                key=rating_key,
            )
            st.text_area(
                "Note (only you see this)",
                value=(current.note or "") if current else "",
                max_chars=NOTE_MAX,
                height=90,
                key=note_key,
            )
            a, b = st.columns(2)
            a.form_submit_button(
                "Save", type="primary", on_click=_save_rating, args=(args, data, False)
            )
            b.form_submit_button(
                "Clear", disabled=current is None, on_click=_save_rating, args=(args, data, True)
            )
        msg = st.session_state.pop("rating_msg", None)
        if msg:
            (st.success if msg[0] == "success" else st.error)(msg[1])
        if current is not None:
            st.caption(f"Set {current.set_at.astimezone(data.athlete.tz):%a %-d %b %H:%M}.")
    with right:
        rows = [
            {
                "Week of": f"{w.start:%-d %b}",
                "Coach": "–" if w.rating is None else f"{w.rating.icon} {w.rating.label}",
                "Daily status": _status_mix(w),
                "Note": (w.rating.note or "") if w.rating else "",
            }
            for w in reversed(data.weeks)
        ]
        st.dataframe(
            pd.DataFrame(rows),
            hide_index=True,
            width="stretch",
            column_config={"Note": st.column_config.TextColumn(width="large")},
        )
        st.caption(
            "Your rating next to the automatic daily status for each week (days per "
            "status). The rating is stored only in the local database."
        )


def athlete_page(data: DashboardData, args: argparse.Namespace, rules: Rules) -> None:
    health_banner(data)
    left, right = st.columns([3, 2], gap="large")
    with left:
        status_card(data)
    with right:
        plan_today(data, rules.weather)
    health_log(data)

    st.divider()
    coach_rating(args, data)

    st.divider()
    athlete_voice(data)

    if data.load is not None:
        st.divider()
        load_tiles(data.load)
        if data.load.available:
            st.altair_chart(load_chart(data.load), width="stretch")
            st.caption("Lines: fitness (42-day) and fatigue (7-day) load. Bars: daily load.")

    if data.season is not None and data.season.available:
        st.divider()
        season_tiles(data.season)
        st.altair_chart(season_chart(data.season), width="stretch")
        if data.season.races:
            race_table(data.season, data.race_weather)
        st.caption(
            "Fitness and form on race morning (the day before the race), projected by "
            "intervals.icu from the planned workouts; measured for past races. Past the "
            "last planned workout the projection assumes rest, so a race beyond the plan "
            "reads 'not planned yet'. Targets per priority are in config/rules.yaml. "
            "Context only: this never changes the daily status."
        )

    if data.power is not None:
        st.divider()
        power_tiles(data.power, data.as_of)
        if data.power.available:
            st.altair_chart(power_chart(data.power), width="stretch")
            power_table(data.power)
            st.caption(
                "Rides only. Critical power and W′ come from intervals.icu's 2-parameter "
                "model on each period's best efforts. A drop in short-duration power "
                "often means a lack of hard efforts, not lost fitness."
            )
            if sum(1 for m in data.power.cp_history if m.cp) >= 7:
                st.altair_chart(cp_trend_chart(data.power), width="stretch")
        if data.durability is not None and data.power.available:
            durability_section(data.durability)

    if data.energy is not None:
        st.divider()
        energy_tiles(data.energy)
        if data.energy.available:
            st.altair_chart(energy_chart(data.energy), width="stretch")
            st.caption(
                "Burned counts training only (activity calories), not daily living. "
                "Days without a nutrition entry stay empty."
            )

    if data.gear or data.unregistered_bikes:  # hidden while there is nothing to show
        st.divider()
        gear_section(data)
    st.divider()
    equipment_section(data, args)

    st.divider()
    st.header("Last 8 weeks")
    if not data.trends:
        st.write("No recovery source configured.")
    else:
        df = _trend_frame(data)
        st.markdown("**Daily status**")
        # Streamlit's chart theme collapses rect cells to zero height; draw this one
        # plain, on a transparent background with mid-grey text that reads in both modes.
        st.altair_chart(status_strip(df), width="stretch", theme=None)
        st.altair_chart(
            metric_chart(
                df,
                "HRV (RMSSD)",
                "ms",
                "hrv_ms",
                "hrv_mean7_ms",
                "hrv_base_ms",
                "hrv_base_lo_ms",
                "hrv_base_hi_ms",
            ),
            width="stretch",
        )
        st.caption(
            "Blue line: 7-day mean. Dots: daily value. "
            "Dashed line and grey band: baseline and ±1 SD."
        )
        st.altair_chart(
            metric_chart(
                df, "Resting heart rate", "bpm", "rhr_bpm", "rhr_mean7_bpm", "rhr_base_bpm"
            ),
            width="stretch",
        )
        st.caption("Blue line: 7-day mean. Dots: daily value. Dashed line: baseline.")
        st.altair_chart(sleep_chart(df), width="stretch")
        st.caption("Bars: time asleep. Dashed line: sleep need.")
        with st.expander("Table view"):
            table = df.drop(columns=["status", "date_end", "datum_lo", "datum_hi"])
            st.dataframe(table, hide_index=True, width="stretch")

    st.divider()
    st.header("Next 7 days")
    upcoming_table(data)


# --- phone ------------------------------------------------------------------------------

PHONE = "phone"  # ?view=phone: the layout for the home-screen link on a phone
PHONE_CSS = """<style>
[data-testid="stMainBlockContainer"] {padding: 2.5rem 0.75rem 3rem 0.75rem;}
</style>"""


def is_phone() -> bool:
    return st.query_params.get("view") == PHONE


def _open_athlete(name: str) -> None:
    st.session_state.view = name  # the View select box, before it is drawn again


def _set_layout() -> None:
    if st.session_state.phone_layout:
        st.query_params["view"] = PHONE
    else:
        st.query_params.pop("view", None)


def layout_toggle() -> None:
    st.divider()
    st.toggle(
        "Phone layout",
        value=is_phone(),
        key="phone_layout",
        on_change=_set_layout,
        help="Today first, one athlete per card. The link with ?view=phone opens it directly.",
    )


def phone_team(rows: list[TeamRow], as_of: date) -> None:
    st.subheader(f"Team · {as_of:%a %-d %b}")
    st.markdown(_status_counts(rows))
    for r in rows:
        s = r.today.status.value
        icons = "".join(HEALTH_ICON[h.category] for h in r.health)
        with st.container(border=True):
            st.markdown(
                f"{STATUS_DOT[s]} **{r.athlete.display_name}** {icons} · {STATUS_STYLE[s][1]}"
            )
            why = _why(r, as_of)
            if why:
                st.caption(why)
            today = " + ".join(x.title for x in r.sessions_today) or "nothing planned"
            weather = f" · {r.weather.short}" if r.weather is not None else ""
            st.markdown(f"Today: {today}{weather}")
            st.button(
                "Open",
                key=f"open_{r.athlete.id}",
                on_click=_open_athlete,
                args=(r.athlete.display_name,),
            )
    if any(r.weather is not None for r in rows):
        st.caption(WEATHER_CREDIT)


def phone_athlete(data: DashboardData, rules: Rules) -> None:
    health_banner(data)
    status_card(data)
    plan_today(data, rules.weather)
    health_log(data)
    athlete_voice(data)
    st.subheader("Next 7 days")
    upcoming_table(data)
    st.caption("Charts, power, season and equipment: turn off the phone layout below.")


def main() -> None:
    # A short title: it is the name under the icon on a phone's home screen.
    st.set_page_config(page_title="Readiness", page_icon="🌅", layout="wide")
    args = _args()
    athletes, rules, as_of, db = _context(args)
    try:
        _page(args, athletes, rules, as_of, db)
    finally:
        if not args.fixtures:
            db.close()


def _page(
    args: argparse.Namespace, athletes: list[Athlete], rules: Rules, as_of: date, db: Database
) -> None:
    if args.fixtures:
        st.info("Showing synthetic fixture data.")
    names = {a.display_name: a for a in athletes}
    options = [TEAM, *names]
    if "view" not in st.session_state:  # first load: open the athlete in the URL, if any
        wanted = st.query_params.get("athlete") or args.athlete
        st.session_state.view = next((a.display_name for a in athletes if a.id == wanted), TEAM)
    if st.session_state.view not in options:
        st.session_state.view = TEAM
    choice = st.selectbox("View", options, key="view", label_visibility="collapsed")
    phone = is_phone()
    if phone:
        st.markdown(PHONE_CSS, unsafe_allow_html=True)
    if choice == TEAM:
        st.query_params.pop("athlete", None)
        if phone:
            phone_team(load_team(db, athletes, rules, as_of, None), as_of)
            team_incidents(db, athletes, as_of)
            layout_toggle()
            return
        if args.fixtures:
            from readiness.app.fixtures import FIXTURE_TEAM_GEAR_ATHLETE as team_account
        else:
            team_account = Settings().team_gear_athlete
        team_page(load_team(db, athletes, rules, as_of, team_account), as_of)
        team_gear_section(db, athletes, team_account, as_of)
        team_incidents(db, athletes, as_of)
        report_button(args, athletes, rules, as_of)
        refresh_button(args, athletes)
    else:
        athlete = names[choice]
        st.query_params["athlete"] = athlete.id
        if phone:
            phone_athlete(load(db, athlete, rules, as_of), rules)
        else:
            athlete_page(load(db, athlete, rules, as_of), args, rules)
    layout_toggle()


main()
