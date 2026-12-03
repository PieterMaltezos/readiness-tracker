"""Readiness status from baselines and rules.yaml. Advisory only.

Statuses: go, caution, talk to coach, insufficient data. Every status carries the
reasons behind it, including the checks that were fine.
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum

from readiness.config import Rules, SleepNeedBasis
from readiness.model.baselines import compare, history_days, sleep_summary
from readiness.sources.base import RecoveryDay


class Status(StrEnum):
    GO = "go"
    CAUTION = "caution"
    TALK_TO_COACH = "talk to coach"
    INSUFFICIENT = "insufficient data"


class Level(StrEnum):
    OK = "ok"
    CAUTION = "caution"
    TALK = "talk"
    INFO = "info"  # shown, never affects status


@dataclass(frozen=True)
class Reason:
    check: str
    level: Level
    text: str


@dataclass
class Readiness:
    athlete_id: str
    date: date
    status: Status
    reasons: list[Reason]
    rule_version: str
    metrics: dict = field(default_factory=dict)

    def reason_texts(self, include_ok: bool = True) -> list[str]:
        return [r.text for r in self.reasons if include_ok or r.level is not Level.OK]

    def to_row(self) -> dict:
        return {
            "athlete_id": self.athlete_id,
            "date": self.date,
            "status": self.status.value,
            "reasons": [f"{r.level.value}: {r.text}" for r in self.reasons],
            "metrics": json.dumps(self.metrics),
            "rule_version": self.rule_version,
        }


def _fmt_min(m: float) -> str:
    return f"{int(m // 60)}h{int(round(m % 60)):02d}"


def evaluate(
    athlete_id: str,
    as_of: date,
    days: Sequence[RecoveryDay],
    rules: Rules,
    sleep_need_hours: float = 8.0,
    has_recovery_source: bool = True,
) -> Readiness:
    h = rules.history
    reasons: list[Reason] = []
    metrics: dict = {}

    def result(status: Status) -> Readiness:
        return Readiness(athlete_id, as_of, status, reasons, rules.rule_version, metrics)

    # --- gates: insufficient data -------------------------------------------------
    if not has_recovery_source:
        reasons.append(Reason("source", Level.INFO, "No recovery source configured"))
        return result(Status.INSUFFICIENT)

    today = next((d for d in days if d.date == as_of), None)
    if today is None:
        reasons.append(Reason("today", Level.INFO, "No recovery recorded for today"))
        return result(Status.INSUFFICIENT)
    if not today.scored:
        reasons.append(Reason("today", Level.INFO, "Today's recovery is not scored yet"))
        return result(Status.INSUFFICIENT)

    n_hist = history_days(days, as_of, h)
    metrics["history_days"] = n_hist
    if n_hist < h.min_days:
        reasons.append(
            Reason("history", Level.INFO, f"Only {n_hist} days of history; {h.min_days} needed")
        )
        return result(Status.INSUFFICIENT)

    hrv = compare(days, as_of, h, "hrv_rmssd_ms", log=True)
    rhr = compare(days, as_of, h, "resting_hr_bpm")
    if hrv is None or rhr is None:
        reasons.append(
            Reason(
                "history",
                Level.INFO,
                f"Too few scored days in the last {h.recent_days} days or in the baseline",
            )
        )
        return result(Status.INSUFFICIENT)

    # --- HRV ---------------------------------------------------------------------------
    z = hrv.z
    metrics["hrv"] = {
        "recent_ms": round(math.exp(hrv.recent_mean), 1),
        "baseline_ms": round(math.exp(hrv.baseline_mean), 1),
        "z": None if z is None else round(z, 2),
        "recent_n": hrv.recent_n,
        "baseline_n": hrv.baseline_n,
    }
    hrv_text = (
        f"HRV {h.recent_days}-day mean {metrics['hrv']['recent_ms']} ms vs baseline "
        f"{metrics['hrv']['baseline_ms']} ms"
    )
    if z is None:
        reasons.append(Reason("hrv", Level.INFO, f"{hrv_text} (baseline has no spread)"))
    elif z <= rules.hrv.talk_to_coach_z:
        reasons.append(Reason("hrv", Level.TALK, f"{hrv_text}: well below normal (z {z:.1f})"))
    elif z <= rules.hrv.caution_z:
        reasons.append(Reason("hrv", Level.CAUTION, f"{hrv_text}: below normal (z {z:.1f})"))
    else:
        reasons.append(Reason("hrv", Level.OK, f"{hrv_text}: normal (z {z:+.1f})"))

    # --- resting HR -------------------------------------------------------------------
    d = rhr.delta
    metrics["resting_hr"] = {
        "recent_bpm": round(rhr.recent_mean, 1),
        "baseline_bpm": round(rhr.baseline_mean, 1),
        "delta_bpm": round(d, 1),
    }
    rhr_text = (
        f"Resting HR {h.recent_days}-day mean {rhr.recent_mean:.0f} bpm vs baseline "
        f"{rhr.baseline_mean:.0f} bpm"
    )
    if d >= rules.resting_hr.talk_to_coach_bpm:
        reasons.append(Reason("resting_hr", Level.TALK, f"{rhr_text}: {d:+.1f} bpm, well up"))
    elif d >= rules.resting_hr.caution_bpm:
        reasons.append(Reason("resting_hr", Level.CAUTION, f"{rhr_text}: {d:+.1f} bpm, up"))
    else:
        reasons.append(Reason("resting_hr", Level.OK, f"{rhr_text}: {d:+.1f} bpm, normal"))

    # --- sleep --------------------------------------------------------------------------
    sl = sleep_summary(
        days,
        as_of,
        sleep_need_hours * 60,
        use_baseline_need=rules.sleep.need_basis is SleepNeedBasis.BASELINE,
    )
    metrics["sleep"] = {
        "last_night_ratio": None if sl.last_night_ratio is None else round(sl.last_night_ratio, 2),
        "three_night_ratio": None
        if sl.three_night_ratio is None
        else round(sl.three_night_ratio, 2),
    }
    sr = rules.sleep
    if sl.last_night_ratio is None:
        reasons.append(Reason("sleep_last", Level.INFO, "No sleep data for last night"))
    else:
        text = (
            f"Slept {_fmt_min(sl.last_night_asleep_min)} of "
            f"{_fmt_min(sl.last_night_need_min)} needed ({sl.last_night_ratio:.0%})"
        )
        level = Level.CAUTION if sl.last_night_ratio < sr.last_night_min_ratio else Level.OK
        reasons.append(Reason("sleep_last", level, text))
    if sl.three_night_ratio is None:
        reasons.append(
            Reason(
                "sleep_3n", Level.INFO, f"Only {sl.nights_available} of the last 3 nights recorded"
            )
        )
    else:
        text = f"Last 3 nights: {sl.three_night_ratio:.0%} of sleep need"
        if sl.three_night_ratio < sr.talk_to_coach_three_night_ratio:
            level = Level.TALK
        elif sl.three_night_ratio < sr.three_night_min_ratio:
            level = Level.CAUTION
        else:
            level = Level.OK
        reasons.append(Reason("sleep_3n", level, text))

    # --- combine -----------------------------------------------------------------------
    levels = [r.level for r in reasons]
    cautions = levels.count(Level.CAUTION)
    if Level.TALK in levels:
        status = Status.TALK_TO_COACH
    elif cautions >= rules.status.cautions_to_escalate:
        status = Status.TALK_TO_COACH
        reasons.append(Reason("combined", Level.INFO, f"{cautions} caution signals together"))
    elif cautions:
        status = Status.CAUTION
    else:
        status = Status.GO
    # Flags first, then fine checks, then notes
    order = {Level.TALK: 0, Level.CAUTION: 1, Level.OK: 2, Level.INFO: 3}
    reasons.sort(key=lambda r: order[r.level])
    return result(status)
