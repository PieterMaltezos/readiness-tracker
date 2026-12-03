import pytest
import yaml
from pydantic import ValidationError

from readiness.config import (
    AthletesConfig,
    RecoverySourceKind,
    Settings,
    load_athletes,
    load_rules,
)


def test_rules_yaml_loads(repo):
    rules = load_rules(repo / "config" / "rules.yaml")
    assert rules.rule_version
    assert rules.history.min_days == 21
    assert rules.history.recent_days == 7
    assert rules.history.baseline_days == 60


def test_rules_reject_inverted_thresholds(repo, tmp_path):
    data = yaml.safe_load((repo / "config" / "rules.yaml").read_text())
    data["hrv"]["talk_to_coach_z"] = 0.0  # above caution_z: nonsense
    bad = tmp_path / "rules.yaml"
    bad.write_text(yaml.safe_dump(data))
    with pytest.raises(ValidationError):
        load_rules(bad)


def test_example_athletes_load(repo):
    cfg = load_athletes(repo / "config" / "athletes.example.yaml")
    me = cfg.get("me")
    assert me.timezone == "Europe/Brussels"
    assert me.recovery_source is RecoverySourceKind.WHOOP


def test_athlete_without_whoop_is_valid():
    cfg = AthletesConfig.model_validate({"athletes": [{"id": "rider2", "display_name": "Rider 2"}]})
    assert cfg.get("rider2").recovery_source is RecoverySourceKind.NONE


def test_duplicate_athlete_ids_rejected():
    with pytest.raises(ValidationError):
        AthletesConfig.model_validate(
            {"athletes": [{"id": "a", "display_name": "A"}, {"id": "a", "display_name": "B"}]}
        )


def test_bad_timezone_rejected():
    with pytest.raises(ValidationError):
        AthletesConfig.model_validate(
            {"athletes": [{"id": "a", "display_name": "A", "timezone": "Mars/Olympus"}]}
        )


def test_per_athlete_secrets_are_isolated(monkeypatch):
    cfg = AthletesConfig.model_validate(
        {"athletes": [{"id": "me", "display_name": "Me"}, {"id": "rider2", "display_name": "R"}]}
    )
    monkeypatch.setenv("READINESS_ATHLETE_ME__TP_ICS_URL", "https://example.invalid/feed.ics")
    assert cfg.get("me").secret("tp_ics_url").get_secret_value().endswith("feed.ics")
    assert cfg.get("rider2").secret("tp_ics_url") is None


def test_settings_from_env_and_secret_masking(monkeypatch):
    monkeypatch.setenv("READINESS_WHOOP_CLIENT_SECRET", "s3cr3t")
    s = Settings()
    assert s.whoop_client_secret.get_secret_value() == "s3cr3t"
    assert "s3cr3t" not in repr(s)
    assert s.timezone == "Europe/Brussels"


def test_bad_timezone_in_settings_rejected(monkeypatch):
    monkeypatch.setenv("READINESS_TIMEZONE", "Europe/Atlantis")
    with pytest.raises(ValidationError):
        Settings()
