"""Equipment: set-ups, incidents, surface from the plan and the tyre pressure advice."""

from datetime import UTC, date, datetime

import pytest

from readiness.config import TyreRules
from readiness.model.equipment import (
    Incident,
    Setup,
    add_incident,
    choose_setup,
    delete_incident,
    delete_setup,
    incidents,
    psi_15pct,
    rider_weight,
    save_setup,
    setups,
    surface,
    today_tyres,
    tyre_pressure,
)
from readiness.sources.base import PlannedSession
from readiness.storage.db import Database

NOW = datetime(2026, 12, 4, 7, tzinfo=UTC)
TODAY = date(2026, 12, 4)
RULES = TyreRules()


def session(title, description=""):
    return PlannedSession(
        athlete_id="a", uid=title, date=TODAY, title=title, description=description
    )


# --- pressure ---------------------------------------------------------------------------


def test_fit_matches_the_worked_example():
    # Bike Forums fit of Berto's chart: 150 lb on a 32 mm tyre is about 87 psi
    assert psi_15pct(150 / 2.20462, 32) == pytest.approx(87, abs=0.5)
    assert psi_15pct(50, 25) > psi_15pct(50, 28)  # narrower: more pressure


def test_pressure_splits_the_load_and_adjusts():
    s = Setup("a", 1, "Race", "dry", 28, 28, 7.5)
    dry = tyre_pressure(s, 70, wet=False, rough=False, rules=RULES)
    assert dry.system_kg == 79.5 and dry.rear_psi > dry.front_psi
    assert dry.rear_psi == round(psi_15pct(79.5 * 0.6, 28)) and dry.notes == []
    wet = tyre_pressure(s, 70, wet=True, rough=False, rules=RULES)
    assert wet.rear_psi == dry.rear_psi - 3 and wet.notes == ["wet −3 psi"]
    rough = tyre_pressure(s, 70, wet=False, rough=True, rules=RULES)
    assert rough.rear_psi == round(psi_15pct(79.5 * 0.6, 28) * 0.9)
    assert dry.text.startswith("front 3.4 bar (50 psi) · rear 5.2 bar")


def test_hookless_cap_and_tyre_width_cautions():
    heavy = tyre_pressure(
        Setup("a", 1, "x", "dry", 25, 25, 8, hookless=True), 95, False, False, RULES
    )
    assert heavy.rear_psi == 72 and any("hookless" in n for n in heavy.notes)  # 72.5 rounded
    wide = tyre_pressure(Setup("a", 1, "x", "rough", 45, 45, 9.5), 70, False, True, RULES)
    assert any("wide tyres" in n for n in wide.notes)
    floor = tyre_pressure(
        Setup("a", 1, "x", "rough", 60, 60, 9), 45, True, True, TyreRules(min_psi=30)
    )
    assert floor.front_psi == 30


def test_surface_from_the_plan():
    assert surface([]) is None
    assert surface([session("Endurance 3h")]) == "road"
    assert surface([session("Gravel ride")]) == "rough"
    assert surface([session("Recon", "kasseien van de Ronde")]) == "rough"
    assert surface([session("CX skills")]) == "rough"
    assert surface([session("Zwift race"), session("Rollers")]) == "indoor"
    assert surface([session("Zwift race"), session("Easy spin outside")]) == "road"
    assert surface([session("Pavement intervals")]) == "road"  # not "pavé"


def test_choose_setup():
    dry = Setup("a", 1, "Race", "dry")
    wet = Setup("a", 2, "Winter", "wet")
    rough = Setup("a", 3, "Cross", "rough")
    anyone = Setup("a", 4, "Spare", "any")
    assert choose_setup([dry, wet, rough], wet=True, rough=True) is rough
    assert choose_setup([dry, wet], wet=True, rough=True) is wet
    assert choose_setup([dry, wet], wet=False, rough=False) is dry
    assert choose_setup([wet, anyone], wet=False, rough=False) is anyone
    assert choose_setup([wet], wet=False, rough=False) is wet
    assert choose_setup([], wet=False, rough=False) is None


# --- database ---------------------------------------------------------------------------


def test_setups_are_saved_changed_and_deleted():
    db = Database()
    s = save_setup(db, Setup("a", 0, " Race ", "dry", 28, 30, 7.2, True, 68.0), NOW)
    assert s.setup_id == 1
    [got] = setups(db, "a")
    assert (got.name, got.tyre_rear_mm, got.hookless, got.rider_kg) == ("Race", 30, True, 68.0)
    got.condition = "wet"
    save_setup(db, got, NOW)
    assert [x.condition for x in setups(db, "a")] == ["wet"]
    save_setup(db, Setup("b", 0, "Other"), NOW)
    assert setups(db, "b")[0].setup_id == 2
    delete_setup(db, "a", 1)
    assert setups(db, "a") == []


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"name": " "}, "name"),
        ({"condition": "snow"}, "Condition"),
        ({"tyre_front_mm": 90}, "Tyre widths"),
        ({"bike_kg": 40}, "Bike weight"),
        ({"rider_kg": 10}, "Rider weight"),
    ],
)
def test_bad_setups_are_refused(change, message):
    s = Setup("a", 0, "Race")
    for k, v in change.items():
        setattr(s, k, v)
    with pytest.raises(ValueError, match=message):
        save_setup(Database(), s, NOW)


def test_incidents():
    db = Database()
    add_incident(db, Incident("a", 0, date(2026, 12, 1), "puncture", "rear", "Race"), TODAY, NOW)
    add_incident(db, Incident("b", 0, date(2026, 11, 1), "crash"), TODAY, NOW)
    assert [i.kind for i in incidents(db, None, date(2026, 10, 1))] == ["puncture", "crash"]
    assert [i.athlete_id for i in incidents(db, "b", date(2026, 10, 1))] == ["b"]
    assert incidents(db, None, date(2026, 11, 15))[0].where == "rear"
    with pytest.raises(ValueError, match="future"):
        add_incident(db, Incident("a", 0, date(2026, 12, 5), "puncture"), TODAY, NOW)
    with pytest.raises(ValueError, match="Kind"):
        add_incident(db, Incident("a", 0, TODAY, "theft"), TODAY, NOW)
    delete_incident(db, 1)
    assert [i.incident_id for i in incidents(db, None, date(2026, 1, 1))] == [2]


def test_rider_weight_from_wellness_then_power_model():
    db = Database()
    assert rider_weight(db, "a", TODAY) is None
    db.upsert(
        "intervals_power_model",
        [
            {
                "athlete_id": "a",
                "as_of": date(2026, 6, 1),
                "period": "recent",
                "model": "MS_2P",
                "weight_kg": 71.0,
            }
        ],
    )
    db.upsert(
        "intervals_wellness", [{"athlete_id": "a", "date": date(2026, 8, 1), "weight_kg": 69.0}]
    )
    assert rider_weight(db, "a", TODAY) == 71.0  # wellness weight too old
    db.upsert(
        "intervals_wellness", [{"athlete_id": "a", "date": date(2026, 11, 20), "weight_kg": 70.2}]
    )
    assert rider_weight(db, "a", TODAY) == 70.2


def test_today_tyres_reasons():
    db = Database()
    road = [session("Endurance")]
    assert today_tyres(db, "a", [], False, TODAY, RULES).reason == "nothing planned"
    assert today_tyres(db, "a", [session("Zwift")], False, TODAY, RULES).reason == "indoor session"
    assert "no set-up" in today_tyres(db, "a", road, False, TODAY, RULES).reason
    save_setup(db, Setup("a", 0, "Race", "dry"), NOW)
    assert "no rider weight" in today_tyres(db, "a", road, False, TODAY, RULES).reason
    save_setup(db, Setup("a", 0, "Cross", "rough", 33, 33, 8.5, rider_kg=70), NOW)
    t = today_tyres(db, "a", [session("Gravel")], True, TODAY, RULES)
    assert t.pressure.setup.name == "Cross" and t.pressure.notes == [
        "rough surface −10%",
        "wet −3 psi",
    ]


# --- dashboard --------------------------------------------------------------------------


def test_equipment_on_dashboard(monkeypatch, repo):
    from test_dashboard import _app

    at = _app(monkeypatch, repo, "--athlete", "rider_b").run()
    assert not at.exception, at.exception
    line = next(m.value for m in at.markdown if m.value.startswith("**Tyre pressure**"))
    assert "Winter bike" in line and "wet" in line and "bar" in line
    table = next(df.value for df in at.dataframe if "Tyres (mm)" in df.value.columns)
    assert (
        dict(zip(table["Set-up"], table["Baseline (psi)"], strict=True))["Race wheels"] == "61 / 64"
    )
    assert any("Equipment set-ups and incidents" in h.value for h in at.subheader)
    table = next(df.value for df in at.dataframe if "Tyres (mm)" in df.value.columns)
    assert list(table["Set-up"]) == ["Cross bike", "Race wheels", "Winter bike"]
    # add a set-up through the form, then delete it again (the fixture db is shared)
    sfx = "rider_b_0"
    at.text_input(key=f"eq_name_{sfx}").set_value("Spare wheels")
    at.number_input(key=f"eq_front_{sfx}").set_value(26.0)
    next(b for b in at.button if b.label == "Save set-up").click().run()
    assert not at.exception, at.exception
    assert any("Spare wheels" in s.value for s in at.success)
    table = next(df.value for df in at.dataframe if "Tyres (mm)" in df.value.columns)
    assert "Spare wheels" in list(table["Set-up"])
    at.selectbox(key="eq_pick_rider_b").set_value("Spare wheels").run()
    next(b for b in at.button if b.label == "Delete 'Spare wheels'").click().run()
    assert any("deleted" in s.value for s in at.success)
    incidents_table = next(df.value for df in at.dataframe if "Where" in df.value.columns)
    assert incidents_table["What"].iloc[0] == "puncture"


def test_team_page_lists_recent_incidents(monkeypatch, repo):
    from test_dashboard import _app

    at = _app(monkeypatch, repo).run()
    assert not at.exception, at.exception
    assert any(m.value.startswith("**Incidents, last 30 days (2)") for m in at.markdown)


def test_no_setup_shows_why(monkeypatch, repo):
    from test_dashboard import _app

    at = _app(monkeypatch, repo, "--athlete", "rider_a").run()
    assert not at.exception, at.exception
    assert any("no set-up yet" in m.value for m in at.markdown)


def test_baseline_replaces_the_estimate_and_takes_the_adjustments():
    s = Setup("a", 1, "Race", "dry", 28, 28, 7.4, baseline_front_psi=61, baseline_rear_psi=64)
    dry = tyre_pressure(s, None, wet=False, rough=False, rules=RULES)
    assert (dry.front_psi, dry.rear_psi, dry.source, dry.notes) == (61, 64, "baseline", [])
    assert dry.text == "front 4.2 bar (61 psi) · rear 4.4 bar (64 psi)"
    wet = tyre_pressure(s, None, wet=True, rough=False, rules=RULES)
    assert (wet.front_psi, wet.rear_psi) == (58, 61)
    rough = tyre_pressure(s, 70, wet=False, rough=True, rules=RULES)
    assert (rough.front_psi, rough.rear_psi) == (55, 58)  # -10%
    with pytest.raises(ValueError, match="rider weight"):
        tyre_pressure(Setup("a", 1, "x"), None, False, False, RULES)


def test_baseline_needs_both_values_and_no_rider_weight():
    db = Database()
    with pytest.raises(ValueError, match="both baseline"):
        save_setup(db, Setup("a", 0, "Race", baseline_front_psi=61), NOW)
    with pytest.raises(ValueError, match="between 15 and 150 psi"):
        save_setup(db, Setup("a", 0, "Race", baseline_front_psi=5, baseline_rear_psi=64), NOW)
    save_setup(db, Setup("a", 0, "Race", "dry", baseline_front_psi=61, baseline_rear_psi=64), NOW)
    assert setups(db, "a")[0].has_baseline
    t = today_tyres(db, "a", [session("Endurance")], False, TODAY, RULES)  # no weight anywhere
    assert (t.pressure.front_psi, t.pressure.rear_psi) == (61, 64)
