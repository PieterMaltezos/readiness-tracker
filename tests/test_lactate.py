"""Lactate readings from athletes' activity comments, exported to Excel."""

from datetime import UTC, date, datetime

import pytest
from openpyxl import load_workbook

from readiness.config import Athlete
from readiness.lactate import export, parse_lactate, readings
from readiness.storage.db import Database

RIDER = Athlete(id="rider_b", display_name="Rider B", intervals_athlete_id="i900002")
OTHER = Athlete(id="rider_a", display_name="Rider A", intervals_athlete_id="i900001")
NOW = datetime(2026, 12, 4, 7, tzinfo=UTC)


@pytest.mark.parametrize(
    ("text", "expected"),
    [  # expected: (block, mmol/L, measurement, power W, doubted)
        ("Na blok 2: 1.7", [(2, 1.7, 1, None, False)]),
        ("na blok 3:2.8", [(3, 2.8, 1, None, False)]),
        ("Na blok 4; 4.8", [(4, 4.8, 1, None, False)]),
        ("Na blok 2. 1.2", [(2, 1.2, 1, None, False)]),
        ("Na blok 3: 2,8", [(3, 2.8, 1, None, False)]),  # Dutch decimal comma
        ("Na blok 1 260 watt: 4.2", [(1, 4.2, 1, 260, False)]),
        (
            "na blok 1: 250watt 2.1\nna blok 2: 280 watt 3.4",
            [(1, 2.1, 1, 250, False), (2, 3.4, 1, 280, False)],
        ),
        ("na blok 3: 2.4 - 2de meting 2.6", [(3, 2.4, 1, None, False), (3, 2.6, 2, None, False)]),
        ("na blok 3: 2.4 en 2de meting 2.9", [(3, 2.4, 1, None, False), (3, 2.9, 2, None, False)]),
        (
            "na blok 2: 3.1… twijfel wel of het juist was. daarna 2 prikkers naar de zak "
            "dus geen 2de meting",
            [(2, 3.1, 1, None, True)],
        ),
        ("After block 4: 3", [(4, 3.0, 1, None, False)]),
        ("lactaat 2.1 na de rit", [(None, 2.1, 1, None, False)]),
        ("La: 4,5", [(None, 4.5, 1, None, False)]),
        ("Legs heavy, la la land", []),
        ("Squats 3x10 8kg kettlebell", []),
        ("2x20 at 280 W", []),
        ("Na blok 4: ?? vergeten", []),
    ],
)
def test_parse(text, expected):
    got = [(p.block, p.mmol, p.measurement, p.power_w, p.doubt) for p in parse_lactate(text)]
    assert got == expected


def _msg(db, mid, content, by_athlete=True, athlete="rider_b", activity="a1", at=None):
    db.upsert(
        "intervals_message",
        [
            {
                "athlete_id": athlete,
                "message_id": mid,
                "activity_id": activity,
                "created_at": at or datetime(2026, 11, 24, 15, 59, tzinfo=UTC),
                "author": "x",
                "by_athlete": by_athlete,
                "content": content,
            }
        ],
    )


@pytest.fixture
def db():
    d = Database()
    d.upsert(
        "intervals_activity",
        [
            {
                "athlete_id": "rider_b",
                "activity_id": "a1",
                "date": date(2026, 11, 24),
                "sport": "Ride",
                "name": "Tempo blocks",
                "moving_min": 90.0,
                "training_load": 80.0,
                "paired_event_id": None,
            }
        ],
    )
    _msg(d, 1, "Na blok 1: 1.7")
    _msg(d, 2, "Na blok 2: 2.2")
    _msg(d, 3, "Na blok 3: 28")  # typo: 2.8?
    _msg(d, 4, "Na blok 4: ?? vergeten")  # looks like lactate, no value
    _msg(d, 9, "Na blok 5 300 watt: 3.1 2de meting 3.5")
    _msg(d, 10, "Na blok 6: 4.0 twijfel")
    _msg(d, 5, "Na blok 1: 9.9", by_athlete=False)  # the coach's comment: ignored
    _msg(d, 6, "Heavy legs")  # not lactate
    _msg(d, 7, "Na blok 1: 1.1", activity="gone", at=datetime(2026, 11, 30, 18, tzinfo=UTC))
    _msg(d, 8, "Na blok 1: 1.2", athlete="unknown")  # not in athletes.yaml
    return d


def test_readings(db):
    rs = readings(db, [RIDER, OTHER])
    got = [(r.date, r.session, r.block, r.mmol, r.check) for r in rs]
    assert got == [
        (date(2026, 11, 24), "Tempo blocks", 1, 1.7, None),
        (date(2026, 11, 24), "Tempo blocks", 2, 2.2, None),
        (date(2026, 11, 24), "Tempo blocks", 3, 28.0, "outside 0.3–25 mmol/L"),
        (date(2026, 11, 24), "Tempo blocks", None, None, "no value read"),
        (date(2026, 11, 24), "Tempo blocks", 5, 3.1, None),
        (date(2026, 11, 24), "Tempo blocks", 5, 3.5, None),
        (date(2026, 11, 24), "Tempo blocks", 6, 4.0, "athlete doubts this value"),
        (date(2026, 11, 30), "Activity", 1, 1.1, None),  # activity not stored: comment date
    ]
    assert [(r.measurement, r.power_w) for r in rs[4:6]] == [(1, 300), (2, 300)]
    assert rs[0].commented_at == datetime(2026, 11, 24, 16, 59)  # local time, Brussels


def test_export_workbook(db, tmp_path):
    path, n = export(db, [RIDER], tmp_path, NOW)
    assert path == tmp_path / "lactate.xlsx" and n == 8
    wb = load_workbook(path)
    assert wb.sheetnames == ["Readings", "Per session", "About"]
    rows = list(wb["Readings"].iter_rows(values_only=True))
    assert rows[0][:7] == (
        "Date",
        "Athlete",
        "Session",
        "Block",
        "Measurement",
        "Lactate (mmol/L)",
        "Power (W)",
    )
    assert rows[1][1:7] == ("Rider B", "Tempo blocks", 1, 1, 1.7, None)
    assert rows[1][13] == "https://intervals.icu/activities/a1"
    assert wb["Readings"]["N2"].hyperlink.target == rows[1][13]
    per = list(wb["Per session"].iter_rows(values_only=True))
    assert per[0] == ("Date", "Athlete", "Session", "Block 1", "Block 2", "Block 5", "Highest")
    # 28 (implausible) and the doubted 4.0 are left out; the repeat shows as the mean
    assert per[1][1:6] == ("Rider B", "Tempo blocks", 1.7, 2.2, 3.3)
    assert per[1][6] == 3.3
    assert per[2][1:] == ("Rider B", "Activity", 1.1, None, None, 1.1)
    # rebuilt, not appended: running again gives the same rows
    export(db, [RIDER], tmp_path, NOW)
    assert len(list(load_workbook(path)["Readings"].iter_rows())) == len(rows)
    assert not list(tmp_path.glob("*.tmp*"))


def test_no_sheet_until_someone_logs_lactate(tmp_path):
    assert export(Database(), [RIDER], tmp_path, NOW) == (None, 0)
    assert not (tmp_path / "lactate.xlsx").exists()
