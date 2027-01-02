"""Guild logging configuration backed by ``guild_config``."""

from __future__ import annotations

import time
from copy import deepcopy
from typing import Any

from core.database import run_with_db_retry

_CACHE_TTL_SECONDS = 30.0
_ERROR_CACHE_TTL_SECONDS = 30.0
_DB_ERROR = object()

LOG_MODULES = (
    "all",
    "antialt",
    "automod",
    "guild",
    "integrations",
    "invites",
    "joins",
    "member",
    "messages",
    "mod",
    "roles",
    "voice",
)


class LogService:
    """Read and update the shared per-guild log channel/module settings."""

    def __init__(self, pool: Any | None) -> None:
        self.db = pool
        self._cache: dict[int, dict[str, Any]] = {}
        self._cache_expires: dict[int, float] = {}

    def invalidate(self, guild_id: int | None = None) -> None:
        if guild_id is None:
            self._cache.clear()
            self._cache_expires.clear()
        else:
            self._cache.pop(guild_id, None)
            self._cache_expires.pop(guild_id, None)

    async def get(self, guild_id: int) -> dict[str, Any]:
        now = time.monotonic()
        if guild_id in self._cache and self._cache_expires.get(guild_id, 0.0) > now:
            return deepcopy(self._cache[guild_id])

        config: dict[str, Any] = {
            "guild_id": guild_id,
            "log_channel_id": None,
            "log_modules": ["all"],
        }
        if self.db is not None:
            row = await run_with_db_retry(
                lambda: self.db.fetchrow(
                    "SELECT guild_id, log_channel_id, log_modules FROM guild_config "
                    "WHERE guild_id=$1",
                    guild_id,
                ),
                pool=self.db,
                label=f"LogService.get (guild {guild_id})",
                default=_DB_ERROR,
            )
            if row is _DB_ERROR:
                fallback = (
                    deepcopy(self._cache[guild_id])
                    if guild_id in self._cache
                    else config
                )
                self._cache[guild_id] = deepcopy(fallback)
                self._cache_expires[guild_id] = (
                    time.monotonic() + _ERROR_CACHE_TTL_SECONDS
                )
                return fallback
            if row is not None:
                config["log_channel_id"] = row["log_channel_id"]
                config["log_modules"] = (
                    list(row["log_modules"])
                    if row["log_modules"] is not None
                    else ["all"]
                )

        self._cache[guild_id] = deepcopy(config)
        self._cache_expires[guild_id] = time.monotonic() + _CACHE_TTL_SECONDS
        return config

    async def get_channel_id(self, guild_id: int) -> int | None:
        return (await self.get(guild_id))["log_channel_id"]

    async def get_modules(self, guild_id: int) -> list[str]:
        return list((await self.get(guild_id))["log_modules"])

    async def is_enabled(self, guild_id: int, module: str) -> bool:
        """Return whether ``module`` (or ``all``) is enabled for ``guild_id``."""
        modules = {item.lower() for item in await self.get_modules(guild_id)}
        return "all" in modules or module.lower() in modules

    async def set_channel(
        self,
        guild_id: int,
        channel_id: int,
        *,
        modules: list[str] | None = None,
    ) -> dict[str, Any]:
        config: dict[str, Any] = {
            "guild_id": guild_id,
            "log_channel_id": channel_id,
            "log_modules": list(modules) if modules is not None else ["all"],
        }
        if self.db is not None:
            if modules is None:
                row = await self.db.fetchrow(
                    """INSERT INTO guild_config (guild_id, log_channel_id)
                       VALUES ($1, $2)
                       ON CONFLICT (guild_id) DO UPDATE
                       SET log_channel_id=EXCLUDED.log_channel_id,
                           updated_at=NOW()
                       RETURNING guild_id, log_channel_id, log_modules""",
                    guild_id,
                    channel_id,
                )
            else:
                row = await self.db.fetchrow(
                    """INSERT INTO guild_config (guild_id, log_channel_id, log_modules)
                       VALUES ($1, $2, $3::text[])
                       ON CONFLICT (guild_id) DO UPDATE
                       SET log_channel_id=EXCLUDED.log_channel_id,
                           log_modules=EXCLUDED.log_modules,
                           updated_at=NOW()
                       RETURNING guild_id, log_channel_id, log_modules""",
                    guild_id,
                    channel_id,
                    list(modules),
                )
            if row is not None:
                config["log_channel_id"] = row["log_channel_id"]
                config["log_modules"] = (
                    list(row["log_modules"])
                    if row["log_modules"] is not None
                    else ["all"]
                )
        self._cache[guild_id] = deepcopy(config)
        self._cache_expires[guild_id] = time.monotonic() + _CACHE_TTL_SECONDS
        return config

    async def set_modules(
        self, guild_id: int, modules: list[str] | str, *, validate: bool = True
    ) -> tuple[list[str], list[str]]:
        """Replace the enabled modules; return ``(enabled, disabled)``."""

        if isinstance(modules, str):
            selected = modules.replace(",", " ").split()
        else:
            selected = list(modules)

        normalized = [module.lower() for module in selected if module]
        if validate:
            for module in normalized:
                if module not in LOG_MODULES:
                    raise ValueError(f"Invalid logging module: {module}")
        normalized = list(dict.fromkeys(normalized))
        if "all" in normalized:
            normalized = ["all"]

        previous = set(await self.get_modules(guild_id))
        removed = (
            []
            if "all" in normalized or "all" in previous
            else sorted(previous - set(normalized))
        )

        config: dict[str, Any] = {
            "guild_id": guild_id,
            "log_channel_id": (
                self._cache[guild_id]["log_channel_id"]
                if guild_id in self._cache
                else None
            ),
            "log_modules": list(normalized),
        }
        if self.db is not None:
            row = await self.db.fetchrow(
                """INSERT INTO guild_config (guild_id, log_modules)
                   VALUES ($1, $2::text[])
                   ON CONFLICT (guild_id) DO UPDATE
                   SET log_modules=EXCLUDED.log_modules, updated_at=NOW()
                   RETURNING guild_id, log_channel_id, log_modules""",
                guild_id,
                normalized,
            )
            if row is not None:
                config["log_channel_id"] = row["log_channel_id"]
                config["log_modules"] = (
                    list(row["log_modules"])
                    if row["log_modules"] is not None
                    else []
                )
        self._cache[guild_id] = deepcopy(config)
        self._cache_expires[guild_id] = time.monotonic() + _CACHE_TTL_SECONDS
        return normalized, removed
