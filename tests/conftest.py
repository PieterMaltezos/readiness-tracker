from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures"


@pytest.fixture
def repo() -> Path:
    return REPO


@pytest.fixture
def fixtures() -> Path:
    return FIXTURES


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch):
    """Tests must never pick up a developer's real .env or secrets."""
    import os

    for key in list(os.environ):
        if key.startswith("READINESS_"):
            monkeypatch.delenv(key)
    monkeypatch.chdir(REPO / "tests")  # no .env here
