"""Streamlit dashboard. Read-only: it never writes to the database or any service.

uv run readiness dashboard                  # team overview, then any athlete
uv run readiness dashboard --athlete me     # open on one athlete
uv run readiness dashboard --fixtures       # synthetic data
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, datetime

import altair as alt
import duckdb
import pandas as pd
import streamlit as st

from readiness.app.data import STATUS_STYLE, TEAM_DAYS, DashboardData, TeamRow, load, load_team
from readiness.config import Athlete, Rules, Settings, load_athletes, load_rules
from readiness.model.load import LoadSummary
from readiness.model.rules import Level
from readiness.sources.base import PlannedSession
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
    except duckdb.IOException:
        st.warning("The morning job is updating the data. Reload in a minute.")
        st.stop()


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


def plan_today(data: DashboardData) -> None:
    st.subheader("Planned today")
    if not data.sessions_today:
        st.write("Nothing planned.")
    for s in data.sessions_today:
        st.markdown(_session_line(s))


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
        }
        for s in data.upcoming
    ]
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")


# --- team ---------------------------------------------------------------------------------

STATUS_DOT = {"go": "🟢", "caution": "🟠", "talk to coach": "🔴", "insufficient data": "⚪"}


def team_table(rows: list[TeamRow]) -> None:
    out = []
    for r in rows:
        ls = r.load
        st_ = r.today.status.value
        out.append(
            {
                "Status": f"{STATUS_DOT[st_]} {STATUS_STYLE[st_][1]}",
                "Athlete": r.athlete.display_name,
                "Why": " · ".join(r.flags)
                or (r.today.reasons[0].text if r.today.status.value != "go" else ""),
                "Today": " + ".join(s.title for s in r.sessions_today) or "–",
                "Fitness": _fmt(ls.fitness),
                "Fatigue": _fmt(ls.fatigue),
                "Form": "–" if ls.form_pct is None else f"{ls.form_pct:+.0f}% {ls.zone}",
                "Hours 7d": f"{ls.hours_7d:.1f}" if ls.available else "–",
                "Load 7d": f"{ls.load_7d:.0f}" if ls.available else "–",
                "Recovery to": "–" if r.latest_data is None else f"{r.latest_data:%-d %b}",
            }
        )
    st.dataframe(
        pd.DataFrame(out),
        hide_index=True,
        width="stretch",
        column_config={"Why": st.column_config.TextColumn(width="large")},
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


def team_page(rows: list[TeamRow], as_of: date) -> None:
    st.title(f"Team · {as_of:%A %-d %B}")
    counts = {s: sum(r.today.status.value == s for r in rows) for s in STATUS_DOT}
    st.markdown(
        "  ".join(
            f"{STATUS_DOT[s]} **{n}** {STATUS_STYLE[s][1].lower()}" for s, n in counts.items() if n
        )
    )
    team_table(rows)
    st.caption(
        "Athletes to look at first are on top. Form is (fitness − fatigue) as % of "
        "fitness. Load figures are context; they do not change the status. Pick an "
        "athlete above for details."
    )
    st.markdown(f"**Status, last {TEAM_DAYS} days**")
    st.altair_chart(team_strip(rows), width="stretch", theme=None)


# --- page ---------------------------------------------------------------------------------


def athlete_page(data: DashboardData) -> None:
    left, right = st.columns([3, 2], gap="large")
    with left:
        status_card(data)
    with right:
        plan_today(data)

    if data.load is not None:
        st.divider()
        load_tiles(data.load)
        if data.load.available:
            st.altair_chart(load_chart(data.load), width="stretch")
            st.caption("Lines: fitness (42-day) and fatigue (7-day) load. Bars: daily load.")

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


def main() -> None:
    st.set_page_config(page_title="Morning readiness", page_icon="🌅", layout="wide")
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
    wanted = st.query_params.get("athlete") or args.athlete
    start = next((a.display_name for a in athletes if a.id == wanted), TEAM)
    choice = st.selectbox("View", options, index=options.index(start), label_visibility="collapsed")
    if choice == TEAM:
        st.query_params.pop("athlete", None)
        team_page(load_team(db, athletes, rules, as_of), as_of)
    else:
        athlete = names[choice]
        st.query_params["athlete"] = athlete.id
        athlete_page(load(db, athlete, rules, as_of))


main()
