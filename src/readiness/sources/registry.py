"""Pick the stored data for an athlete according to athletes.yaml."""

from __future__ import annotations

from datetime import date

from readiness.config import Athlete, RecoverySourceKind
from readiness.sources.base import PlannedSession, RecoveryDay
from readiness.sources.intervals import IntervalsRecoverySource
from readiness.sources.trainingpeaks import TrainingPeaksPlanSource
from readiness.sources.whoop import WhoopRecoverySource
from readiness.storage.db import Database


def has_recovery(athlete: Athlete) -> bool:
    return athlete.recovery_source is not RecoverySourceKind.NONE


def recovery_days(db: Database, athlete: Athlete, start: date, end: date) -> list[RecoveryDay]:
    if athlete.recovery_source is RecoverySourceKind.WHOOP:
        return WhoopRecoverySource(db).fetch(athlete.id, start, end)
    if athlete.recovery_source is RecoverySourceKind.INTERVALS:
        return IntervalsRecoverySource(db).fetch(athlete.id, start, end)
    return []


def planned(db: Database, athlete: Athlete, start: date, end: date) -> list[PlannedSession]:
    return TrainingPeaksPlanSource(db).fetch(athlete.id, start, end)
