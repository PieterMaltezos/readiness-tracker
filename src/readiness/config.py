"""Settings, per-athlete config and rule thresholds.

Secrets come from the environment (or a local .env); config files hold no secrets.
"""

from __future__ import annotations

import os
from enum import StrEnum
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="READINESS_", env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    data_dir: Path = Path("./data")
    athletes_file: Path = Path("./config/athletes.yaml")
    rules_file: Path = Path("./config/rules.yaml")
    timezone: str = "Europe/Brussels"

    whoop_client_id: SecretStr | None = None
    whoop_client_secret: SecretStr | None = None
    whoop_redirect_uri: str = "http://localhost:8765/callback"
    intervals_api_key: SecretStr | None = None

    # Lactate readings to a tab in a shared Google Sheet, through a Google Cloud
    # service account. The sheet must be shared with the account's email as Editor.
    google_service_account_file: Path | None = None
    lactate_sheet_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{20,100}$")
    lactate_sheet_tab: str = Field(default="Automated_lactate", pattern=r"^[^'!]{1,100}$")
    # Team kit (lactate meters, sensors) is the gear of one athlete in athletes.yaml,
    # e.g. a separate "team" intervals.icu account you coach, or your own.
    team_gear_athlete: str | None = None

    # Morning job: re-check every poll minutes until today's recovery is scored,
    # for at most wait minutes, then publish whatever is known.
    morning_poll_minutes: int = Field(default=10, ge=1, le=60)
    morning_wait_minutes: int = Field(default=120, ge=0, le=360)

    @field_validator("timezone")
    @classmethod
    def _valid_tz(cls, v: str) -> str:
        return _check_tz(v)


class RecoverySourceKind(StrEnum):
    WHOOP = "whoop"
    INTERVALS = "intervals"
    NONE = "none"


class PlanSourceKind(StrEnum):
    TRAININGPEAKS_ICS = "trainingpeaks_ics"
    INTERVALS = "intervals"
    NONE = "none"


class NutritionSourceKind(StrEnum):
    MANUAL = "manual"
    NONE = "none"


class NotifierKind(StrEnum):
    INTERVALS_NOTE = "intervals_note"
    NONE = "none"


class Athlete(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9_]{1,32}$")
    display_name: str
    timezone: str = "Europe/Brussels"
    recovery_source: RecoverySourceKind = RecoverySourceKind.NONE
    plan_source: PlanSourceKind = PlanSourceKind.NONE
    nutrition_source: NutritionSourceKind = NutritionSourceKind.NONE
    notifier: NotifierKind = NotifierKind.NONE
    sleep_need_hours: float = Field(default=8.0, gt=0, le=14)
    # The athlete's intervals.icu id (i123456). Not a secret, but it may also come
    # from READINESS_ATHLETE_<ID>__INTERVALS_ATHLETE_ID.
    intervals_athlete_id: str | None = Field(default=None, pattern=r"^i\d+$")

    @field_validator("timezone")
    @classmethod
    def _valid_tz(cls, v: str) -> str:
        return _check_tz(v)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def secret(self, name: str) -> SecretStr | None:
        """Per-athlete secret from READINESS_ATHLETE_<ID>__<NAME>."""
        value = os.environ.get(f"READINESS_ATHLETE_{self.id.upper()}__{name.upper()}")
        return SecretStr(value) if value else None

    def intervals_id(self) -> str | None:
        if self.intervals_athlete_id:
            return self.intervals_athlete_id
        s = self.secret("intervals_athlete_id")
        return s.get_secret_value() if s else None


class AthletesConfig(BaseModel):
    athletes: list[Athlete]

    @field_validator("athletes")
    @classmethod
    def _unique_ids(cls, v: list[Athlete]) -> list[Athlete]:
        ids = [a.id for a in v]
        if len(ids) != len(set(ids)):
            raise ValueError("athlete ids must be unique")
        return v

    def get(self, athlete_id: str) -> Athlete:
        for a in self.athletes:
            if a.id == athlete_id:
                return a
        raise KeyError(athlete_id)


class HistoryRules(BaseModel):
    min_days: int = Field(ge=1)
    baseline_days: int = Field(ge=7)
    recent_days: int = Field(ge=1)
    min_recent_days: int = Field(ge=1)


class HrvRules(BaseModel):
    caution_z: float
    talk_to_coach_z: float


class RestingHrRules(BaseModel):
    caution_bpm: float
    talk_to_coach_bpm: float


class SleepNeedBasis(StrEnum):
    BASELINE = "baseline"
    TOTAL = "total"


class SleepRules(BaseModel):
    need_basis: SleepNeedBasis = SleepNeedBasis.BASELINE
    last_night_min_ratio: float = Field(gt=0, le=1.5)
    three_night_min_ratio: float = Field(gt=0, le=1.5)
    talk_to_coach_three_night_ratio: float = Field(gt=0, le=1.5)


class StatusRules(BaseModel):
    cautions_to_escalate: int = Field(ge=1)


class RaceRules(BaseModel):
    """Race readiness: form on race morning (fitness minus fatigue, as % of fitness)
    that counts as on track, per race priority. Context only, like training load."""

    form_pct: dict[str, tuple[float, float]] = {
        "A": (5.0, 20.0),
        "B": (-10.0, 20.0),
        "C": (-30.0, 20.0),
    }
    plan_gap_days: int = Field(default=3, ge=0)  # plan must reach this close to the race

    @field_validator("form_pct")
    @classmethod
    def _ranges(cls, v: dict[str, tuple[float, float]]) -> dict[str, tuple[float, float]]:
        if set(v) != {"A", "B", "C"} or any(lo >= hi for lo, hi in v.values()):
            raise ValueError("form_pct needs A, B and C, each as [low, high] with low < high")
        return v


class FatigueRules(BaseModel):
    """Fatigued power: best efforts that start after this much work in a ride (kJ).
    Context only, like the power profile."""

    after_kj: list[int] = [1000, 2000]

    @field_validator("after_kj")
    @classmethod
    def _thresholds(cls, v: list[int]) -> list[int]:
        if not 1 <= len(v) <= 3 or any(k < 100 for k in v) or len(set(v)) != len(v):
            raise ValueError("fatigue.after_kj needs 1 to 3 different values of at least 100 kJ")
        return sorted(v)


class Rules(BaseModel):
    rule_version: str
    history: HistoryRules
    hrv: HrvRules
    resting_hr: RestingHrRules
    sleep: SleepRules
    status: StatusRules
    races: RaceRules = RaceRules()
    fatigue: FatigueRules = FatigueRules()

    @field_validator("hrv")
    @classmethod
    def _hrv_order(cls, v: HrvRules) -> HrvRules:
        if v.talk_to_coach_z >= v.caution_z:
            raise ValueError("hrv.talk_to_coach_z must be below hrv.caution_z")
        return v

    @field_validator("resting_hr")
    @classmethod
    def _rhr_order(cls, v: RestingHrRules) -> RestingHrRules:
        if v.talk_to_coach_bpm <= v.caution_bpm:
            raise ValueError("resting_hr.talk_to_coach_bpm must exceed caution_bpm")
        return v


def _check_tz(v: str) -> str:
    try:
        ZoneInfo(v)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown timezone {v!r}") from exc
    return v


def _load_yaml(path: Path) -> dict:
    with path.open(encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def load_rules(path: Path) -> Rules:
    return Rules.model_validate(_load_yaml(path))


def load_athletes(path: Path) -> AthletesConfig:
    return AthletesConfig.model_validate(_load_yaml(path))
