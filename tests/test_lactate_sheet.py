"""Lactate: blocks from intervals.icu, and the shared Google Sheet."""

from datetime import UTC, date, datetime

import httpx
import pytest
from fake_google import FakeGoogle
from fake_intervals import FakeIntervals

from readiness.config import Athlete, Settings
from readiness.lactate import (
    core_summary,
    fetch_blocks,
    match_blocks,
    planned_blocks,
    readings,
    refresh,
    sheet_columns,
    sheet_rows,
)
from readiness.sheets import ServiceAccount, Sheets, SheetsError, a1, col, serial, write_table
from readiness.sources.intervals import IntervalsApi
from readiness.storage.db import Database

RIDER = Athlete(id="rider_b", display_name="Rider B", intervals_athlete_id="i900002")
NOW = datetime(2026, 12, 4, 7, tzinfo=UTC)
TODAY = date(2026, 12, 4)


# --- blocks -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "plan"),
    [
        ("LT1 - 6 x 20m", (6, 20)),
        ("LT1 - 2 x (3 x 20m)", (6, 20)),
        ("LT2 - Progressive 8 x 8m", (8, 8)),
        ("LT1 - 5 x 20m (Validatie sessie)", (5, 20)),
        ("Threshold 3x12min", (3, 12)),
        ("VO2 - 3 x (10 x 30/15)", None),  # 30/15 seconds: not minutes
        ("LT2 Profiling", None),
        (None, None),
    ],
)
def test_planned_blocks(name, plan):
    assert planned_blocks(name) == plan


def W(minutes, watts=250, kind="WORK", start=0):  # noqa: N802
    return {
        "type": kind,
        "moving_time": minutes * 60,
        "average_watts": watts,
        "average_heartrate": 140,
        "start_index": start,
        "end_index": start + minutes * 60,
    }


def test_match_skips_warmup_and_short_efforts():
    efforts = [W(20, 150), W(3, 320), W(20, 220), W(5, 120, "RECOVERY"), W(19, 225), W(21, 224)]
    # four efforts of 20 minutes for three blocks: the first is clearly the warm-up
    plan, hits = match_blocks("LT1 - 3 x 20m", efforts + [W(1, 400)])
    assert plan == (3, 20) and [h["average_watts"] for h in hits] == [220, 225, 224]
    plan, hits = match_blocks("LT1 - 3 x 20m", efforts[1:])
    assert [h["average_watts"] for h in hits] == [220, 225, 224]
    # cool-down at the end
    _, hits = match_blocks("LT1 - 2 x 20m", [W(20, 230), W(20, 232), W(20, 140)])
    assert [h["average_watts"] for h in hits] == [230, 232]


def test_no_guess_when_the_extra_effort_is_not_clearly_easier():
    _, hits = match_blocks("LT1 - 2 x 20m", [W(20, 200), W(20, 230), W(20, 232)])
    assert hits == []  # 200 W could be block 1
    _, hits = match_blocks("LT1 - 3 x 20m", [W(20, 150), W(20, 230), W(20, 232), W(20, 140)])
    assert hits == []  # both ends easy: which one?
    _, hits = match_blocks("LT1 - 3 x 20m", [W(20, 150), W(20, 151), W(20, 230), W(20, 232)])
    assert hits == []  # 151 W left over: two warm-ups?


def test_core_summary_over_block_and_last_minute():
    times = list(range(600))
    core = [37.5] * 300 + [38.0] * 240 + [38.4] * 60
    assert core_summary(times, core, 0, 600) == (round(sum(core) / 600, 2), 38.4)
    assert core_summary(times, [None, 0.0, 99.0] * 200, 0, 600) == (None, None)  # sensor gaps
    assert core_summary(None, None, 0, 600) == (None, None)


@pytest.fixture
def icu():
    f = FakeIntervals()
    f.add_athlete("i900002", "Rider B")
    return f


def _api(icu):
    return IntervalsApi(
        icu.key, httpx.Client(transport=httpx.MockTransport(icu.handler)), sleep=lambda s: None
    )


def _db(name="LT1 - 2 x 20m", day=date(2026, 11, 20)):
    d = Database()
    d.upsert(
        "intervals_activity",
        [{"athlete_id": "rider_b", "activity_id": "a1", "date": day, "name": name}],
    )
    for mid, text in enumerate(["Na blok 1: 1.6", "Na blok 2 300 watt: 2.4", "Na blok 3: 3.0"]):
        d.upsert(
            "intervals_message",
            [
                {
                    "athlete_id": "rider_b",
                    "message_id": mid,
                    "activity_id": "a1",
                    "created_at": datetime(2026, 11, 20, 12, mid, tzinfo=UTC),
                    "by_athlete": True,
                    "content": text,
                }
            ],
        )
    return d


def test_blocks_fill_power_hr_and_core_temperature(icu):
    icu.intervals["a1"] = [W(15, 150), W(20, 240, start=900), W(20, 250, start=2100)]
    n = 3300
    icu.streams["a1"] = [
        {"type": "time", "data": list(range(n))},
        {"type": "core_temperature", "data": [37.6] * 2100 + [38.0] * 1140 + [38.3] * 60},
        {"type": "watts", "data": [0] * n},
    ]
    db = _db()
    assert fetch_blocks(db, _api(icu), "rider_b", TODAY, NOW) == 1
    r1, r2, r3 = readings(db, [RIDER])
    assert (r1.measured_w, r1.hr_bpm, r1.block_min) == (240, 140, 20.0)
    assert r1.core_avg_c == 37.6 and r2.core_end_c == 38.3
    assert r2.power == 250 and r2.notes is None  # measured power wins over the written one
    assert r3.measured_w is None and r3.notes == "no block 3 in 2 x 20 min"
    # matched and older than a few days: not read again
    icu.calls.clear()
    assert fetch_blocks(db, _api(icu), "rider_b", TODAY, NOW) == 0 and not icu.calls
    assert fetch_blocks(db, _api(icu), "rider_b", TODAY, NOW, force=True) == 1


def test_unmatched_session_leaves_blocks_empty_and_says_why(icu):
    icu.intervals["a1"] = [W(20, 210), W(20, 240), W(20, 250)]  # 210 W: block 1 or not?
    db = _db()
    fetch_blocks(db, _api(icu), "rider_b", TODAY, NOW)
    r1, r2, _ = readings(db, [RIDER])
    assert r1.measured_w is None
    assert r1.notes == "block not found in intervals.icu (planned 2 x 20 min, found 3)"
    assert r2.power == 300 and r2.notes.endswith("; power as written")
    assert ("GET", "/api/v1/activity/a1/streams.json") not in icu.calls  # no match, no stream
    # not matched: read again next time (the coach may fix the intervals)
    icu.intervals["a1"] = icu.intervals["a1"][1:]
    icu.streams["a1"] = []
    assert fetch_blocks(db, _api(icu), "rider_b", TODAY, NOW) == 1
    assert readings(db, [RIDER])[0].measured_w == 240


def test_session_without_plan_in_name(icu):
    icu.intervals["a1"] = [W(8, 230), W(8, 240)]
    db = _db(name="LT2 Profiling")
    fetch_blocks(db, _api(icu), "rider_b", TODAY, NOW)
    assert "no 'N x M min' in the session name" in readings(db, [RIDER])[0].notes


# --- Google Sheets -------------------------------------------------------------------------


def test_a1_and_serials():
    assert a1("Automated_lactate", "A1:B2") == "'Automated_lactate'!A1:B2"
    assert [col(1), col(14), col(26), col(27)] == ["A", "N", "Z", "AA"]
    assert serial(date(2026, 12, 1)) == 46357  # what Sheets shows for 2026-12-01


@pytest.fixture
def google(tmp_path):
    g = FakeGoogle()
    g.add_tab("data collection", 1)
    g.tabs["data collection"]["cells"][(1, 1)] = "manual"
    g.add_tab("Automated_lactate", 7)
    g.key_file(tmp_path / "sa.json")
    return g


def _sheets(google, tmp_path):
    http = httpx.Client(transport=httpx.MockTransport(google.handler))
    sa = ServiceAccount.from_file(tmp_path / "sa.json")
    return Sheets(sa, google.sheet_id, http, sleep=lambda s: None)


def test_write_table_fills_only_its_tab(google, tmp_path):
    db = _db()
    rows = sheet_rows(readings(db, [RIDER]))
    s = _sheets(google, tmp_path)
    assert write_table(s, "Automated_lactate", sheet_columns(), rows, note="Updated now") == 3
    grid = google.grid("Automated_lactate")
    assert grid[0][:6] == ["Date", "Athlete", "Session", "Block", "Measurement", "Lactate (mmol/L)"]
    assert grid[0][17] == "Updated now"
    assert grid[1][:6] == [46346, "Rider B", "LT1 - 2 x 20m", 1, 1, 1.6]  # 2026-11-20
    assert grid[2][6] == 300 and grid[2][14] == "power as written"
    assert google.grid("data collection") == [["manual"]]  # untouched
    assert google.tokens_issued == 1
    frozen = google.requests[0]["updateSheetProperties"]
    assert frozen["properties"]["sheetId"] == 7
    assert frozen["properties"]["gridProperties"]["frozenRowCount"] == 1
    assert all(
        rq.get("repeatCell", {}).get("range", {}).get("sheetId", 7) == 7 for rq in google.requests
    )
    # shorter next time: old rows are cleared, empty cells really emptied
    write_table(s, "Automated_lactate", sheet_columns(), rows[:1], note="Updated later")
    assert len(google.grid("Automated_lactate")) == 2


def test_formula_text_stays_text(google, tmp_path):
    s = _sheets(google, tmp_path)
    write_table(s, "Automated_lactate", sheet_columns(), [[None] * 15 + ["=IMPORTXML(x)", "u"]])
    assert google.grid("Automated_lactate")[1][15] == "=IMPORTXML(x)"  # sent with RAW


def test_refuses_tab_with_other_data(google, tmp_path):
    google.tabs["Automated_lactate"]["cells"][(2, 3)] = "typed by hand"
    with pytest.raises(SheetsError, match="already holds other data"):
        write_table(_sheets(google, tmp_path), "Automated_lactate", sheet_columns(), [])
    assert google.tabs["Automated_lactate"]["cells"] == {(2, 3): "typed by hand"}
    with pytest.raises(SheetsError, match="no tab named"):
        write_table(_sheets(google, tmp_path), "Lactate", sheet_columns(), [])


def test_clear_errors(google, tmp_path):
    google.shared = False
    with pytest.raises(SheetsError, match=r"share the sheet with bot@proj\.iam"):
        write_table(_sheets(google, tmp_path), "Automated_lactate", sheet_columns(), [])
    google.shared, google.fail_next = True, [503, 429]
    write_table(_sheets(google, tmp_path), "Automated_lactate", sheet_columns(), [])  # retried
    (tmp_path / "bad.json").write_text('{"type": "authorized_user"}')
    with pytest.raises(SheetsError, match="not a service account key"):
        ServiceAccount.from_file(tmp_path / "bad.json")
    with pytest.raises(SheetsError, match="no service account key"):
        ServiceAccount.from_file(tmp_path / "missing.json")


def test_wrong_key_is_refused(google, tmp_path):
    FakeGoogle().key_file(tmp_path / "other.json")  # a different private key
    s = Sheets(
        ServiceAccount.from_file(tmp_path / "other.json"),
        google.sheet_id,
        httpx.Client(transport=httpx.MockTransport(google.handler)),
        sleep=lambda s: None,
    )
    with pytest.raises(SheetsError, match="sign in to Google"):
        s.tabs()


# --- refresh -------------------------------------------------------------------------------


def _router(icu, google):
    def handle(request):
        if request.url.host == "intervals.icu":
            return icu.handler(request)
        return google.handler(request)

    return httpx.Client(transport=httpx.MockTransport(handle))


def test_refresh_end_to_end(icu, google, tmp_path):
    icu.intervals["a1"] = [W(20, 240), W(20, 250)]
    icu.streams["a1"] = []
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        intervals_api_key=icu.key,
        google_service_account_file=tmp_path / "sa.json",
        lactate_sheet_id=google.sheet_id,
    )
    db = _db()
    out = refresh(settings, db, [RIDER], _router(icu, google), NOW, dry_run=True)
    assert (out.sheet_rows, out.sheet_skipped, out.errors) == (3, "dry run", [])
    assert google.tabs["Automated_lactate"]["cells"] == {}
    out = refresh(settings, db, [RIDER], _router(icu, google), NOW)
    assert out.sheet_rows == 3 and out.readings == 3 and out.workbook.exists()
    assert google.grid("Automated_lactate")[1][6] == 240
    google.shared = False
    out = refresh(settings, db, [RIDER], _router(icu, google), NOW)
    assert out.sheet_rows is None and out.errors[0].startswith("Google Sheet:")
    assert out.workbook.exists()  # Excel still written


def test_refresh_without_sheet_config(tmp_path):
    s = Settings(_env_file=None, data_dir=tmp_path)
    out = refresh(s, _db(), [RIDER], httpx.Client(), NOW)
    assert out.sheet_skipped == "no shared sheet set up in .env" and out.readings == 3
