from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any, cast

import asyncpg
import pytest

from cogs_hidden.guild_logs import GuildLogs
from cogs_hidden.interactions import RoleMenuEvents
from core import database
from core.bot import Lucent
from core.entitlements import EntitlementService, Tier


def test_create_db_pool_sets_mobile_limits_and_pooler_statement_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def fake_create_pool(dsn: str, **kwargs: Any) -> str:
        captured["dsn"] = dsn
        captured["kwargs"] = kwargs
        return "pool"

    monkeypatch.setattr(
        database,
        "PG_URL",
        "postgresql://user:pass@ep-demo-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require",
    )
    monkeypatch.setattr(database.asyncpg, "create_pool", fake_create_pool)

    pool = asyncio.run(database.create_db_pool())
    assert pool == "pool"
    kwargs = captured["kwargs"]
    assert kwargs["min_size"] == 0
    assert kwargs["max_size"] == 5
    assert kwargs["timeout"] == 10.0
    assert kwargs["command_timeout"] == 20.0
    assert kwargs["max_inactive_connection_lifetime"] == 45.0
    assert kwargs["statement_cache_size"] == 0


def test_run_with_db_retry_skips_non_idempotent_writes_and_rate_limits_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    database._DB_LOG_LAST_EMITTED.clear()
    calls = 0

    async def write_op() -> str:
        nonlocal calls
        calls += 1
        raise TimeoutError()

    log = logging.getLogger("test.db.non_idempotent")
    with caplog.at_level(logging.WARNING, logger="test.db.non_idempotent"):
        first = asyncio.run(
            database.run_with_db_retry(
                write_op,
                log=log,
                label="Non-idempotent write",
                attempts=3,
                base_delay=0.0,
                idempotent=False,
                default="fallback",
                cooldown=60.0,
            )
        )
        second = asyncio.run(
            database.run_with_db_retry(
                write_op,
                log=log,
                label="Non-idempotent write",
                attempts=3,
                base_delay=0.0,
                idempotent=False,
                default="fallback",
                cooldown=60.0,
            )
        )

    assert calls == 2  # Once per call, never retried.
    assert first == "fallback"
    assert second == "fallback"
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "TimeoutError()" in warnings[0].getMessage()
    assert warnings[0].exc_info is not None


def test_guild_logs_member_nickname_update_survives_unreachable_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database._DB_LOG_LAST_EMITTED.clear()
    monkeypatch.setattr("core.database.asyncio.sleep", _noop_sleep)

    class DeadPool:
        async def fetchrow(self, *_args: Any) -> Any:
            raise TimeoutError()

        async def expire_connections(self) -> None:
            return None

    bot = SimpleNamespace(
        db=DeadPool(),
        entitlements=EntitlementService(DeadPool()),
        get_guild=lambda _gid: None,
        send_log=_noop_async,
    )
    cog = GuildLogs(cast(Lucent, bot))

    before = SimpleNamespace(
        id=42,
        guild=SimpleNamespace(id=99),
        nick="old",
        mention="<@42>",
        __str__=lambda self: "User#0001",
    )
    after = SimpleNamespace(
        id=42,
        guild=SimpleNamespace(id=99),
        nick="new",
        mention="<@42>",
        __str__=lambda self: "User#0001",
    )

    # Should not raise TimeoutError into discord.py's on_member_update handler.
    asyncio.run(cog.member_nickname_update(cast(Any, before), cast(Any, after)))
    # Subsequent call hits short negative cache without querying DeadPool again.
    asyncio.run(cog.member_nickname_update(cast(Any, before), cast(Any, after)))


def test_guild_logs_config_cache_ttl_and_invalidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("core.database.asyncio.sleep", _noop_sleep)
    fetches = 0

    class FakePool:
        async def fetchrow(self, *_args: Any) -> dict[str, Any]:
            nonlocal fetches
            fetches += 1
            return {"log_channel_id": 123, "log_modules": ["all"]}

    channel = SimpleNamespace(id=123)
    # Make isinstance(channel, discord.TextChannel) False -> None is fine, we test DB fetch count.
    guild = SimpleNamespace(get_channel=lambda _cid: channel)
    bot = SimpleNamespace(db=FakePool(), get_guild=lambda _gid: guild)
    cog = GuildLogs(cast(Lucent, bot))

    asyncio.run(cog._guild_log_config(1))
    asyncio.run(cog._guild_log_config(1))
    assert fetches == 1

    cog.clear_config_cache(1)
    asyncio.run(cog._guild_log_config(1))
    assert fetches == 2


def test_role_menu_sync_loop_logs_repr_on_timeout_error(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database._DB_LOG_LAST_EMITTED.clear()
    monkeypatch.setattr("core.database.asyncio.sleep", _noop_sleep)

    class DeadPool:
        async def fetch(self, *_args: Any) -> Any:
            raise TimeoutError()

    cog: Any = RoleMenuEvents.__new__(RoleMenuEvents)
    cog.bot = SimpleNamespace(db=DeadPool())
    cog._last_sync_at = None

    # Initialize _last_sync_at, then trigger DB query failure.
    asyncio.run(cog.sync_updated_menus_once())
    with caplog.at_level(logging.WARNING, logger="bot"):
        asyncio.run(RoleMenuEvents._sync_updated_menus.coro(cog))

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings
    assert any("TimeoutError()" in r.getMessage() for r in warnings)
    assert any(r.exc_info is not None for r in warnings)


def test_startup_retries_and_continues_in_degraded_mode_when_db_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database._DB_LOG_LAST_EMITTED.clear()
    monkeypatch.setattr("core.database.asyncio.sleep", _noop_sleep)
    attempts = 0

    async def failing_pool() -> Any:
        nonlocal attempts
        attempts += 1
        raise asyncpg.CannotConnectNowError("database is unreachable")

    monkeypatch.setattr(database, "create_db_pool", failing_pool)

    pool = asyncio.run(database.connect_db_with_retry(attempts=3, base_delay=0.0))
    assert pool is None
    assert attempts == 3


async def _noop_sleep(_delay: float) -> None:
    return None


async def _noop_async(*_args: Any, **_kwargs: Any) -> None:
    return None
