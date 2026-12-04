"""Phase 4: dashboard data and a headless render of the Streamlit page."""

from datetime import date

import pytest

from readiness.app.data import STATUS_STYLE, TREND_DAYS, load
from readiness.app.fixtures import FIXTURE_AS_OF, fixture_database
from readiness.config import Athlete, load_rules
from readiness.model.rules import Status


@pytest.fixture(scope="module")
def db():
    return fixture_database("me")


@pytest.fixture
def rules(repo):
    return load_rules(repo / "config" / "rules.yaml")


ME = Athlete(id="me", display_name="Me", recovery_source="whoop", plan_source="trainingpeaks_ics")


def test_load_with_fixtures(db, rules):
    d = load(db, ME, rules, FIXTURE_AS_OF)
    assert d.today.status is Status.TALK_TO_COACH  # synthetic low-HRV block
    assert len(d.trends) == TREND_DAYS
    assert d.trends[-1].date == FIXTURE_AS_OF
    assert d.trends[-1].hrv_base_lo_ms < d.trends[-1].hrv_base_ms < d.trends[-1].hrv_base_hi_ms
    assert all(FIXTURE_AS_OF < s.date <= date(2026, 12, 6) for s in d.upcoming)
    assert d.upcoming, "fixture feed has sessions in the next 7 days"


def test_trend_gaps_stay_empty(db, rules):
    d = load(db, ME, rules, date(2026, 11, 20))
    missing = next(p for p in d.trends if p.date == date(2026, 10, 3))  # strap off
    assert missing.hrv_ms is None and missing.asleep_h is None
    unscorable = next(p for p in d.trends if p.date == date(2026, 10, 17))
    assert unscorable.hrv_ms is None and unscorable.asleep_h is not None


def test_athlete_without_recovery_source(db, rules):
    plan_only = Athlete(id="me", display_name="Me", plan_source="trainingpeaks_ics")
    d = load(db, plan_only, rules, FIXTURE_AS_OF)
    assert d.today.status is Status.INSUFFICIENT
    assert d.trends == []
    assert d.sessions_today or d.upcoming


def test_every_status_has_icon_label_and_colour():
    assert set(STATUS_STYLE) == {s.value for s in Status}
    for icon, label, colour in STATUS_STYLE.values():
        assert icon and label and colour.startswith("#")


def _app(monkeypatch, repo, *argv):
    from streamlit.testing.v1 import AppTest

    import readiness.app

    page = str(next(iter(readiness.app.__path__))) + "/dashboard.py"
    monkeypatch.setenv("READINESS_RULES_FILE", str(repo / "config" / "rules.yaml"))
    monkeypatch.setattr("sys.argv", ["dashboard", "--fixtures", *argv])
    return AppTest.from_file(page, default_timeout=60)


def test_team_page_renders_headless(monkeypatch, repo):
    at = _app(monkeypatch, repo).run()
    assert not at.exception, at.exception
    assert at.title[0].value.startswith("Team")
    table = at.dataframe[0].value
    assert [
        a.split()[0] + " " + a.split()[1] if a.startswith("Rider") else a for a in table["Athlete"]
    ] == ["Me", "Rider B", "Rider C", "Rider A"]
    assert table["Status"].iloc[0].endswith("Talk to coach")
    assert "high risk" in table.loc[table["Athlete"] == "Rider B", "Form"].iloc[0]
    # choosing an athlete opens their page
    at.selectbox[0].set_value("Rider B").run()
    assert not at.exception, at.exception
    assert any("Training load" in h.value for h in at.subheader)
    assert any("What the athlete says" in h.value for h in at.subheader)
    assert any("Energy balance" in h.value for h in at.subheader)
    at.selectbox[0].set_value("Rider C").run()
    assert not at.exception, at.exception
    assert any("Injured" in w.value for w in at.warning)
    assert at.query_params["athlete"] in ("rider_c", ["rider_c"])


def test_athlete_page_renders_headless_with_fixtures(monkeypatch, repo):
    at = _app(monkeypatch, repo, "--athlete", "me").run()
    assert not at.exception, at.exception
    text = " ".join(m.value for m in at.markdown)
    assert "Talk to coach" in text
    assert any("Last 8 weeks" in h.value for h in at.header)
    assert any("Next 7 days" in h.value for h in at.header)


def test_team_table_shows_coach_rating(monkeypatch, repo):
    at = _app(monkeypatch, repo).run()
    assert not at.exception, at.exception
    table = at.dataframe[0].value
    names = [a.split(" 🩹")[0].split(" 🤒")[0] for a in table["Athlete"]]
    coach = dict(zip(names, table["Coach"], strict=True))
    assert coach["Rider B"] == "🔴 Concern"
    assert coach["Me"] == "🟠 Watch (last wk)"


def test_coach_rating_save_and_clear(monkeypatch, repo):
    at = _app(monkeypatch, repo, "--athlete", "rider_a").run()
    assert not at.exception, at.exception
    assert any("Coach rating this week" in h.value for h in at.subheader)
    # Save without a rating: refused with a message, nothing written
    save = next(b for b in at.button if b.label == "Save")
    save.click().run()
    assert any("Pick green" in e.value for e in at.error)
    at.radio[0].set_value("amber")
    at.text_area[0].set_value("Legs heavy after camp.")
    next(b for b in at.button if b.label == "Save").click().run()
    assert not at.exception, at.exception
    assert any("Rating saved" in s.value for s in at.success)
    history = next(df.value for df in at.dataframe if "Week of" in df.value.columns)
    assert history["Coach"].iloc[0] == "🟠 Watch"
    assert history["Note"].iloc[0] == "Legs heavy after camp."
    # Clear it again (the fixture database is shared within the test run)
    next(b for b in at.button if b.label == "Clear").click().run()
    assert any("Rating cleared" in s.value for s in at.success)
    history = next(df.value for df in at.dataframe if "Week of" in df.value.columns)
    assert history["Coach"].iloc[0] == "–"


def test_power_profile_on_dashboard(monkeypatch, repo):
    at = _app(monkeypatch, repo).run()
    assert not at.exception, at.exception
    table = at.dataframe[0].value
    names = [a.split(" 🩹")[0].split(" 🤒")[0] for a in table["Athlete"]]
    cp = dict(zip(names, table["CP"], strict=True))
    assert cp["Rider B"] == "268 W (-5%)"
    assert cp["Rider C"] == "–" and cp["Me"] == "–"
    at.selectbox[0].set_value("Rider B").run()
    assert not at.exception, at.exception
    assert any("Power profile" in h.value for h in at.subheader)
    assert any(m.label == "Critical power" and m.value == "268 W" for m in at.metric)
    profile = next(df.value for df in at.dataframe if "Duration" in df.value.columns)
    assert list(profile["Duration"])[:2] == ["5 s", "15 s"]
    at.selectbox[0].set_value("Rider C").run()
    assert not at.exception, at.exception
    assert any("No ride power" in m.value for m in at.markdown)


def test_season_on_dashboard(monkeypatch, repo):
    at = _app(monkeypatch, repo).run()
    assert not at.exception, at.exception
    table = at.dataframe[0].value
    names = [a.split(" 🩹")[0].split(" 🤒")[0] for a in table["Athlete"]]
    nxt = dict(zip(names, table["Next race"], strict=True))
    assert nxt["Rider B"] == "B · Club race · in 7 d · 🔴 too tired"
    assert nxt["Me"] == "–"
    assert any("Races, next 12 months" in m.value for m in at.markdown)
    at.selectbox[0].set_value("Rider A").run()
    assert not at.exception, at.exception
    assert any("Season and races" in h.value for h in at.subheader)
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["Next A race"] == "Season opener"
    assert metrics["Race readiness"] == "🟢 on track"
    at.selectbox[0].set_value("Rider B").run()
    races = next(df.value for df in at.dataframe if "Readiness" in df.value.columns)
    assert "⚪ not planned yet" in list(races["Readiness"])


def test_team_page_offers_the_weekly_report(monkeypatch, repo):
    at = _app(monkeypatch, repo).run()
    assert not at.exception, at.exception
    labels = [b.proto.label for b in at.get("download_button")]
    assert labels == ["Weekly report, 16 Nov to 22 Nov"]  # Sunday 29 Nov: week not over
