"""Source interfaces. Implementations are read-only towards external services.

Every record carries athlete_id so data from different athletes never mixes.
"""

from __future__ import annotations

from datetime import date
from enum import StrEnum
from typing import Protocol, runtime_checkable

from pydantic import BaseModel


class Intensity(StrEnum):
    EASY = "easy"
    MODERATE = "moderate"
    HARD = "hard"
    UNKNOWN = "unknown"


class RecoveryDay(BaseModel):
    """One wake-up date of recovery data. Any metric may be missing."""

    athlete_id: str
    date: date
    source: str
    scored: bool
    hrv_rmssd_ms: float | None = None
    resting_hr_bpm: float | None = None
    recovery_score: float | None = None
    sleep_asleep_min: float | None = None
    sleep_need_min: float | None = None  # total need (baseline + debt + strain + naps)
    sleep_need_baseline_min: float | None = None  # baseline need only


class PlannedSession(BaseModel):
    athlete_id: str
    uid: str
    date: date
    title: str
    description: str = ""
    duration_min: float | None = None
    planned_tss: float | None = None
    intensity_est: Intensity = Intensity.UNKNOWN
    tags: list[str] = []  # extra load independent of intensity, e.g. "heat"


class NutritionTarget(BaseModel):
    athlete_id: str
    date: date
    source: str
    carbs_g: float | None = None
    protein_g: float | None = None
    fat_g: float | None = None
    energy_kcal: float | None = None


@runtime_checkable
class RecoverySource(Protocol):
    name: str

    def fetch(self, athlete_id: str, start: date, end: date) -> list[RecoveryDay]: ...


@runtime_checkable
class PlanSource(Protocol):
    name: str

    def fetch(self, athlete_id: str, start: date, end: date) -> list[PlannedSession]: ...


@runtime_checkable
class NutritionSource(Protocol):
    name: str

    def fetch(self, athlete_id: str, start: date, end: date) -> list[NutritionTarget]: ...
