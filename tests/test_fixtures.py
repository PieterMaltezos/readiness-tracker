"""Fixtures are synthetic, deterministic and cover the edge cases later phases need."""

import csv
import filecmp
import json
import runpy
from datetime import date

from icalendar import Calendar

from readiness.timeutil import wake_date


def _pages(fixtures, name):
    pages, i = [], 0
    while (p := fixtures / "whoop" / f"{name}_page_{i}.json").exists():
        pages.append(json.loads(p.read_text()))
        i += 1
    return pages


def test_fixtures_are_reproducible(repo, fixtures, tmp_path):
    mod = runpy.run_path(str(repo / "scripts" / "make_fixtures.py"))
    mod["main"](tmp_path)
    cmp = filecmp.dircmp(fixtures, tmp_path)
    for sub in ("whoop", "trainingpeaks", "nutrition"):
        c = cmp.subdirs[sub]
        assert not c.diff_files and not c.left_only and not c.right_only, sub


def test_whoop_pagination_chain(fixtures):
    for name in ("recovery", "sleep", "cycle"):
        pages = _pages(fixtures, name)
        assert len(pages) > 1
        assert all(p["next_token"] for p in pages[:-1])
        assert pages[-1]["next_token"] is None


def test_whoop_edge_cases_present(fixtures):
    recs = [r for p in _pages(fixtures, "recovery") for r in p["records"]]
    states = {r["score_state"] for r in recs}
    assert {"SCORED", "PENDING_SCORE", "UNSCORABLE"} <= states
    assert all("score" not in r for r in recs if r["score_state"] != "SCORED")

    sleeps = [s for p in _pages(fixtures, "sleep") for s in p["records"]]
    assert any(s["nap"] for s in sleeps)
    main_dates = [wake_date(s["end"]) for s in sleeps if not s["nap"]]
    assert len(main_dates) == len(set(main_dates)), "one main sleep per wake date"
    assert date(2026, 10, 3) not in main_dates, "missing day kept"
    assert date(2026, 10, 25) in main_dates, "DST day covered"


def test_whoop_wake_dates_match_truth(fixtures):
    truth = json.loads((fixtures / "whoop" / "expected_days.json").read_text())
    assert len(truth) >= 60 + 21  # enough for a full baseline
    for row in truth:
        assert wake_date(row["sleep_end_utc"]).isoformat() == row["wake_date"]


def _events(path):
    cal = Calendar.from_ical(path.read_bytes())
    return {str(e["uid"]): e for e in cal.walk("VEVENT")}


def test_ics_snapshots_parse_and_encode_changes(fixtures):
    tp = fixtures / "trainingpeaks"
    a = _events(tp / "feed_2026-11-30.ics")
    b = _events(tp / "feed_2026-12-01.ics")
    assert len(a) == 20  # 5 days back + today + 14 ahead
    changes = json.loads((tp / "expected_changes.json").read_text())
    (moved,) = changes["moved"]
    assert a[moved]["dtstart"].dt != b[moved]["dtstart"].dt
    assert set(changes["removed"]) <= a.keys() - b.keys()
    assert set(changes["added"]) == b.keys() - a.keys()
    assert any(str(e["summary"]) == "Workout" for e in a.values()), "unclear title present"


def test_nutrition_csv_has_blank_days(fixtures):
    rows = list(csv.DictReader((fixtures / "nutrition" / "targets.csv").open()))
    assert {"date", "carbs_g", "protein_g", "fat_g", "energy_kcal"} == set(rows[0])
    assert any(r["carbs_g"] == "" for r in rows)
    assert any(r["carbs_g"] != "" for r in rows)
