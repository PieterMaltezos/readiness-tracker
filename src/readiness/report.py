"""Weekly coach report: one printable page per athlete for a Monday-to-Sunday week.

Built from what the dashboard shows: daily statuses, the coach's rating, training
load, health, what the athlete said, nutrition, power and the next race. Written
as one self-contained HTML file under data/reports/. Nothing is sent anywhere;
the file is the coach's to print or forward. All athlete text is escaped.
"""

from __future__ import annotations

import html
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from readiness.app.data import STATUS_STYLE, _days
from readiness.config import Athlete, Rules
from readiness.model.load import LoadSummary, form_zone, load_summary
from readiness.model.monitor import (
    Comment,
    HealthCase,
    comments,
    energy,
    health_cases,
    session_feels,
)
from readiness.model.power import PowerProfile, power_profile
from readiness.model.rating import RATING_STYLE, CoachRating, ratings, week_start
from readiness.model.rules import Status, evaluate
from readiness.model.season import RaceReadiness, season
from readiness.sources import registry
from readiness.storage.db import Database

LOAD_JUMP = 0.25  # flag a week this much above or below the 4-week average
COMMENTS_SHOWN = 6
COMMENT_MAX = 280


def last_full_week(today: date) -> date:
    """Monday of the last complete Monday-to-Sunday week before today."""
    return week_start(today) - timedelta(days=7)


@dataclass
class AthleteWeek:
    athlete: Athlete
    start: date  # Monday
    days: list[tuple[date, str]]  # (date, status value), Monday to Sunday
    rating: CoachRating | None
    load: LoadSummary
    fitness_start: float | None  # the Sunday before
    health: list[tuple[HealthCase, int]] = field(default_factory=list)  # (case, days in week)
    comments: list[Comment] = field(default_factory=list)
    rough: int = 0
    feel_sessions: int = 0
    logged_days: int = 0
    avg_eaten_kcal: float | None = None
    avg_carbs_g_per_kg: float | None = None
    power: PowerProfile | None = None
    next_race: RaceReadiness | None = None

    @property
    def end(self) -> date:
        return self.start + timedelta(days=6)

    def count(self, status: Status) -> int:
        return sum(s == status.value for _, s in self.days)

    @property
    def fitness_change(self) -> float | None:
        if self.load.fitness is None or self.fitness_start is None:
            return None
        return self.load.fitness - self.fitness_start

    @property
    def flags(self) -> list[str]:
        """What stands out this week, most important first."""
        out = []
        talk, caution = self.count(Status.TALK_TO_COACH), self.count(Status.CAUTION)
        if talk:
            out.append(f"{talk} talk-to-coach day{'s' * (talk > 1)}")
        if caution >= 3:
            out.append(f"{caution} caution days")
        for case, n in self.health:
            out.append(
                f"{case.label} {n} day{'s' * (n > 1)}" + (f": {case.name}" if case.name else "")
            )
        if self.rating is not None and self.rating.rating == "red":
            out.append("your rating: concern")
        ls = self.load
        if ls.load_weekly_avg and ls.load_7d:
            ratio = ls.load_7d / ls.load_weekly_avg - 1
            if abs(ratio) >= LOAD_JUMP:
                more = "above" if ratio > 0 else "below"
                out.append(f"load {abs(ratio):.0%} {more} the 4-week average")
        if ls.zone == "high risk":
            out.append(f"form {ls.form_pct:+.0f}% (high risk)")
        if self.feel_sessions and self.rough * 2 >= self.feel_sessions and self.rough >= 2:
            out.append(f"{self.rough} of {self.feel_sessions} sessions felt rough")
        r = self.next_race
        if r is not None and r.verdict in ("too tired", "too fresh"):
            out.append(f"{r.race.priority} race {r.race.title} in {r.days_to_go} d: {r.verdict}")
        if self.power is not None and (self.power.cp_change_pct or 0) <= -5:
            out.append(f"CP {self.power.cp_change_pct:+.0f}% vs the 6 weeks before")
        return out


def build_week(db: Database, athlete: Athlete, rules: Rules, start: date) -> AthleteWeek:
    start = week_start(start)
    end = start + timedelta(days=6)
    has = registry.has_recovery(athlete)
    days = _days(db, athlete, rules, end, 7)
    statuses = [
        (d, evaluate(athlete.id, d, days, rules, athlete.sleep_need_hours, has).status.value)
        for d in (start + timedelta(days=i) for i in range(7))
    ]
    upcoming = registry.planned(db, athlete, end + timedelta(days=1), end + timedelta(days=7))
    ls = load_summary(db, athlete.id, end, upcoming)
    before = next((x for x in ls.days if x.date == start - timedelta(days=1)), None)
    week_ratings = ratings(db, athlete.id, start, start)
    feels = session_feels(db, athlete.id, start, end)
    e = energy(db, athlete.id, end + timedelta(days=1), n_days=8)  # its "last 7" = this week
    has_icu = athlete.intervals_id() is not None
    health = [
        (h, sum(h.active(start + timedelta(days=i)) for i in range(7)))
        for h in health_cases(db, athlete.id, end)
    ]
    nxt = season(db, athlete.id, end, rules.races).next_race if has_icu else None
    return AthleteWeek(
        athlete=athlete,
        start=start,
        days=statuses,
        rating=week_ratings[0] if week_ratings else None,
        load=ls,
        fitness_start=before.ctl if before else None,
        health=[(h, n) for h, n in health if n],
        comments=comments(db, athlete.id, start, end),
        rough=sum(f.rough for f in feels),
        feel_sessions=len(feels),
        logged_days=e.logged_days_7,
        avg_eaten_kcal=e.avg_eaten_kcal,
        avg_carbs_g_per_kg=e.avg_carbs_g_per_kg,
        power=power_profile(db, athlete.id, end) if has_icu else None,
        next_race=nxt,
    )


# --- HTML -------------------------------------------------------------------------------

CSS = """
:root { color-scheme: light; --ink: #1f1f1f; --muted: #6b6b6b; --line: #e3e3e3; }
* { box-sizing: border-box; }
body { margin: 0; background: #fff; color: var(--ink);
  font: 14px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
main { max-width: 820px; margin: 0 auto; padding: 24px 16px; }
section { padding-bottom: 24px; margin-bottom: 24px; border-bottom: 1px solid var(--line); }
h1 { font-size: 22px; margin: 0 0 4px; } h2 { font-size: 19px; margin: 0 0 4px; }
h3 { font-size: 14px; margin: 16px 0 6px; text-transform: uppercase; letter-spacing: .04em;
  color: var(--muted); }
.muted { color: var(--muted); }
.strip { display: flex; gap: 4px; margin: 10px 0; }
.day { flex: 1; text-align: center; font-size: 11px; color: var(--muted); }
.cell { height: 22px; border-radius: 3px; margin-bottom: 2px; }
.grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px 16px; }
.k { font-size: 12px; color: var(--muted); } .v { font-size: 17px; font-weight: 600; }
.s { font-size: 12px; color: var(--muted); }
.badge { display: inline-block; padding: 2px 8px; border-radius: 10px; font-size: 12px;
  font-weight: 600; color: #fff; }
ul { margin: 4px 0; padding-left: 20px; }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--line);
  vertical-align: top; }
th { color: var(--muted); font-weight: 600; }
.scroll { overflow-x: auto; }
blockquote { margin: 6px 0; padding: 4px 10px; border-left: 3px solid var(--line); }
@media (max-width: 600px) { .grid { grid-template-columns: repeat(2, 1fr); } }
@media print { main { padding: 0; } section.athlete { break-before: page; border: 0; } }
"""


def _e(text: object) -> str:
    return html.escape(str(text), quote=True)


def _n(v: float | None, fmt: str = "{:.0f}") -> str:
    return "–" if v is None else fmt.format(v)


def _rating_badge(r: CoachRating | None) -> str:
    if r is None:
        return '<span class="muted">not rated</span>'
    colour = RATING_STYLE[r.rating][2]
    return f'<span class="badge" style="background:{colour}">{_e(r.label)}</span>'


def _strip(w: AthleteWeek) -> str:
    cells = []
    for d, s in w.days:
        icon, label, colour = STATUS_STYLE[s]
        cells.append(
            f'<div class="day" title="{_e(label)}"><div class="cell" '
            f'style="background:{colour}"></div>{d:%a}</div>'
        )
    return f'<div class="strip">{"".join(cells)}</div>'


def _tile(key: str, value: str, sub: str = "") -> str:
    return f'<div><div class="k">{_e(key)}</div><div class="v">{_e(value)}</div>' + (
        f'<div class="s">{_e(sub)}</div></div>' if sub else "</div>"
    )


def _athlete_html(w: AthleteWeek) -> str:
    ls = w.load
    parts = [
        '<section class="athlete">',
        f"<h2>{_e(w.athlete.display_name)}</h2>",
        f'<div class="muted">Week of {w.start:%-d %b} to {w.end:%-d %b %Y} · '
        f"your rating: {_rating_badge(w.rating)}</div>",
    ]
    if w.rating is not None and w.rating.note:
        parts.append(f"<blockquote>{_e(w.rating.note)}</blockquote>")
    parts.append(_strip(w))
    flags = w.flags
    parts.append("<h3>Worth a look</h3>")
    parts.append(
        "<ul>" + "".join(f"<li>{_e(f)}</li>" for f in flags) + "</ul>"
        if flags
        else '<p class="muted">Nothing stands out.</p>'
    )
    avg_h = "" if ls.hours_weekly_avg is None else f"avg {ls.hours_weekly_avg:.1f} h"
    avg_l = "" if ls.load_weekly_avg is None else f"avg {ls.load_weekly_avg:.0f}"
    change = "" if w.fitness_change is None else f"{w.fitness_change:+.0f} this week"
    zone = form_zone(ls.form_pct)
    form = "–" if ls.form_pct is None else f"{ls.form_pct:+.0f}%"
    cp = w.power.recent_cp if w.power is not None else None
    cp_sub = (
        ""
        if w.power is None or w.power.cp_change_pct is None
        else f"{w.power.cp_change_pct:+.0f}% vs 6 wks before"
    )
    tiles = [
        _tile("Hours", f"{ls.hours_7d:.1f}" if ls.available else "–", avg_h),
        _tile("Load", f"{ls.load_7d:.0f}" if ls.available else "–", avg_l),
        _tile("Fitness (CTL)", _n(ls.fitness), change),
        _tile("Form on Sunday", form, zone or ""),
        _tile(
            "Sessions felt rough",
            f"{w.rough} of {w.feel_sessions}" if w.feel_sessions else "–",
            "feel poor/weak or RPE 9–10",
        ),
        _tile("Comments", str(len(w.comments))),
        _tile(
            "Nutrition logged",
            f"{w.logged_days} of 7 days",
            ""
            if w.avg_eaten_kcal is None
            else f"avg {w.avg_eaten_kcal:.0f} kcal"
            + ("" if w.avg_carbs_g_per_kg is None else f" · {w.avg_carbs_g_per_kg:.1f} g/kg"),
        ),
        _tile("Critical power", _n(cp and cp.cp, "{:.0f} W"), cp_sub),
    ]
    parts.append('<h3>The week</h3><div class="grid">' + "".join(tiles) + "</div>")
    if w.health:
        parts.append("<h3>Sick and injured</h3><ul>")
        for h, n in w.health:
            until = "open" if h.end is None else f"{h.end:%-d %b}"
            note = " – ".join(x for x in (h.name, h.description) if x)
            parts.append(
                f"<li>{_e(h.label.capitalize())} {h.start:%-d %b} to {until} "
                f"({n} day{'s' * (n > 1)} this week){': ' + _e(note) if note else ''}</li>"
            )
        parts.append("</ul>")
    if w.comments:
        parts.append("<h3>What the athlete said</h3>")
        for c in w.comments[:COMMENTS_SHOWN]:
            who = "Wellness note" if c.kind == "wellness" else (c.author or "Athlete")
            if c.kind == "activity" and not c.by_athlete and "coach" not in who.lower():
                who += " (coach)"
            where = f" on {c.session}" if c.session else ""
            text = c.text if len(c.text) <= COMMENT_MAX else c.text[: COMMENT_MAX - 1] + "…"
            parts.append(
                f'<div class="s">{_e(who + where)} · {c.at:%a %-d %b}</div>'
                f"<blockquote>{_e(text)}</blockquote>"
            )
        if len(w.comments) > COMMENTS_SHOWN:
            parts.append(f'<p class="muted">and {len(w.comments) - COMMENTS_SHOWN} more.</p>')
    parts.append("<h3>Ahead</h3><ul>")
    planned = ls.planned_hours_7d
    plan_load = "" if ls.planned_load_7d is None else f", load {ls.planned_load_7d:.0f}"
    parts.append(
        f"<li>Planned next week: {planned or 0:.1f} h{plan_load}</li>"
        if planned
        else "<li>Nothing planned for next week yet.</li>"
    )
    r = w.next_race
    if r is not None:
        form_r = (
            ""
            if r.form_pct is None or r.verdict == "not planned yet"
            else f", form on race morning {r.form_pct:+.0f}%"
        )
        parts.append(
            f"<li>Next race: {_e(r.race.priority)} · {_e(r.race.title)}, "
            f"{r.race.date:%a %-d %b} (in {r.days_to_go} d){form_r}: {_e(r.verdict)}</li>"
        )
    parts.append("</ul></section>")
    return "\n".join(parts)


def _overview(weeks: list[AthleteWeek]) -> str:
    rows = []
    for w in weeks:
        mix = " · ".join(
            f"{w.count(s)} {STATUS_STYLE[s.value][1].lower()}" for s in Status if w.count(s)
        )
        fit = "–" if w.fitness_change is None else f"{w.fitness_change:+.0f}"
        hours = f"{w.load.hours_7d:.1f} h · {w.load.load_7d:.0f}" if w.load.available else "–"
        rows.append(
            f"<tr><td>{_e(w.athlete.display_name)}</td><td>{_rating_badge(w.rating)}</td>"
            f"<td>{_e(mix)}</td><td>{_e(hours)}</td>"
            f"<td>{fit}</td><td>{_e('; '.join(w.flags[:3]) or '–')}</td></tr>"
        )
    return (
        '<section><h3>Team</h3><div class="scroll"><table><tr><th>Athlete</th><th>Your rating</th>'
        "<th>Days</th><th>Hours · load</th><th>Fitness</th><th>Worth a look</th></tr>"
        + "".join(rows)
        + "</table></div></section>"
    )


def render(weeks: list[AthleteWeek], start: date, generated: datetime) -> str:
    end = start + timedelta(days=6)
    title = f"Week of {start:%-d %b %Y}"
    body = [
        "<section>",
        f"<h1>Weekly coach report · {start:%-d %b} to {end:%-d %b %Y}</h1>",
        f'<div class="muted">Made {generated:%a %-d %b %Y %H:%M} from the local database. '
        "Advisory only. Contains health data: share it with care.</div>",
        "</section>",
        _overview(weeks),
        *(_athlete_html(w) for w in weeks),
    ]
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{_e(title)}</title><style>{CSS}</style></head><body><main>"
        + "\n".join(body)
        + "</main></body></html>\n"
    )


def build_report(
    db: Database, athletes: list[Athlete], rules: Rules, start: date, generated: datetime
) -> str:
    weeks = [build_week(db, a, rules, start) for a in athletes]
    weeks.sort(key=lambda w: (-len(w.flags), w.athlete.display_name))  # most to look at first
    return render(weeks, week_start(start), generated)


def ensure_weekly_report(
    db: Database,
    athletes: list[Athlete],
    rules: Rules,
    data_dir: Path,
    now: datetime,
) -> Path | None:
    """Write last week's report once: on the first morning run of a new week."""
    if not athletes:
        return None
    start = last_full_week(now.astimezone(athletes[0].tz).date())
    if report_path(data_dir, start).exists():
        return None
    return write_report(db, athletes, rules, start, data_dir, now.astimezone(athletes[0].tz))


def report_path(data_dir: Path, start: date) -> Path:
    return data_dir / "reports" / f"week-{week_start(start):%Y-%m-%d}.html"


def write_report(
    db: Database,
    athletes: list[Athlete],
    rules: Rules,
    start: date,
    data_dir: Path,
    generated: datetime,
) -> Path:
    path = report_path(data_dir, start)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(build_report(db, athletes, rules, start, generated), encoding="utf-8")
    tmp.replace(path)
    return path
