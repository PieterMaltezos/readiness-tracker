from datetime import date, datetime

import pytest

from readiness.timeutil import local_date, wake_date


@pytest.mark.parametrize(
    ("end_utc", "expected"),
    [
        ("2026-11-30T05:45:00.000Z", date(2026, 11, 30)),  # CET (UTC+1)
        ("2026-07-01T04:30:00.000Z", date(2026, 7, 1)),  # CEST (UTC+2)
        ("2026-11-29T23:30:00.000Z", date(2026, 11, 30)),  # 00:30 local: next day
        ("2026-07-01T22:15:00Z", date(2026, 7, 2)),  # 00:15 CEST: next day
        ("2026-10-25T05:30:00Z", date(2026, 10, 25)),  # DST change night
    ],
)
def test_wake_date_uses_brussels_calendar(end_utc, expected):
    assert wake_date(end_utc) == expected


def test_offset_timestamps_are_respected():
    assert local_date("2026-11-30T23:30:00-05:00") == date(2026, 12, 1)


def test_naive_timestamps_rejected():
    with pytest.raises(ValueError):
        wake_date("2026-11-30T06:00:00")
    with pytest.raises(ValueError):
        local_date(datetime(2026, 11, 30, 6, 0))
