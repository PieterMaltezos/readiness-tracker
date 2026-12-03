"""Streamlit dashboard. Read-only: it never writes to the database or any service.

uv run readiness dashboard --athlete me            # real data
uv run readiness dashboard --athlete me --fixtures  # synthetic data
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, datetime

import altair as alt
import pandas as pd
import streamlit as st

from readiness.app.data import STATUS_STYLE, DashboardData, load
from readiness.config import Athlete, Settings, load_athletes, load_rules
from readiness.model.rules import Level
from readiness.sources.base import PlannedSession
from readiness.storage.db import Database

# Reference palette: categorical slot 1 for the measured series, neutrals for context.
SERIES = "#257de0"
NEUTRAL = "#9c9c9c"
BAND = "#cfcfcf"
NEED = "#444444"  # reads over the blue bars
INTENSITY_LABEL = {"easy": "Easy", "moderate": "Moderate", "hard": "Hard", "unknown": "Unknown"}


def _args() -> argparse.Namespace:
    p = argparse.ArgumentParser()
    p.add_argument("--athlete", default="me")
    p.add_argument("--fixtures", action="store_true")
    p.add_argument("--date")
    return p.parse_known_args(sys.argv[1:])[0]


@st.cache_resource
def _fixture_db(athlete_id: str) -> Database:
    from readiness.app.fixtures import fixture_database

    return fixture_database(athlete_id)


def get_data(args: argparse.Namespace) -> DashboardData:
    settings = Settings()
    rules = load_rules(settings.rules_file)
    if args.fixtures:
        from readiness.app.fixtures import FIXTURE_AS_OF

        athlete = Athlete(
            id=args.athlete,
            display_name="Fixture athlete",
            recovery_source="whoop",
            plan_source="trainingpeaks_ics",
        )
        as_of = date.fromisoformat(args.date) if args.date else FIXTURE_AS_OF
        return load(_fixture_db(athlete.id), athlete, rules, as_of)
    athlete = load_athletes(settings.athletes_file).get(args.athlete)
    as_of = date.fromisoformat(args.date) if args.date else datetime.now(athlete.tz).date()
    # Read-only connection: the morning job owns writes.
    path = settings.data_dir / "readiness.duckdb"
    if not path.exists():
        st.error(f"No database at {path}. Run `readiness whoop-sync` and `readiness tp-sync`.")
        st.stop()
    with Database(path) as db:
        return load(db, athlete, rules, as_of)


# --- pieces -------------------------------------------------------------------------------


def _session_line(s: PlannedSession) -> str:
    kind = " · ".join([INTENSITY_LABEL[s.intensity_est.value], *s.tags])
    dur = f"{s.duration_min:.0f} min" if s.duration_min else "no duration"
    return f"**{s.title}**  \n{kind} · {dur}"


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


def plan_and_fuel(data: DashboardData) -> None:
    st.subheader("Planned today")
    if not data.sessions_today:
        st.write("Nothing planned.")
    for s in data.sessions_today:
        st.markdown(_session_line(s))
    st.subheader("Fuelling")
    if data.nutrition_today is None:
        st.caption("No fuelling targets yet. Nutrition arrives in phase 5.")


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
    st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)


# --- page ---------------------------------------------------------------------------------


def main() -> None:
    st.set_page_config(page_title="Morning readiness", page_icon="🌅", layout="wide")
    args = _args()
    data = get_data(args)
    if args.fixtures:
        st.info("Showing synthetic fixture data.")

    left, right = st.columns([3, 2], gap="large")
    with left:
        status_card(data)
    with right:
        plan_and_fuel(data)

    st.divider()
    st.header("Last 8 weeks")
    if not data.trends:
        st.write("No recovery source configured.")
    else:
        df = _trend_frame(data)
        st.markdown("**Daily status**")
        # Streamlit's chart theme collapses rect cells to zero height; draw this one
        # plain, on a transparent background with mid-grey text that reads in both modes.
        st.altair_chart(status_strip(df), use_container_width=True, theme=None)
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
            use_container_width=True,
        )
        st.caption(
            "Blue line: 7-day mean. Dots: daily value. "
            "Dashed line and grey band: baseline and ±1 SD."
        )
        st.altair_chart(
            metric_chart(
                df, "Resting heart rate", "bpm", "rhr_bpm", "rhr_mean7_bpm", "rhr_base_bpm"
            ),
            use_container_width=True,
        )
        st.caption("Blue line: 7-day mean. Dots: daily value. Dashed line: baseline.")
        st.altair_chart(sleep_chart(df), use_container_width=True)
        st.caption("Bars: time asleep. Dashed line: sleep need.")
        with st.expander("Table view"):
            table = df.drop(columns=["status", "date_end", "datum_lo", "datum_hi"])
            st.dataframe(table, hide_index=True, use_container_width=True)

    st.divider()
    st.header("Next 7 days")
    upcoming_table(data)


main()
