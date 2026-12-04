"""Equipment for conditions, the incident log and a tyre pressure for today.

Set-ups are kept here, by the coach, per athlete: a name, the condition it is for
(dry, wet, rough or any), tyre widths, bike weight, hookless rims. intervals.icu
has no tyre widths, so they are entered on the dashboard. Incidents (punctures,
crashes, mechanicals) are logged the same way. Both live only in the local database.

Tyre pressure, as a starting point. A set-up can carry the coach's own baseline
(front and rear psi for dry weather on decent tarmac); then that is used instead
of the estimate below, with the same wet, rough and hookless adjustments.
Without one:

- Frank Berto's 15% tyre-drop chart (Bicycling, late 1980s; republished by Bicycle
  Quarterly): the pressure at which a tyre compresses 15% of its height under the
  load on that wheel. Used here through a fit of that chart posted on Bike Forums
  ("15% drop formula: tire pressure as a function of width and load"):
      psi = 600 * L / W^2 + 0.75 * W - 25
  L: load on the wheel in lb, W: measured tyre width in mm; within about 2 psi of
  the chart for 700C tyres. The chart was measured on road tyres: for wide gravel
  tyres it reads high.
- Load: rider + bike + extra (clothing, bottles), split front/rear (40/60 by
  default; rules.yaml).
- Wet: a few psi lower for grip (riders' practice is 2 to 5 psi; 3 by default).
- Rough (gravel, cobbles, cyclocross, from the session's title): a % lower. No
  published figure was found for this: it is the coach's setting (10% by default).
- Hookless rims: capped at 72.5 psi (5 bar), the ETRTO limit for hookless.

Advice only: it is shown next to today's session, nothing is changed anywhere.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from readiness.config import TyreRules
from readiness.sources.base import PlannedSession
from readiness.storage.db import Database

CONDITIONS = ("dry", "wet", "rough", "any")
INCIDENT_KINDS = ("puncture", "crash", "mechanical", "other")
WHERE = ("front", "rear", "both", "–")
LB_PER_KG = 2.20462
PSI_PER_BAR = 14.5038
CHART_WIDTH_MM = (20, 40)  # roughly what the chart covers; outside, a caution is shown
WEIGHT_DAYS = 60  # a rider weight from intervals.icu at most this old

ROUGH = re.compile(
    r"\b(gravel|grind|cobble[sd]?|kassei(en)?|pav[eé]s?|strade|off-?road|cx|cyclo-?cross|"
    r"veldrit|veld|mtb|trail)\b",
    re.IGNORECASE,
)
INDOOR = re.compile(
    r"\b(zwift|indoor|trainer|home ?trainer|rollers?|tacx|wahoo kickr|virtual|binnen)\b",
    re.IGNORECASE,
)


def surface(sessions: list[PlannedSession]) -> str | None:
    """road | rough | indoor for the day's sessions (None: nothing planned). Rough
    wins over road; indoor only when every session is indoor."""
    if not sessions:
        return None
    texts = [f"{s.title} {s.description}" for s in sessions]
    if any(ROUGH.search(t) for t in texts):
        return "rough"
    if all(INDOOR.search(t) for t in texts):
        return "indoor"
    return "road"


@dataclass
class Setup:
    athlete_id: str
    setup_id: int
    name: str
    condition: str = "any"
    tyre_front_mm: float = 28.0
    tyre_rear_mm: float = 28.0
    bike_kg: float = 8.0
    hookless: bool = False
    rider_kg: float | None = None  # overrides the weight from intervals.icu
    notes: str = ""
    # The coach's own pressures for dry weather on decent tarmac. When set, they
    # replace the Berto estimate; wet, rough and the hookless cap still apply.
    baseline_front_psi: float | None = None
    baseline_rear_psi: float | None = None

    @property
    def has_baseline(self) -> bool:
        return self.baseline_front_psi is not None and self.baseline_rear_psi is not None


@dataclass
class Incident:
    athlete_id: str
    incident_id: int
    date: date
    kind: str
    where: str = "–"
    setup: str = ""
    notes: str = ""


@dataclass
class Pressure:
    setup: Setup
    rider_kg: float | None
    system_kg: float | None
    front_psi: float
    rear_psi: float
    notes: list[str] = field(default_factory=list)  # adjustments and cautions
    source: str = "berto"  # berto | baseline

    @property
    def front_bar(self) -> float:
        return self.front_psi / PSI_PER_BAR

    @property
    def rear_bar(self) -> float:
        return self.rear_psi / PSI_PER_BAR

    @property
    def text(self) -> str:
        return (
            f"front {self.front_bar:.1f} bar ({self.front_psi:.0f} psi) · "
            f"rear {self.rear_bar:.1f} bar ({self.rear_psi:.0f} psi)"
        )


def psi_15pct(load_kg: float, width_mm: float) -> float:
    """Berto's 15% tyre drop, through the fit of his chart (see the module doc)."""
    lb = load_kg * LB_PER_KG
    return 600 * lb / width_mm**2 + 0.75 * width_mm - 25


def tyre_pressure(
    setup: Setup, rider_kg: float | None, wet: bool, rough: bool, rules: TyreRules
) -> Pressure:
    """From the set-up's baseline when it has one, else Berto's 15% tyre drop
    (which needs the rider's weight); then the wet and rough adjustments."""
    notes = []
    if setup.has_baseline:
        source, system = "baseline", None
        psi = {"front": setup.baseline_front_psi, "rear": setup.baseline_rear_psi}
    else:
        if rider_kg is None:
            raise ValueError("a rider weight is needed without a baseline")
        source = "berto"
        system = rider_kg + setup.bike_kg + rules.extra_kg
        psi = {
            "front": psi_15pct(system * rules.front_share, setup.tyre_front_mm),
            "rear": psi_15pct(system * (1 - rules.front_share), setup.tyre_rear_mm),
        }
    if rough and rules.rough_pct:
        psi = {k: v * (1 - rules.rough_pct / 100) for k, v in psi.items()}
        notes.append(f"rough surface −{rules.rough_pct:.0f}%")
    if wet and rules.wet_psi:
        psi = {k: v - rules.wet_psi for k, v in psi.items()}
        notes.append(f"wet −{rules.wet_psi:.0f} psi")
    if setup.hookless and max(psi.values()) > rules.hookless_max_psi:
        psi = {k: min(v, rules.hookless_max_psi) for k, v in psi.items()}
        notes.append(f"capped at {rules.hookless_max_psi:.1f} psi for hookless rims")
    if source == "berto":
        if max(setup.tyre_front_mm, setup.tyre_rear_mm) > CHART_WIDTH_MM[1]:
            notes.append("wide tyres: the 15% chart is for road tyres and reads high")
        elif min(setup.tyre_front_mm, setup.tyre_rear_mm) < CHART_WIDTH_MM[0]:
            notes.append("narrow tyres: outside the 15% chart")
    psi = {k: max(v, rules.min_psi) for k, v in psi.items()}
    return Pressure(setup, rider_kg, system, round(psi["front"]), round(psi["rear"]), notes, source)


def choose_setup(setups: list[Setup], wet: bool, rough: bool) -> Setup | None:
    """The set-up for the conditions: rough, then wet, then dry; 'any' as fallback,
    then the first one."""
    if not setups:
        return None
    wanted = ["rough"] * rough + ["wet"] * wet + ["dry", "any"]
    for c in wanted:
        for s in setups:
            if s.condition == c:
                return s
    return setups[0]


# --- database ---------------------------------------------------------------------------


def setups(db: Database, athlete_id: str) -> list[Setup]:
    rows = db.query(
        "SELECT * FROM equipment_setup WHERE athlete_id = ? ORDER BY name", [athlete_id]
    )
    return [
        Setup(
            r["athlete_id"],
            r["setup_id"],
            r["name"],
            r["condition"],
            r["tyre_front_mm"],
            r["tyre_rear_mm"],
            r["bike_kg"],
            bool(r["hookless"]),
            r["rider_kg"],
            r["notes"] or "",
            r["baseline_front_psi"],
            r["baseline_rear_psi"],
        )
        for r in rows
    ]


def _next_id(db: Database, table: str, col: str) -> int:
    return (db.query(f"SELECT max({col}) AS m FROM {table}")[0]["m"] or 0) + 1


def save_setup(db: Database, s: Setup, now: datetime) -> Setup:
    """Insert (setup_id 0) or replace a set-up. Raises ValueError on bad values."""
    if not s.name.strip():
        raise ValueError("Give the set-up a name.")
    if s.condition not in CONDITIONS:
        raise ValueError(f"Condition must be one of {', '.join(CONDITIONS)}.")
    if not (15 <= s.tyre_front_mm <= 80 and 15 <= s.tyre_rear_mm <= 80):
        raise ValueError("Tyre widths must be between 15 and 80 mm.")
    if not 3 <= s.bike_kg <= 25:
        raise ValueError("Bike weight must be between 3 and 25 kg.")
    if s.rider_kg is not None and not 30 <= s.rider_kg <= 150:
        raise ValueError("Rider weight must be between 30 and 150 kg.")
    if (s.baseline_front_psi is None) != (s.baseline_rear_psi is None):
        raise ValueError("Give both baseline pressures, front and rear, or neither.")
    if s.has_baseline and not (
        15 <= s.baseline_front_psi <= 150 and 15 <= s.baseline_rear_psi <= 150
    ):
        raise ValueError("Baseline pressures must be between 15 and 150 psi.")
    if s.setup_id == 0:
        s.setup_id = _next_id(db, "equipment_setup", "setup_id")
    db.upsert(
        "equipment_setup",
        [
            {
                "athlete_id": s.athlete_id,
                "setup_id": s.setup_id,
                "name": s.name.strip()[:60],
                "condition": s.condition,
                "tyre_front_mm": float(s.tyre_front_mm),
                "tyre_rear_mm": float(s.tyre_rear_mm),
                "bike_kg": float(s.bike_kg),
                "hookless": s.hookless,
                "rider_kg": s.rider_kg,
                "notes": s.notes.strip()[:300],
                "baseline_front_psi": s.baseline_front_psi,
                "baseline_rear_psi": s.baseline_rear_psi,
                "updated_at": now,
            }
        ],
    )
    return s


def delete_setup(db: Database, athlete_id: str, setup_id: int) -> None:
    db.con.execute(
        "DELETE FROM equipment_setup WHERE athlete_id = ? AND setup_id = ?",
        [athlete_id, setup_id],
    )


def incidents(db: Database, athlete_id: str | None, since: date) -> list[Incident]:
    rows = db.query(
        "SELECT * FROM equipment_incident WHERE date >= ? AND (? IS NULL OR athlete_id = ?) "
        "ORDER BY date DESC, incident_id DESC",
        [since, athlete_id, athlete_id],
    )
    return [
        Incident(
            r["athlete_id"],
            r["incident_id"],
            r["date"],
            r["kind"],
            r["where_on_bike"] or "–",
            r["setup"] or "",
            r["notes"] or "",
        )
        for r in rows
    ]


def add_incident(db: Database, i: Incident, today: date, now: datetime) -> Incident:
    if i.kind not in INCIDENT_KINDS:
        raise ValueError(f"Kind must be one of {', '.join(INCIDENT_KINDS)}.")
    if i.where not in WHERE:
        raise ValueError(f"Where must be one of {', '.join(WHERE)}.")
    if i.date > today:
        raise ValueError("An incident cannot be in the future.")
    i.incident_id = _next_id(db, "equipment_incident", "incident_id")
    db.upsert(
        "equipment_incident",
        [
            {
                "athlete_id": i.athlete_id,
                "incident_id": i.incident_id,
                "date": i.date,
                "kind": i.kind,
                "where_on_bike": i.where,
                "setup": i.setup[:60],
                "notes": i.notes.strip()[:300],
                "created_at": now,
            }
        ],
    )
    return i


def delete_incident(db: Database, incident_id: int) -> None:
    db.con.execute("DELETE FROM equipment_incident WHERE incident_id = ?", [incident_id])


def rider_weight(db: Database, athlete_id: str, as_of: date) -> float | None:
    """The latest weight in intervals.icu wellness, at most WEIGHT_DAYS old; else the
    weight on the latest power model."""
    rows = db.query(
        "SELECT weight_kg FROM intervals_wellness WHERE athlete_id = ? AND weight_kg > 0 "
        "AND date BETWEEN ? AND ? ORDER BY date DESC LIMIT 1",
        [athlete_id, as_of - timedelta(days=WEIGHT_DAYS), as_of],
    )
    if rows:
        return rows[0]["weight_kg"]
    rows = db.query(
        "SELECT weight_kg FROM intervals_power_model WHERE athlete_id = ? AND weight_kg > 0 "
        "AND as_of <= ? ORDER BY as_of DESC LIMIT 1",
        [athlete_id, as_of],
    )
    return rows[0]["weight_kg"] if rows else None


@dataclass
class TodayTyres:
    surface: str | None  # road | rough | indoor | None (nothing planned)
    wet: bool
    pressure: Pressure | None = None
    reason: str | None = None  # why there is no pressure


def today_tyres(
    db: Database,
    athlete_id: str,
    sessions: list[PlannedSession],
    wet: bool,
    as_of: date,
    rules: TyreRules,
) -> TodayTyres:
    surf = surface(sessions)
    out = TodayTyres(surf, wet)
    if surf is None:
        out.reason = "nothing planned"
        return out
    if surf == "indoor":
        out.reason = "indoor session"
        return out
    rough = surf == "rough"
    setup = choose_setup(setups(db, athlete_id), wet, rough)
    if setup is None:
        out.reason = "no set-up yet: add one under Equipment below"
        return out
    rider = setup.rider_kg or rider_weight(db, athlete_id, as_of)
    if rider is None and not setup.has_baseline:
        out.reason = f"no rider weight: none in intervals.icu, and none on set-up '{setup.name}'"
        return out
    out.pressure = tyre_pressure(setup, rider, wet, rough, rules)
    return out
