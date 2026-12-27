"""Worker tests: the worker reads its team definition at import time — point
it at the demo fixture team (WORKER_TEAM_DIR) before any test module imports
it."""

import os
from pathlib import Path

os.environ.setdefault("WORKER_TEAM_DIR", str(Path(__file__).resolve().parents[1] / "fixtures" / "team-trading"))

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def not_shutting_down():
    """A test that shuts the worker down must not leave the next one in the
    same process waiting for a suite's turn forever."""
    yield
    from agent_team.worker import suites
    suites.STOPPING.clear()
