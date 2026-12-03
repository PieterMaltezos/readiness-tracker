"""Project hygiene: interfaces exist and secrets cannot be committed by accident."""

import subprocess
from datetime import date

import pytest

from readiness.notify.base import DailyNote, Notifier
from readiness.sources.base import (
    PlannedSession,
    PlanSource,
    RecoveryDay,
)


class _FakePlan:
    name = "fake"

    def fetch(self, athlete_id, start, end):
        return [PlannedSession(athlete_id=athlete_id, uid="x", date=start, title="Ride")]


class _FakeNotifier:
    name = "fake"

    def publish(self, note):
        self.last = note


def test_interfaces_are_structural():
    assert isinstance(_FakePlan(), PlanSource)
    assert isinstance(_FakeNotifier(), Notifier)
    assert _FakePlan().fetch("me", date(2026, 12, 3), date(2026, 12, 3))[0].athlete_id == "me"


def test_records_carry_athlete_id():
    for model in (RecoveryDay, PlannedSession, DailyNote):
        assert "athlete_id" in model.model_fields


def test_secret_files_are_gitignored(repo):
    inside = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"], cwd=repo, capture_output=True
    )
    if inside.returncode != 0:
        pytest.skip("not a git repository yet: run `git init`")
    for path in (
        ".env",
        ".env.local",
        "config/athletes.yaml",
        "secrets/me.json",
        "data/readiness.duckdb",
        "me.token.json",
        "feed.ics",
    ):
        r = subprocess.run(["git", "check-ignore", "-q", path], cwd=repo)
        assert r.returncode == 0, f"{path} is not gitignored"
    for path in (
        ".env.example",
        "config/athletes.example.yaml",
        "config/rules.yaml",
        "tests/fixtures/trainingpeaks/feed_2026-11-30.ics",
    ):
        r = subprocess.run(["git", "check-ignore", "-q", path], cwd=repo)
        assert r.returncode == 1, f"{path} should be committed"
