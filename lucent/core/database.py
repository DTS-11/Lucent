"""PostgreSQL connection management and ordered schema migrations.

Schema changes live in ``lucent/migrations/*.sql``. Each migration is applied once,
inside a transaction, and recorded in ``schema_migrations``. Startup does not
silently create or alter tables outside that ledger.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import asyncpg

from utils.config import PG_URL

_MIGRATION_FILE = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")
_MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
logger = logging.getLogger("bot.database")

_DB_LOG_LAST_EMITTED: dict[tuple[str, str], float] = {}
_DEFAULT_LOG_COOLDOWN_SECONDS = 60.0

TRANSIENT_DB_ERRORS: tuple[type[BaseException], ...] = (
    asyncpg.PostgresConnectionError,
    asyncpg.InterfaceError,
    asyncpg.CannotConnectNowError,
    OSError,
    TimeoutError,
)


def _uses_transaction_pooler(dsn: str) -> bool:
    """Return True when the DSN points at a PgBouncer/Supavisor transaction pooler."""
    parsed = urlparse(dsn)
    host = (parsed.hostname or "").lower()
    query = (parsed.query or "").lower()
    return (
        "-pooler." in host
        or ".pooler." in host
        or parsed.port in (6432, 6543)
        or "pgbouncer=true" in query
    )


def log_db_error(
    log: logging.Logger,
    label: str,
    exc: BaseException,
    *,
    cooldown: float = _DEFAULT_LOG_COOLDOWN_SECONDS,
) -> None:
    """Log one rate-limited warning with repr(exc) and exc_info when the DB is down."""
    key = (log.name, label)
    now = time.monotonic()
    last = _DB_LOG_LAST_EMITTED.get(key)
    if last is None or (now - last) >= cooldown:
        _DB_LOG_LAST_EMITTED[key] = now
        log.warning("%s: %r", label, exc, exc_info=exc)
    else:
        log.debug("%s (suppressed): %r", label, exc)


async def run_with_db_retry(
    operation: Callable[[], Awaitable[Any]],
    *,
    pool: Any = None,
    log: logging.Logger = logger,
    label: str,
    attempts: int = 3,
    base_delay: float = 0.5,
    idempotent: bool = True,
    default: Any = None,
    cooldown: float = _DEFAULT_LOG_COOLDOWN_SECONDS,
) -> Any:
    """Run an async DB operation, expiring stale pool connections and retrying transient errors.

    Non-idempotent writes (``idempotent=False``) are never retried after a
    connection drop because the server may have already committed the write.
    """
    max_attempts = max(1, attempts) if idempotent else 1

    for attempt in range(max_attempts):
        try:
            return await operation()
        except TRANSIENT_DB_ERRORS as exc:
            # Force the pool to drop any other half-open idle sockets before retrying.
            expire = getattr(pool, "expire_connections", None)
            if callable(expire):
                try:
                    await expire()
                except Exception:
                    pass

            if attempt + 1 < max_attempts:
                delay = base_delay * (2**attempt) + random.uniform(
                    0.0, base_delay * 0.5
                )
                log_db_error(
                    log,
                    f"Transient DB error in {label} (attempt {attempt + 1}/{max_attempts}); retrying",
                    exc,
                    cooldown=cooldown,
                )
                await asyncio.sleep(delay)
                continue

            suffix = (
                "failed after retry"
                if idempotent
                else "failed (non-idempotent, not retried)"
            )
            log_db_error(log, f"{label} {suffix}", exc, cooldown=cooldown)
            return default
        except Exception as exc:
            log.exception("%s failed: %r", label, exc)
            return default


async def create_db_pool() -> asyncpg.Pool:
    """Create the application connection pool tuned for mobile networks and poolers."""

    if not PG_URL:
        raise RuntimeError("PG_URL is not configured.")

    pool_kwargs: dict[str, Any] = {
        "min_size": 0,
        "max_size": 5,
        "timeout": 10.0,
        "command_timeout": 20.0,
        "max_inactive_connection_lifetime": 45.0,
        "server_settings": {"application_name": "lucent"},
    }
    if _uses_transaction_pooler(PG_URL):
        pool_kwargs["statement_cache_size"] = 0

    parsed = urlparse(PG_URL)
    host = (parsed.hostname or "").lower()
    if "sslmode=" not in (parsed.query or "").lower() and host not in {
        "localhost",
        "127.0.0.1",
        "::1",
    }:
        pool_kwargs["ssl"] = "require"

    return await asyncpg.create_pool(PG_URL, **pool_kwargs)


async def connect_db_with_retry(
    *,
    attempts: int = 4,
    base_delay: float = 1.0,
    max_delay: float = 15.0,
) -> asyncpg.Pool | None:
    """Create the DB pool and run migrations, retrying transient failures at startup.

    Returns ``None`` if the database remains unreachable after ``attempts`` so
    the bot can start in degraded mode and keep retrying in the background.
    """
    for attempt in range(max(1, attempts)):
        pool: asyncpg.Pool | None = None
        try:
            pool = await create_db_pool()
            await run_migrations(pool)
            return pool
        except TRANSIENT_DB_ERRORS as exc:
            if pool is not None:
                try:
                    await pool.close()
                except Exception:
                    pass
            if attempt + 1 < attempts:
                delay = min(max_delay, base_delay * (2**attempt)) + random.uniform(
                    0.0, base_delay * 0.5
                )
                logger.warning(
                    "Database unavailable at startup (attempt %s/%s); retrying in %.1fs: %r",
                    attempt + 1,
                    attempts,
                    delay,
                    exc,
                )
                await asyncio.sleep(delay)
                continue
            log_db_error(
                logger,
                "Database unavailable at startup; continuing in degraded mode",
                exc,
            )
            return None


def _migration_files() -> list[tuple[int, str, Path]]:
    if not _MIGRATIONS_DIR.is_dir():
        return []

    migrations: list[tuple[int, str, Path]] = []
    for path in sorted(_MIGRATIONS_DIR.glob("*.sql")):
        match = _MIGRATION_FILE.match(path.name)
        if match is None:
            raise RuntimeError(f"Invalid migration filename: {path.name}")
        migrations.append((int(match.group(1)), match.group(2), path))

    versions = [version for version, _, _ in migrations]
    if len(versions) != len(set(versions)):
        raise RuntimeError("Duplicate migration versions found")
    return migrations


async def applied_versions(pool: Any) -> set[int]:
    """Return the set of migration versions already applied."""

    rows = await pool.fetch("SELECT version FROM schema_migrations")
    return {int(row["version"]) for row in rows}


async def run_migrations(pool: Any) -> list[int]:
    """Apply pending migrations in order and return the versions applied."""

    await pool.execute(
        """CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )"""
    )

    applied = await applied_versions(pool)
    if not applied:
        # The first managed migration replaces a legacy schema. Preserve every
        # legacy object under an immutable archive name before it can run.
        await _archive_legacy_objects(pool)
    newly_applied: list[int] = []

    for version, name, path in _migration_files():
        if version in applied:
            continue

        sql = path.read_text(encoding="utf-8")
        async with pool.acquire() as connection:
            async with connection.transaction():
                await connection.execute(sql)
                await connection.execute(
                    "INSERT INTO schema_migrations (version, name) VALUES ($1, $2) "
                    "ON CONFLICT (version) DO NOTHING",
                    version,
                    name,
                )
        newly_applied.append(version)

    await _restore_legacy_data(pool)

    return newly_applied


_LEGACY_OBJECTS = (
    "subscriptions",
    "premium",
    "guild_config",
    "automation_config",
    "guild_logs",
    "logs_config",
    "automod",
    "antialt",
    "workflows",
    "workflow_definitions",
    "workflow_runs",
    "workflow_run_state",
    "tags",
    "role_menus",
    "role_menu_items",
    "moderation_cases",
    "moderation_case_edits",
    "warnlogs",
    "ticket_panels",
    "tickets",
    "ticket_logs",
    "embed_templates",
    "user_preferences",
    "user_timezone",
    "scheduled_tasks",
    "wordlists",
    "star_info",
    "afk",
    "auto_responders",
    "guild_themes",
    "join_automation",
    "prefix",
    "scheduled_messages",
    "star_config",
    "event_actions",
)


async def _archive_legacy_objects(pool: Any) -> None:
    async with pool.acquire() as connection:
        for name in _LEGACY_OBJECTS:
            kind = await connection.fetchval(
                "SELECT c.relkind FROM pg_class c WHERE c.relname=$1 AND c.relnamespace='public'::regnamespace",
                name,
            )
            archive = f"lucent_legacy_{name}_archive"
            if kind not in ("r", "p", "v", "m", "f"):
                continue
            exists = await connection.fetchval(
                "SELECT to_regclass($1) IS NOT NULL", f"public.{archive}"
            )
            if not exists:
                await connection.execute(
                    f'CREATE TABLE public."{archive}" AS SELECT * FROM public."{name}"'
                )


_LEGACY_TARGETS = {
    "guild_config": "guild_config",
    "automation_config": "automation_config",
    "guild_logs": "guild_config",
    "logs_config": "guild_config",
    "automod": "automation_config",
    "antialt": "automation_config",
    "workflows": "workflow_definitions",
    "workflow_definitions": "workflow_definitions",
    "workflow_runs": "workflow_runs",
    "workflow_run_state": "workflow_run_state",
    "tags": "tags",
    "role_menus": "role_menus",
    "role_menu_items": "role_menu_items",
    "moderation_cases": "moderation_cases",
    "moderation_case_edits": "moderation_case_edits",
    "embed_templates": "embed_templates",
    "ticket_panels": "ticket_panels",
    "tickets": "tickets",
    "user_preferences": "user_preferences",
    "user_timezone": "user_preferences",
    "scheduled_tasks": "scheduled_tasks",
    "wordlists": "wordlists",
    "star_info": "workflow_dedupe",
}


def _legacy_row_values(
    archive: str, target: str, columns: set[str], row: Any
) -> dict[str, Any]:
    """Map fields by their actual names, plus known legacy aliases only."""
    aliases: dict[str, str] = {}
    if target == "guild_config":
        aliases.update(channel_id="log_channel_id", modules="log_modules")
    if target == "subscriptions":
        aliases.update(user_id="owner_user_id", plan="tier")
    if target == "workflow_dedupe":
        aliases.update(user_msg_id="source_message_id", bot_msg_id="bot_message_id")
    values = {name: row[name] for name in columns if name in row}
    for old, new in aliases.items():
        if (
            old in columns
            and new not in values
            and new
            in {
                "log_channel_id",
                "log_modules",
                "owner_user_id",
                "tier",
                "source_message_id",
                "bot_message_id",
            }
        ):
            values[new] = values.pop(old, row[old])
    if archive in {"guild_logs", "logs_config"} and "log_modules" not in values:
        module = values.pop("module", None) or values.pop("log_type", None)
        if module:
            values["log_modules"] = [str(module)]
    if archive in {"automod", "antialt"}:
        guild_id = values.get("guild_id")
        config = values.get("config", values.get("settings"))
        if config is not None:
            section = "automod" if archive == "automod" else "antialt"
            values = {"guild_id": guild_id, section: config}
    if target == "workflow_definitions":
        values.setdefault("definition_id", uuid.uuid4())
        values.setdefault("schema_version", 1)
        values.setdefault("revision", 1)
        values.setdefault("description", "")
    return values


def normalize_legacy_tier(value: Any) -> int:
    """Map Free/Basic/Plus/Pro and their stored numbers to current tier IDs."""
    labels = {"free": 0, "basic": 1, "plus": 1, "pro": 2}
    if str(value).casefold() in labels:
        return labels[str(value).casefold()]
    try:
        numeric = int(value)
    except (TypeError, ValueError):
        return 0
    return 1 if numeric == 1 else (2 if numeric == 2 else 0)


async def _restore_legacy_data(pool: Any) -> None:
    """Restore compatible archived rows; leave unknown data in immutable archives."""
    async with pool.acquire() as connection:
        async with connection.transaction():
            if await connection.fetchval(
                "SELECT complete FROM legacy_restore_state WHERE migration_key=$1",
                "legacy-config-v1",
            ):
                return
            await _restore_legacy_subscriptions(connection)
            for archive, target in _LEGACY_TARGETS.items():
                archive = f"lucent_legacy_{archive}_archive"
                if not await connection.fetchval(
                    "SELECT to_regclass($1) IS NOT NULL", f"public.{archive}"
                ):
                    continue
                target_columns = {
                    r["column_name"]
                    for r in await connection.fetch(
                        "SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=$1",
                        target,
                    )
                }
                source_columns = {
                    r["column_name"]
                    for r in await connection.fetch(
                        "SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=$1",
                        archive,
                    )
                }
                json_columns = {
                    r["column_name"]
                    for r in await connection.fetch(
                        "SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=$1 AND data_type IN ('json','jsonb')",
                        target,
                    )
                }
                required = await connection.fetch(
                    "SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=$1 AND is_nullable='NO' AND column_default IS NULL AND is_identity='NO' AND is_generated='NEVER'",
                    target,
                )
                for row in await connection.fetch(f'SELECT * FROM public."{archive}"'):
                    values = _legacy_row_values(
                        archive.removeprefix("lucent_legacy_").removesuffix("_archive"),
                        target,
                        source_columns,
                        row,
                    )
                    values = {
                        key: value
                        for key, value in values.items()
                        if key in target_columns
                    }
                    malformed_json = False
                    for key in json_columns.intersection(values):
                        if isinstance(values[key], str):
                            try:
                                values[key] = json.loads(values[key])
                            except json.JSONDecodeError:
                                malformed_json = True
                                break
                    if malformed_json:
                        continue
                    # Legacy versions sometimes stored a one-module config table.
                    if target == "automation_config" and "guild_id" not in values:
                        continue
                    if target == "automation_config" and not any(
                        k in values for k in ("automod", "antialt", "safety")
                    ):
                        continue
                    if target == "workflow_definitions" and values.get(
                        "trigger_type"
                    ) not in {
                        "member_join",
                        "member_leave",
                        "message_create",
                        "message_edit",
                        "message_delete",
                        "reaction_add",
                        "role_update",
                        "schedule",
                        "safety_alert",
                        "moderation_event",
                        "ticket_created",
                    }:
                        continue
                    if target == "workflow_definitions":
                        from workflows.schema import (
                            WorkflowValidationError,
                            validate_workflow,
                        )

                        try:
                            validate_workflow(values, allow_row_fields=True)
                        except WorkflowValidationError as exc:
                            logger.info(
                                "Archived invalid legacy workflow from %s: %s",
                                archive,
                                exc,
                            )
                            continue
                    if any(r["column_name"] not in values for r in required):
                        continue
                    if not values:
                        continue
                    names = list(values)
                    placeholders = ",".join(f"${i}" for i in range(1, len(names) + 1))
                    quoted_names = ",".join(
                        '"' + name.replace('"', '""') + '"' for name in names
                    )
                    archive_name = archive.removeprefix("lucent_legacy_").removesuffix(
                        "_archive"
                    )
                    conflict = "ON CONFLICT DO NOTHING"
                    if target == "automation_config" and archive_name in {
                        "automod",
                        "antialt",
                    }:
                        section = archive_name
                        conflict = (
                            f"ON CONFLICT (guild_id) DO UPDATE SET {section}=CASE "
                            f"WHEN automation_config.{section}='{{}}'::jsonb THEN EXCLUDED.{section} "
                            f"ELSE automation_config.{section} END, updated_at=NOW()"
                        )
                    elif target == "guild_config" and archive_name in {
                        "guild_logs",
                        "logs_config",
                    }:
                        conflict = (
                            "ON CONFLICT (guild_id) DO UPDATE SET "
                            "log_channel_id=COALESCE(guild_config.log_channel_id,EXCLUDED.log_channel_id), "
                            "log_modules=ARRAY(SELECT DISTINCT unnest(guild_config.log_modules || EXCLUDED.log_modules)), "
                            "updated_at=NOW()"
                        )
                    query = f'INSERT INTO public."{target}" ({quoted_names}) VALUES ({placeholders}) {conflict}'
                    # Each row is isolated: a malformed obsolete row stays archived,
                    # while valid sibling rows are still restored.
                    try:
                        async with connection.transaction():
                            await connection.execute(
                                query, *(values[name] for name in names)
                            )
                    except Exception as exc:
                        logger.warning(
                            "Skipped legacy row from %s to %s: %s", archive, target, exc
                        )
                        continue
            for table, column in (
                ("embed_templates", "id"),
                ("role_menus", "id"),
                ("ticket_panels", "id"),
                ("tickets", "id"),
                ("workflow_definitions", "id"),
                ("moderation_case_edits", "edit_id"),
                ("wordlists", "id"),
            ):
                sequence = await connection.fetchval(
                    "SELECT pg_get_serial_sequence($1, $2)", table, column
                )
                if sequence:
                    await connection.execute(
                        f'SELECT setval($1::regclass, COALESCE((SELECT MAX("{column}") FROM "{table}"), 1), EXISTS(SELECT 1 FROM "{table}"))',
                        sequence,
                    )
            await connection.execute(
                "INSERT INTO legacy_restore_state(migration_key,complete) VALUES($1,TRUE) ON CONFLICT(migration_key) DO UPDATE SET complete=TRUE,updated_at=NOW()",
                "legacy-config-v1",
            )


async def _restore_legacy_subscriptions(connection: Any) -> None:
    """Import recognizable old billing rows without overwriting live state."""
    for archive in (
        "lucent_legacy_subscriptions_archive",
        "lucent_legacy_premium_archive",
    ):
        if not await connection.fetchval(
            "SELECT to_regclass($1) IS NOT NULL", f"public.{archive}"
        ):
            continue
        columns = {
            row["column_name"]
            for row in await connection.fetch(
                "SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=$1",
                archive,
            )
        }
        if not {"guild_id", "polar_subscription_id", "polar_customer_id"}.issubset(
            columns
        ):
            continue
        for row in await connection.fetch(f'SELECT * FROM public."{archive}"'):
            values = _legacy_row_values(archive, "subscriptions", columns, row)
            owner = values.get("owner_user_id") or row.get("user_id")
            tier = normalize_legacy_tier(values.get("tier", 0))
            status = str(row.get("status") or "active").casefold()
            status = (
                "cancelled"
                if status in ("cancelled", "canceled")
                else ("active" if status in ("active", "trialing") else "expired")
            )
            if (
                not owner
                or not row["guild_id"]
                or not row["polar_subscription_id"]
                or not row["polar_customer_id"]
            ):
                continue
            try:
                async with connection.transaction():
                    await connection.execute(
                        "INSERT INTO subscriptions (guild_id,owner_user_id,polar_subscription_id,polar_customer_id,tier,status,current_period_start,current_period_end,cancel_at_period_end) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9) ON CONFLICT DO NOTHING",
                        row["guild_id"],
                        owner,
                        str(row["polar_subscription_id"]),
                        str(row["polar_customer_id"]),
                        tier,
                        status,
                        row.get("current_period_start"),
                        row.get("current_period_end"),
                        bool(row.get("cancel_at_period_end", False)),
                    )
            except Exception as exc:
                logger.warning(
                    "Skipped legacy subscription row from %s: %s", archive, exc
                )


async def bootstrap_database(pool: Any) -> None:
    await run_migrations(pool)
