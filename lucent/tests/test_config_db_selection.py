"""Config selects the token/database pair that matches the run mode."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

SOURCE_ROOT = Path(__file__).resolve().parent.parent
ENV_KEYS = ("TOKEN", "TEST_BOT", "PG_URL", "TEST_PG_URL")


def _config_values(values: dict[str, str]) -> tuple[str | None, str | None]:
    """Import config in a clean subprocess so dotenv cannot leak real secrets."""
    env = os.environ.copy()
    # Empty values stop load_dotenv() from picking up the local .env file,
    # since it does not override variables that are already present.
    env.update({key: "" for key in ENV_KEYS})
    env.update(values)
    code = (
        "from utils.config import ACTIVE_TOKEN, PG_URL; "
        "print(ACTIVE_TOKEN or ''); print(PG_URL or '')"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=SOURCE_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    token, url = result.stdout.splitlines()
    return token or None, url or None


def test_production_mode_uses_production_token_and_db() -> None:
    token, url = _config_values({"TOKEN": "prod-token", "PG_URL": "postgres://prod"})
    assert token == "prod-token"
    assert url == "postgres://prod"


def test_test_mode_uses_test_token_and_db() -> None:
    token, url = _config_values(
        {
            "TOKEN": "prod-token",
            "PG_URL": "postgres://prod",
            "TEST_BOT": "test-token",
            "TEST_PG_URL": "postgres://test",
        }
    )
    assert token == "test-token"
    assert url == "postgres://test"


def test_test_mode_never_falls_back_to_production_db() -> None:
    _, url = _config_values(
        {
            "TOKEN": "prod-token",
            "PG_URL": "postgres://prod",
            "TEST_BOT": "test-token",
        }
    )
    assert url is None
