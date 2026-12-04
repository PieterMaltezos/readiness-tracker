"""The coach's weekly rating per athlete: green, amber or red with a short note.

The coach's judgement, kept next to the automatic daily status and never mixed
into it. One rating per athlete per week (Monday to Sunday); setting it again
replaces it. Stored only in the local database.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from readiness.storage.db import Database

RATINGS = ("green", "amber", "red")
RATING_STYLE = {  # rating: (icon, label, colour from the reference status palette)
    "green": ("🟢", "On track", "#0aac23"),
    "amber": ("🟠", "Watch", "#fbb315"),
    "red": ("🔴", "Concern", "#dc3c3d"),
}
NOTE_MAX = 500


def week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


@dataclass
class CoachRating:
    athlete_id: str
    week_start: date
    rating: str
    note: str | None
    set_at: datetime

    @property
    def icon(self) -> str:
        return RATING_STYLE[self.rating][0]

    @property
    def label(self) -> str:
        return RATING_STYLE[self.rating][1]


def set_rating(
    db: Database, athlete_id: str, week: date, rating: str, note: str | None, now: datetime
) -> CoachRating:
    if rating not in RATINGS:
        raise ValueError(f"rating must be one of {', '.join(RATINGS)}")
    note = (note or "").strip() or None
    if note is not None and len(note) > NOTE_MAX:
        raise ValueError(f"note is longer than {NOTE_MAX} characters")
    r = CoachRating(athlete_id, week_start(week), rating, note, now)
    db.upsert("coach_rating", [r.__dict__])
    return r


def clear_rating(db: Database, athlete_id: str, week: date) -> None:
    db.con.execute(
        "DELETE FROM coach_rating WHERE athlete_id = ? AND week_start = ?",
        [athlete_id, week_start(week)],
    )


def ratings(db: Database, athlete_id: str, start: date, end: date) -> list[CoachRating]:
    """Ratings for the weeks starting between the weeks of start and end, oldest first."""
    return [
        CoachRating(**r)
        for r in db.query(
            "SELECT * FROM coach_rating WHERE athlete_id = ? AND week_start BETWEEN ? AND ? "
            "ORDER BY week_start",
            [athlete_id, week_start(start), week_start(end)],
        )
    ]


def latest(db: Database, athlete_id: str, as_of: date) -> CoachRating | None:
    """This week's rating, or else last week's (so a new week does not start blank)."""
    found = ratings(db, athlete_id, as_of - timedelta(days=7), as_of)
    return found[-1] if found else None
