"""Generate synthetic test fixtures. Deterministic: same seed gives identical files.

    uv run python scripts/make_fixtures.py

All data is invented. WHOOP payload shapes follow the v2 API as documented at
https://developer.whoop.com/api/ and are re-verified against the docs in Phase 1.
"""

from __future__ import annotations

import csv
import json
import math
import random
import uuid
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from icalendar import Calendar, Event

ROOT = Path(__file__).resolve().parents[1] / "tests" / "fixtures"
TZ = ZoneInfo("Europe/Brussels")
SEED = 20261203
START = date(2026, 9, 1)
END = date(2026, 11, 30)  # inclusive; crosses the 25 Oct DST change
PAGE_SIZE = 25

# Edge cases, by wake-up date
MISSING_DAY = date(2026, 10, 3)  # no sleep, no recovery (strap off)
PENDING_DAY = date(2026, 11, 30)  # recovery not yet scored this morning
UNSCORABLE_DAY = date(2026, 10, 17)  # recovery exists but cannot be scored
NAP_DAY = date(2026, 10, 10)  # afternoon nap besides the main sleep
STRESS_DAYS = {date(2026, 11, 24) + timedelta(days=i) for i in range(5)}  # low HRV block


def _uuid(rng: random.Random) -> str:
    return str(uuid.UUID(int=rng.getrandbits(128), version=4))


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _offset(dt: datetime) -> str:
    off = dt.utcoffset() or timedelta(0)
    mins = int(off.total_seconds() // 60)
    return f"{'+' if mins >= 0 else '-'}{abs(mins) // 60:02d}:{abs(mins) % 60:02d}"


def _paginate(records: list[dict], name: str) -> None:
    out = ROOT / "whoop"
    pages = [records[i : i + PAGE_SIZE] for i in range(0, len(records), PAGE_SIZE)]
    for i, page in enumerate(pages):
        nxt = f"{name}-page-{i + 1}" if i + 1 < len(pages) else None
        body = {"records": page, "next_token": nxt}
        (out / f"{name}_page_{i}.json").write_text(json.dumps(body, indent=2) + "\n")


def make_whoop(rng: random.Random) -> list[dict]:
    """Return per-day truth rows too, so tests can compare parsed output."""
    sleeps, recoveries, cycles, truth = [], [], [], []
    user_id = 10001
    cycle_id = 500000
    d = START
    while d <= END:
        cycle_id += 1
        if d == MISSING_DAY:
            d += timedelta(days=1)
            continue
        day_idx = (d - START).days
        bed = datetime.combine(d - timedelta(days=1), time(22, 45), TZ) + timedelta(
            minutes=rng.randint(-40, 40)
        )
        asleep_min = rng.gauss(445, 30) - (60 if d in STRESS_DAYS else 0)
        awake_min = rng.uniform(15, 45)
        wake = bed + timedelta(minutes=asleep_min + awake_min)

        base_hrv = 62 + 4 * math.sin(day_idx / 9)
        hrv = rng.gauss(base_hrv, 5) * (0.65 if d in STRESS_DAYS else 1.0)
        rhr = rng.gauss(48, 1.5) + (5 if d in STRESS_DAYS else 0)
        need_min = rng.gauss(470, 15)

        sleep_id = _uuid(rng)
        light = asleep_min * 0.52
        sws = asleep_min * 0.22
        rem = asleep_min - light - sws
        sleeps.append(
            {
                "id": sleep_id,
                "cycle_id": cycle_id,
                "user_id": user_id,
                "created_at": _iso(wake + timedelta(minutes=5)),
                "updated_at": _iso(wake + timedelta(minutes=20)),
                "start": _iso(bed),
                "end": _iso(wake),
                "timezone_offset": _offset(wake),
                "nap": False,
                "score_state": "SCORED",
                "score": {
                    "stage_summary": {
                        "total_in_bed_time_milli": int((asleep_min + awake_min) * 60000),
                        "total_awake_time_milli": int(awake_min * 60000),
                        "total_no_data_time_milli": 0,
                        "total_light_sleep_time_milli": int(light * 60000),
                        "total_slow_wave_sleep_time_milli": int(sws * 60000),
                        "total_rem_sleep_time_milli": int(rem * 60000),
                        "sleep_cycle_count": rng.randint(3, 6),
                        "disturbance_count": rng.randint(5, 18),
                    },
                    "sleep_needed": {
                        "baseline_milli": int(450 * 60000),
                        "need_from_sleep_debt_milli": int((need_min - 450) * 60000),
                        "need_from_recent_strain_milli": 0,
                        "need_from_recent_nap_milli": 0,
                    },
                    "respiratory_rate": round(rng.gauss(14.5, 0.4), 2),
                    "sleep_performance_percentage": round(min(100, 100 * asleep_min / need_min)),
                    "sleep_consistency_percentage": rng.randint(70, 95),
                    "sleep_efficiency_percentage": round(
                        100 * asleep_min / (asleep_min + awake_min), 1
                    ),
                },
            }
        )

        rec = {
            "cycle_id": cycle_id,
            "sleep_id": sleep_id,
            "user_id": user_id,
            "created_at": _iso(wake + timedelta(minutes=10)),
            "updated_at": _iso(wake + timedelta(minutes=25)),
        }
        if d == PENDING_DAY:
            rec["score_state"] = "PENDING_SCORE"
        elif d == UNSCORABLE_DAY:
            rec["score_state"] = "UNSCORABLE"
        else:
            rec["score_state"] = "SCORED"
            rec["score"] = {
                "user_calibrating": day_idx < 4,
                "recovery_score": float(max(1, min(99, round(50 + (hrv - 62) * 2.2)))),
                "resting_heart_rate": round(rhr, 1),
                "hrv_rmssd_milli": round(hrv, 3),
                "spo2_percentage": round(rng.uniform(94, 98), 2),
                "skin_temp_celsius": round(rng.gauss(33.6, 0.2), 2),
            }
        recoveries.append(rec)

        cycle_end = wake + timedelta(hours=24)
        cycles.append(
            {
                "id": cycle_id,
                "user_id": user_id,
                "created_at": _iso(wake),
                "updated_at": _iso(wake + timedelta(minutes=30)),
                "start": _iso(bed),
                "end": None if d == END else _iso(cycle_end),
                "timezone_offset": _offset(wake),
                "score_state": "PENDING_SCORE" if d == END else "SCORED",
                **(
                    {}
                    if d == END
                    else {
                        "score": {
                            "strain": round(rng.uniform(6, 18), 2),
                            "kilojoule": round(rng.uniform(8000, 16000), 1),
                            "average_heart_rate": rng.randint(60, 75),
                            "max_heart_rate": rng.randint(140, 185),
                        }
                    }
                ),
            }
        )

        if d == NAP_DAY:
            nap_start = datetime.combine(d, time(14, 0), TZ)
            sleeps.append(
                {
                    "id": _uuid(rng),
                    "cycle_id": cycle_id,
                    "user_id": user_id,
                    "created_at": _iso(nap_start + timedelta(minutes=40)),
                    "updated_at": _iso(nap_start + timedelta(minutes=50)),
                    "start": _iso(nap_start),
                    "end": _iso(nap_start + timedelta(minutes=30)),
                    "timezone_offset": _offset(nap_start),
                    "nap": True,
                    "score_state": "SCORED",
                    "score": None,
                }
            )

        truth.append(
            {
                "wake_date": d.isoformat(),
                "sleep_end_utc": _iso(wake),
                "asleep_min": round(asleep_min, 1),
                "recovery_state": rec["score_state"],
            }
        )
        d += timedelta(days=1)

    # API returns newest first
    for name, records in (("sleep", sleeps), ("recovery", recoveries), ("cycle", cycles)):
        records.sort(key=lambda r: r["created_at"], reverse=True)
        _paginate(records, name)
    (ROOT / "whoop" / "expected_days.json").write_text(json.dumps(truth, indent=2) + "\n")
    return truth


SPORTS = [("cycling", 1), ("running", 0), ("weightlifting", 45)]


def make_workouts(rng: random.Random) -> None:
    records = []
    d = START
    while d <= END:
        if d.weekday() in (1, 3, 5, 6) and d != MISSING_DAY:
            sport, sport_id = SPORTS[0] if d.weekday() in (3, 5, 6) else rng.choice(SPORTS)
            start = datetime.combine(d, time(17, 30), TZ) + timedelta(minutes=rng.randint(-60, 60))
            dur = rng.randint(40, 180)
            end = start + timedelta(minutes=dur)
            pending = d == date(2026, 11, 29)  # last training day: not yet scored
            zones = [rng.random() for _ in range(6)]
            total = sum(zones)
            rec = {
                "id": _uuid(rng),
                "v1_id": None,
                "user_id": 10001,
                "created_at": _iso(end + timedelta(minutes=3)),
                "updated_at": _iso(end + timedelta(minutes=15)),
                "start": _iso(start),
                "end": _iso(end),
                "timezone_offset": _offset(start),
                "sport_name": sport,
                "sport_id": sport_id,
                "score_state": "PENDING_SCORE" if pending else "SCORED",
            }
            if not pending:
                rec["score"] = {
                    "strain": round(rng.uniform(5, 19), 2),
                    "average_heart_rate": rng.randint(110, 155),
                    "max_heart_rate": rng.randint(150, 190),
                    "kilojoule": round(dur * rng.uniform(40, 70), 1),
                    "percent_recorded": 100.0,
                    "distance_meter": round(dur * rng.uniform(400, 550), 1)
                    if sport == "cycling"
                    else None,
                    "altitude_gain_meter": None,
                    "altitude_change_meter": None,
                    "zone_durations": {
                        f"zone_{n}_milli": int(dur * 60000 * z / total)
                        for n, z in zip(
                            ("zero", "one", "two", "three", "four", "five"), zones, strict=True
                        )
                    },
                }
            records.append(rec)
        d += timedelta(days=1)
    records.sort(key=lambda r: r["created_at"], reverse=True)
    _paginate(records, "workout")


# --- TrainingPeaks-style .ics feed ------------------------------------------------

WORKOUTS = [
    ("Bike: Endurance Z2", "Steady Z2, 65-75% FTP. Keep cadence 85-95.", 120),
    ("Bike: Recovery Spin", "Very easy spin, Z1 only.", 45),
    ("Bike: VO2max 5x4min", "5x4min @ 115-120% FTP, 4min easy between. Warm up 20min.", 90),
    ("Bike: Sweet Spot 3x15", "3x15min @ 88-93% FTP, 5min recovery.", 100),
    ("Run: Easy", "Conversational pace.", 40),
    ("Strength", "Gym session: squats, deadlifts, core.", 60),
    ("Bike: Threshold 2x20", "2x20min @ 95-100% FTP.", 105),
    ("Workout", "", None),  # unclear: should map to unknown
    ("Bike", "See notes from coach", 75),  # unclear
    ("Day Off", "Rest day.", None),
]


def _feed(as_of: date, events: list[tuple[str, date, int]]) -> bytes:
    cal = Calendar()
    cal.add("prodid", "-//Synthetic Fixture//Training Feed//EN")
    cal.add("version", "2.0")
    cal.add("x-wr-calname", "Synthetic Training Calendar")
    for uid, day, w in events:
        title, desc, dur = WORKOUTS[w]
        ev = Event()
        ev.add("uid", uid)
        ev.add("dtstamp", datetime.combine(as_of, time(4, 0), UTC))
        ev.add("dtstart", day)
        ev.add("dtend", day + timedelta(days=1))
        ev.add("summary", title)
        body = desc
        if dur:
            body = f"{desc}\nPlanned Time: {dur // 60}:{dur % 60:02d}:00".strip()
        if body:
            ev.add("description", body)
        cal.add_component(ev)
    return cal.to_ical()


def make_trainingpeaks(rng: random.Random) -> None:
    out = ROOT / "trainingpeaks"
    as_of_1 = date(2026, 11, 30)
    window = [as_of_1 + timedelta(days=i) for i in range(-5, 15)]  # 5 back, 14 ahead
    events = [
        (f"tp-fixture-{i:03d}@synthetic.invalid", day, (i * 3 + rng.randint(0, 2)) % len(WORKOUTS))
        for i, day in enumerate(window)
    ]
    (out / "feed_2026-11-30.ics").write_bytes(_feed(as_of_1, events))

    # Next day's snapshot: window slides by one, one session moved, one removed,
    # one added. The first event drops out of the window (not a removal).
    as_of_2 = date(2026, 12, 1)
    ev2 = [e for e in events if e[1] >= as_of_2 - timedelta(days=5)]
    moved_uid = events[8][0]
    removed_uid = events[10][0]
    ev2 = [(u, d + timedelta(days=2) if u == moved_uid else d, w) for u, d, w in ev2]
    ev2 = [e for e in ev2 if e[0] != removed_uid]
    ev2.append(("tp-fixture-100@synthetic.invalid", as_of_2 + timedelta(days=14), 2))
    (out / "feed_2026-12-01.ics").write_bytes(_feed(as_of_2, ev2))
    (out / "expected_changes.json").write_text(
        json.dumps(
            {
                "moved": [moved_uid],
                "removed": [removed_uid],
                "added": ["tp-fixture-100@synthetic.invalid"],
                "left_window": [events[0][0]],
            },
            indent=2,
        )
        + "\n"
    )


def make_nutrition(rng: random.Random) -> None:
    rows = []
    d = date(2026, 11, 24)
    while d <= date(2026, 12, 7):
        if d.weekday() == 4:  # Fridays left blank: no target entered
            rows.append(
                {
                    "date": d.isoformat(),
                    "carbs_g": "",
                    "protein_g": "",
                    "fat_g": "",
                    "energy_kcal": "",
                }
            )
        else:
            carbs = rng.choice([250, 350, 450, 550])
            protein, fat = 140, 80
            rows.append(
                {
                    "date": d.isoformat(),
                    "carbs_g": carbs,
                    "protein_g": protein,
                    "fat_g": fat,
                    "energy_kcal": 4 * carbs + 4 * protein + 9 * fat,
                }
            )
        d += timedelta(days=1)
    with (ROOT / "nutrition" / "targets.csv").open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


# --- intervals.icu (coached athletes) ------------------------------------------------

ICU_ATHLETES = [
    # id, name, first day of data, profile
    ("i900001", "Rider A", START, "steady"),
    ("i900002", "Rider B", START, "overreached"),
    ("i900003", "Rider C", date(2026, 11, 15), "new"),
]
ICU_PENDING_DAY = END  # Rider A's watch has not synced HRV yet on the last morning
ICU_OVERREACH = {date(2026, 11, 25) + timedelta(days=i) for i in range(5)}
ICU_PLAN = [  # (day offset from 2026-11-24, name, description, minutes, load, IF, category)
    (0, "Endurance", "- 2h Z2", 120, 85, 68, "WORKOUT"),
    (1, "VO2 max 5x4'", "- 15m Z2\n- 5x 4m 115% 4m 55%\n- 10m Z1", 75, 90, 88, "WORKOUT"),
    (2, "Recovery spin", "- 45m Z1", 45, 25, 55, "WORKOUT"),
    (3, "Sweet spot 3x15'", "- 3x 15m 90% 5m 60%", 90, 95, 85, "WORKOUT"),
    (4, "Run", "", 40, 35, None, "WORKOUT"),
    (5, "Long ride", "- 4h Z2", 240, 180, 70, "WORKOUT"),
    (6, "Rest", "", None, None, None, "WORKOUT"),
    (7, "Threshold 2x20'", "- 2x 20m 98% 10m 55%", 100, 110, 89, "WORKOUT"),
    (8, "Heat session", "- 60m Z2 indoors, no fan", 60, 45, 65, "WORKOUT"),
    (9, "Endurance", "- 2h30m Z2", 150, 100, 68, "WORKOUT"),
    (10, "Strength", "", 45, 20, None, "WORKOUT"),
    (11, "Openers", "- 45m Z2\n- 3x 1m 120%", 60, 50, 75, "WORKOUT"),
    (12, "Club race", "", 150, 200, None, "RACE_B"),
    (14, "Week focus: base", "", None, None, None, "WORKOUT"),  # for_week, ignored
    (16, "Endurance", "- 3h Z2", 180, 130, 68, "WORKOUT"),
]


ICU_HEALTH = {  # (category, first day, last day inclusive)
    "i900002": [("SICK", date(2026, 10, 12), date(2026, 10, 16))],
    "i900003": [("INJURED", date(2026, 11, 27), date(2026, 12, 5))],  # active on FIXTURE_AS_OF
}
ICU_WEIGHT = {"i900001": 68.0, "i900002": 74.0, "i900003": 61.0}


def make_intervals(rng: random.Random) -> None:
    # Phase 8 fields come from their own generator so earlier values stay identical.
    rng8 = random.Random(SEED + 5)
    out = ROOT / "intervals"
    profiles = []
    eid = 70000
    for aid, name, first, kind in ICU_ATHLETES:
        messages = []
        profiles.append({"id": aid, "name": name, "timezone": "Europe/Brussels"})
        hrv0, rhr0 = rng.uniform(55, 90), rng.uniform(44, 54)
        ctl = atl = 35.0 if kind != "new" else 20.0
        wellness, acts = [], []
        d = first - timedelta(days=1)
        while d < END:
            d += timedelta(days=1)
            # yesterday's training drives today's fitness and fatigue
            rest = d.weekday() == 0 or rng.random() < 0.1
            minutes = (
                0 if rest else rng.choice([45, 60, 90, 120, 150, 240 if d.weekday() == 5 else 90])
            )
            load = round(minutes * rng.uniform(0.6, 0.95))
            if kind == "overreached" and d >= date(2026, 11, 14):
                minutes, load = minutes + 60, round((minutes + 60) * 1.0)
            if minutes and d < END:
                ride = minutes > 45
                tired = kind == "overreached" and d in ICU_OVERREACH
                kj = round(minutes * 60 * rng8.uniform(150, 210)) if ride else None
                acts.append(
                    {
                        "id": f"a{eid}",
                        "start_date_local": f"{d}T09:00:00",
                        "type": "Ride" if ride else "Run",
                        "name": "Endurance ride" if ride else "Easy run",
                        "moving_time": minutes * 60,
                        "icu_training_load": load,
                        "paired_event_id": None,
                        "icu_joules": kj,
                        "calories": round((kj or minutes * 60 * 160) / 1000 * 1.05),
                        "carbs_used": round(minutes * rng8.uniform(0.9, 1.3)) if ride else None,
                        "carbs_ingested": round(minutes / 60 * rng8.uniform(50, 80))
                        if ride and kind == "steady"
                        else None,
                        "feel": rng8.choice([4, 5]) if tired else rng8.choice([2, 2, 3, 3, 3]),
                        "icu_rpe": rng8.randint(8, 9) if tired else rng8.randint(3, 6),
                    }
                )
                if tired and d >= date(2026, 11, 27):
                    messages.append(
                        {
                            "id": eid * 10,
                            "athlete_id": aid,
                            "name": name,
                            "created": f"{d}T12:30:00Z",
                            "type": "TEXT",
                            "content": "Legs empty again, could not hold the power.",
                            "activity_id": f"a{eid}",
                        }
                    )
                    messages.append(
                        {
                            "id": eid * 10 + 1,
                            "athlete_id": "i999",
                            "name": "Coach",
                            "created": f"{d}T18:00:00Z",
                            "type": "TEXT",
                            "content": "Noted. Keep tomorrow easy, we talk tonight.",
                            "activity_id": f"a{eid}",
                        }
                    )
                eid += 1
            ctl += (load - ctl) / 42
            atl += (load - atl) / 7
            hrv = hrv0 * math.exp(rng.gauss(0, 0.07))
            rhr = rhr0 + rng.gauss(0, 1.2)
            sleep = rng.gauss(7.6, 0.45) * 3600
            if kind == "overreached" and d in ICU_OVERREACH:
                hrv *= 0.68
                rhr += 6
                sleep -= 1.6 * 3600
            rec = {
                "id": d.isoformat(),
                "ctl": round(ctl, 2),
                "atl": round(atl, 2),
                "rampRate": round(rng.uniform(-1, 5), 2),
                "hrv": round(hrv, 2),
                "restingHR": round(rhr),
                "sleepSecs": round(sleep),
                "sleepScore": round(rng.uniform(65, 95)),
                "readiness": round(rng.uniform(40, 95)),
                "updated": f"{d}T07:{rng.randint(0, 59):02d}:00Z",
            }
            # nutrition log: Rider A most days, Rider B some days, Rider C never
            logs = {"steady": 0.85, "overreached": 0.5, "new": 0.0}[kind]
            if d < END and rng8.random() < logs:
                weight = ICU_WEIGHT[aid]
                gkg = (
                    rng8.uniform(3.0, 4.0)
                    if kind == "overreached" and d in ICU_OVERREACH
                    else rng8.uniform(5.5, 8.0)
                )
                carbs = round(gkg * weight)
                protein = round(rng8.uniform(1.6, 2.0) * weight)
                fat = round(rng8.uniform(60, 90))
                rec.update(
                    kcalConsumed=4 * carbs + 4 * protein + 9 * fat,
                    carbohydrates=carbs,
                    protein=protein,
                    fatTotal=fat,
                )
            if d.weekday() == 0 and kind != "new":
                rec["weight"] = round(ICU_WEIGHT[aid] + rng8.uniform(-0.6, 0.6), 1)
            if kind == "overreached" and d in {date(2026, 11, 28), date(2026, 11, 29)}:
                rec["comments"] = "Slept badly, legs heavy. Work stress this week."
            if kind == "steady" and d == ICU_PENDING_DAY:
                for k in ("hrv", "restingHR", "sleepSecs", "sleepScore", "readiness"):
                    del rec[k]
            if kind == "steady" and d == MISSING_DAY:
                continue
            wellness.append(rec)
        events = []
        for off, title, desc, mins, load, pct, cat in ICU_PLAN:
            day = date(2026, 11, 24) + timedelta(days=off)
            ev = {
                "id": eid,
                "start_date_local": f"{day}T00:00:00",
                "category": cat,
                "type": "Run"
                if title == "Run"
                else ("WeightTraining" if title == "Strength" else "Ride"),
                "name": title,
                "description": desc,
                "moving_time": None if mins is None else mins * 60,
                "icu_training_load": load,
                "icu_intensity": pct,
            }
            if title.startswith("Week focus"):
                ev["for_week"] = True
            events.append(ev)
            eid += 1
        health = []
        for cat, lo, hi in ICU_HEALTH.get(aid, []):
            health.append(
                {
                    "id": eid,
                    "category": cat,
                    "start_date_local": f"{lo}T00:00:00",
                    "end_date_local": f"{hi + timedelta(days=1)}T00:00:00",  # exclusive
                    "name": "Flu" if cat == "SICK" else "Knee pain",
                    "description": "Fever, 3 days off" if cat == "SICK" else "Patellar tendon",
                }
            )
            eid += 1
        for kind_name, data in (
            ("wellness", wellness),
            ("activities", acts),
            ("events", events),
            ("health", health),
            ("messages", messages),
        ):
            (out / f"{kind_name}_{aid}.json").write_text(json.dumps(data, indent=1) + "\n")
    (out / "profiles.json").write_text(json.dumps(profiles, indent=1) + "\n")


POWER_AS_OF = date(2026, 11, 29)  # the dashboard's fixture day
POWER_SECS = [1, 2, 3, 5, 10, 15, 20, 30, 45, 60, 90, 120, 180, 240, 300, 420, 600, 900]
POWER_SECS += [1200, 1800, 2700, 3600, 5400, 7200]
POWER_RIDERS = {  # id: (weight kg, {period: (CP W, W' J, Pmax W)}); Rider C has no power meter
    "i900001": (
        70.0,
        {
            "recent": (296, 19000, 1050),
            "previous": (288, 19500, 1040),
            "season": (300, 20000, 1100),
        },
    ),
    "i900002": (
        64.0,
        {"recent": (268, 16500, 960), "previous": (282, 17500, 990), "season": (290, 18000, 1000)},
    ),
}


def _morton(t: int, cp: float, wp: float, pmax: float) -> float:
    return cp + wp / (t + wp / (pmax - cp))


def make_power(rng: random.Random) -> None:
    """Synthetic /power-curves responses for the three periods ending POWER_AS_OF."""
    w = timedelta(days=42)
    periods = {
        "recent": (POWER_AS_OF - w + timedelta(days=1), POWER_AS_OF),
        "previous": (POWER_AS_OF - 2 * w + timedelta(days=1), POWER_AS_OF - w),
        "season": (POWER_AS_OF - timedelta(days=364), POWER_AS_OF),
    }
    out = ROOT / "intervals"
    for aid, _name, _first, _kind in ICU_ATHLETES:
        rider = POWER_RIDERS.get(aid)
        curves = []
        if rider is not None:
            weight, params = rider
            values = {}
            for period in ("recent", "previous", "season"):
                vals, low = [], float("inf")
                for t in POWER_SECS:
                    low = min(low, _morton(t, *params[period]) * rng.uniform(0.99, 1.01))
                    vals.append(low)
                values[period] = vals
            # the season includes both 6-week periods, so it is never below them
            values["season"] = [max(v) for v in zip(*values.values(), strict=True)]
            for period, (lo, hi) in periods.items():
                cp, wp, pmax = params[period]
                watts = [round(v) for v in values[period]]
                curves.append(
                    {
                        "id": f"r.{lo}.{hi}",
                        "label": f"{lo:%d-%b} {hi:%d-%b-%Y}",
                        "start_date_local": f"{lo}",
                        "end_date_local": f"{hi}T23:59:59",
                        "weight": weight,
                        "secs": POWER_SECS,
                        "values": watts,
                        "watts": watts,
                        "watts_per_kg": [round(x / weight, 2) for x in watts],
                        "activity_id": [f"a{rng.randint(70000, 79999)}" for _ in watts],
                        "powerModels": [
                            {"type": "MS_2P", "criticalPower": cp, "wPrime": wp, "ftp": cp},
                            {
                                "type": "MORTON_3P",
                                "criticalPower": cp - 3,
                                "wPrime": wp + 800,
                                "pMax": pmax,
                                "ftp": cp - 3,
                            },
                        ],
                    }
                )
        body = {"list": curves, "activities": {}}
        (out / f"power_{aid}.json").write_text(json.dumps(body, indent=1) + "\n")


SEASON_AS_OF = date(2026, 11, 29)
SEASON_RACES = {  # id: [(date, priority, name, load)] on top of the club race in ICU_PLAN
    "i900001": [
        (date(2026, 10, 11), "C", "Autumn criterium", 120),
        (date(2027, 1, 10), "B", "Winter road race", 180),
        (date(2027, 1, 24), "A", "Season opener", 220),
    ],
    "i900002": [
        (date(2026, 12, 19), "C", "Cyclocross", 120),
        (date(2027, 3, 14), "A", "Spring classic", 250),
    ],
    "i900003": [],
}
SEASON_PLAN = {  # id: (last planned day, load factor); the week repeats from Monday
    "i900001": (date(2027, 1, 23), 1.0),
    "i900002": (date(2026, 12, 20), 1.8),
    "i900003": (date(2026, 12, 31), 0.6),
}
SEASON_WEEK = [0, 70, 90, 50, 80, 150, 110]


def make_season(rng: random.Random) -> None:
    """Races, planned workouts after the ICU_PLAN fortnight, and intervals.icu's
    fitness projection (what future wellness rows return) from SEASON_AS_OF."""
    out = ROOT / "intervals"
    kc, ka = 1 - math.exp(-1 / 42), 1 - math.exp(-1 / 7)
    for aid, _name, _first, _kind in ICU_ATHLETES:
        races = SEASON_RACES[aid]
        last_plan, factor = SEASON_PLAN[aid]
        race_days = {d: (prio, load) for d, prio, _n, load in races}
        load: dict[date, float] = {}
        for off, _t, _d, _m, ld, _pct, _cat in ICU_PLAN:
            day = date(2026, 11, 24) + timedelta(days=off)
            if ld:
                load[day] = load.get(day, 0) + ld
        eid = 90000 + int(aid[-1]) * 1000
        workouts = []
        d = date(2026, 12, 11)
        while d <= last_plan:
            base = SEASON_WEEK[d.weekday()] * factor * rng.uniform(0.9, 1.1)
            for rd, (prio, _l) in race_days.items():
                to_go = (rd - d).days
                if prio == "A" and 0 < to_go <= 7:
                    base *= 0.5  # taper
                elif prio == "B" and 0 < to_go <= 3:
                    base *= 0.5
            if base >= 1 and d not in race_days:
                workouts.append(
                    {
                        "id": eid,
                        "start_date_local": f"{d}T00:00:00",
                        "category": "WORKOUT",
                        "type": "Ride",
                        "name": "Planned ride",
                        "moving_time": round(base * 50),
                        "icu_training_load": round(base),
                    }
                )
                load[d] = load.get(d, 0) + round(base)
                eid += 1
            d += timedelta(days=1)
        race_events = []
        for rd, prio, name, ld in races:
            race_events.append(
                {
                    "id": eid,
                    "start_date_local": f"{rd}T00:00:00",
                    "category": f"RACE_{prio}",
                    "type": "Ride",
                    "name": name,
                    "description": None,
                    "icu_training_load": ld,
                }
            )
            if rd > SEASON_AS_OF:
                load[rd] = load.get(rd, 0) + ld
            eid += 1
        well = {w["id"]: w for w in json.loads((out / f"wellness_{aid}.json").read_text())}
        ctl, atl = well[str(SEASON_AS_OF)]["ctl"], well[str(SEASON_AS_OF)]["atl"]
        future = [r for r, *_ in races if r > SEASON_AS_OF]
        end = max([*future, SEASON_AS_OF + timedelta(days=56)])
        projection = []
        d = SEASON_AS_OF
        while d < end:
            d += timedelta(days=1)
            ctl += (load.get(d, 0) - ctl) * kc
            atl += (load.get(d, 0) - atl) * ka
            projection.append({"id": str(d), "ctl": round(ctl, 2), "atl": round(atl, 2)})
        for kind_name, data in (
            ("races", race_events),
            ("plan", workouts),
            ("projection", projection),
        ):
            (out / f"{kind_name}_{aid}.json").write_text(json.dumps(data, indent=1) + "\n")


def main(out: Path | None = None) -> None:
    global ROOT
    if out is not None:
        ROOT = out
    for sub in ("whoop", "trainingpeaks", "nutrition", "intervals"):
        d = ROOT / sub
        d.mkdir(parents=True, exist_ok=True)
        for f in d.iterdir():
            f.unlink()
    make_whoop(random.Random(SEED))
    make_workouts(random.Random(SEED + 3))
    make_trainingpeaks(random.Random(SEED + 1))
    make_nutrition(random.Random(SEED + 2))
    make_intervals(random.Random(SEED + 4))
    make_power(random.Random(SEED + 6))
    make_season(random.Random(SEED + 7))
    print(f"fixtures written to {ROOT}")


if __name__ == "__main__":
    import sys

    main(Path(sys.argv[1]) if len(sys.argv) > 1 else None)
