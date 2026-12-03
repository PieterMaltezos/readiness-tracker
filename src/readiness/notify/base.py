"""Notifier interface. A notifier writes only its own daily note."""

from __future__ import annotations

from datetime import date
from typing import Protocol, runtime_checkable

from pydantic import BaseModel


class DailyNote(BaseModel):
    athlete_id: str
    date: date
    status: str
    reasons: list[str]
    rule_version: str


@runtime_checkable
class Notifier(Protocol):
    name: str

    def publish(self, note: DailyNote) -> None:
        """Create or update the single note for (athlete_id, date). Never duplicate."""
        ...
