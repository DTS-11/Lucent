"""Central configuration for AutoMod, Anti-Alt and safety rules.

The command surface, event listeners and workflow engine all read protection
settings through this module. Thresholds and action defaults live here so no
listener carries a private copy of the numbers.
"""

from __future__ import annotations

import ast
import json
import time
from copy import deepcopy

_CACHE_TTL_SECONDS = 30.0
_ERROR_CACHE_TTL_SECONDS = 30.0
_DB_ERROR = object()
from typing import Any, Callable

from core.database import run_with_db_retry
from core.entitlements import (
    EntitlementService,
    Feature,
    Limit,
    Tier,
    limit_for_tier,
    minimum_tier,
)

FREE_MODULES = (
    "banned_words",
    "all_caps",
    "message_spam",
    "invites",
    "mass_mentions",
    "emoji_spam",
    "zalgo_text",
)
PLUS_MODULES = (
    "newline_spam",
    "repeated_chars",
    "scam_links",
    "username_filter",
    "default_avatar",
)
# Raid detection drives a server-wide lockdown, so it belongs to the full
# protection toolkit rather than the growing-server plan.
PRO_MODULES = ("join_rate",)
ALL_MODULES = FREE_MODULES + PLUS_MODULES + PRO_MODULES

# Metadata modules use Discord event metadata. Content modules scan message
# content; the bot requests Message Content Intent in its gateway configuration.
METADATA_MODULES = frozenset(
    {"message_spam", "mass_mentions", "username_filter", "default_avatar", "join_rate"}
)

CONTENT_MODULES = frozenset(
    {
        "banned_words",
        "scam_links",
        "all_caps",
        "invites",
        "emoji_spam",
        "zalgo_text",
        "newline_spam",
        "repeated_chars",
    }
)

PRO_ACTIONS = frozenset({"tempban", "role_add", "role_remove"})
PRO_SETTINGS = frozenset({"lockdown_minutes"})
MODULE_TIERS: dict[str, Tier] = {
    **{module: minimum_tier(Feature.PROTECTION_CORE) for module in FREE_MODULES},
    **{module: minimum_tier(Feature.AUTOMOD_MODULES) for module in PLUS_MODULES},
    **{module: minimum_tier(Feature.PROTECTION_LOCKDOWN) for module in PRO_MODULES},
}

MODULE_DESCRIPTIONS = {
    "banned_words": "Scan messages for configured banned words",
    "all_caps": "Detect excessive capital letters",
    "message_spam": "Purge rapid repeated messages from one user",
    "invites": "Detect Discord invite links",
    "mass_mentions": "Delete messages with excessive @mentions",
    "emoji_spam": "Detect excessive emoji in message content",
    "zalgo_text": "Detect Zalgo and combining-mark spam",
    "newline_spam": "Detect excessive line breaks  [Plus]",
    "repeated_chars": "Detect repeated-character spam  [Plus]",
    "scam_links": "Detect known scam and phishing links  [Plus]",
    "username_filter": "Kick members with banned names or staff impersonation  [Plus]",
    "default_avatar": "Act on members who join with no avatar  [Plus]",
    "join_rate": "Detect mass joins and trigger auto-lockdown  [Pro]",
}

DEFAULT_MODULE_SETTINGS: dict[str, dict[str, Any]] = {
    "banned_words": {"words": []},
    "all_caps": {"threshold": 70, "min_length": 8},
    "message_spam": {"threshold": 5, "window_seconds": 6},
    "invites": {"whitelist": []},
    "mass_mentions": {"threshold": 4},
    "emoji_spam": {"threshold": 10},
    "zalgo_text": {},
    "newline_spam": {"threshold": 10},
    "repeated_chars": {"threshold": 15},
    "scam_links": {},
    "username_filter": {"impersonation_check": True, "similarity": 0.85},
    "default_avatar": {"action": "restrict"},
    "join_rate": {"threshold": 10, "window_seconds": 30, "lockdown_minutes": 15},
}

DEFAULT_AUTOMOD: dict[str, Any] = {
    "enabled": False,
    "thresholds": [],
    "overrides": {},
    "warn_decay_days": 0,
}
DEFAULT_ANTIALT: dict[str, Any] = {
    "enabled": False,
    "level": 1,
    "min_age": 7,
    "restricted_role": None,
}
DEFAULT_SAFETY: dict[str, Any] = {}

DEFAULT_THRESHOLD_SETTINGS: dict[str, Any] = {
    "duration": 3600,
    "unban_days": 1,
}

ANTIALT_LEVELS = {
    1: (
        "🚫",
        "Restrict",
        "Add the restricted role — user can't send messages or react.",
    ),
    2: ("👞", "Kick", "Kick the suspect. If they rejoin, they're kicked again."),
    3: ("🔨", "Ban", "Permanently ban the suspect."),
}

_SECTION_COLUMNS = {
    "automod": "automod",
    "antialt": "antialt",
    "safety": "safety",
}
_SECTION_DEFAULTS = {
    "automod": DEFAULT_AUTOMOD,
    "antialt": DEFAULT_ANTIALT,
    "safety": DEFAULT_SAFETY,
}


def module_defaults(module: str) -> dict[str, Any]:
    """Return a copy of the configured defaults for *module*."""

    return deepcopy(DEFAULT_MODULE_SETTINGS.get(module, {}))


def default_module_config(modules: tuple[str, ...] | list[str]) -> dict[str, Any]:
    """Build the initial module map used when AutoMod is enabled."""

    return {module: {"enabled": True, **module_defaults(module)} for module in modules}


def is_module_enabled(
    config: dict[str, Any], module: str, channel_id: int | None = None
) -> bool:
    """Resolve a module toggle, with channel overrides taking precedence."""

    if channel_id is not None:
        overrides = config.get("overrides") or {}
        override = (
            overrides.get(str(channel_id)) if isinstance(overrides, dict) else None
        )
        if isinstance(override, dict) and module in override:
            value = override[module]
            return (
                bool(value) if isinstance(value, bool) else bool(value.get("enabled"))
            )

    value = config.get(module, {})
    if isinstance(value, bool):
        return value
    if isinstance(value, dict):
        return bool(value.get("enabled", False))
    return False


def enabled_modules(config: dict[str, Any]) -> list[str]:
    """Return the ordered list of globally enabled AutoMod modules."""

    return [module for module in ALL_MODULES if is_module_enabled(config, module)]


def _parse_jsonb(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return deepcopy(value)
    current: Any = value
    for _ in range(2):
        if isinstance(current, (str, bytes, bytearray)):
            try:
                current = json.loads(current)
            except (TypeError, ValueError):
                try:
                    current = ast.literal_eval(
                        current.decode("utf-8", "replace")
                        if isinstance(current, (bytes, bytearray))
                        else current
                    )
                except (ValueError, SyntaxError):
                    return {}
        else:
            break
    if isinstance(current, dict):
        return current
    return {}


def _normalize(section: str, config: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = deepcopy(_SECTION_DEFAULTS.get(section, {}))
    result.update(deepcopy(config))

    if section == "automod":
        for module in ALL_MODULES:
            value = result.get(module, {})
            if not isinstance(value, dict):
                value = {"enabled": bool(value)}
            result[module] = {**module_defaults(module), **value}
        bounds = {
            ("all_caps", "threshold"): (50, 100),
            ("all_caps", "min_length"): (1, 500),
            ("message_spam", "threshold"): (2, 100),
            ("message_spam", "window_seconds"): (1, 300),
            ("mass_mentions", "threshold"): (2, 100),
            ("emoji_spam", "threshold"): (2, 100),
            ("newline_spam", "threshold"): (2, 100),
            ("repeated_chars", "threshold"): (2, 200),
            ("join_rate", "threshold"): (3, 10000),
            ("join_rate", "window_seconds"): (1, 600),
            ("join_rate", "lockdown_minutes"): (1, 1440),
        }
        for (module, key), (low, high) in bounds.items():
            try:
                raw = int(
                    result[module].get(key, module_defaults(module).get(key, low))
                )
            except (TypeError, ValueError):
                raw = int(module_defaults(module).get(key, low))
            result[module][key] = min(high, max(low, raw))
        try:
            similarity = float(result["username_filter"].get("similarity", 0.85))
        except (TypeError, ValueError):
            similarity = 0.85
        result["username_filter"]["similarity"] = min(1.0, max(0.5, similarity))
        if result["default_avatar"].get("action") not in {"restrict", "kick", "ban"}:
            result["default_avatar"]["action"] = "restrict"
        custom_words = result["banned_words"].get("words", [])
        result["banned_words"]["words"] = (
            [
                str(word).strip()[:100]
                for word in custom_words
                if isinstance(word, str) and word.strip()
            ][:100]
            if isinstance(custom_words, list)
            else []
        )
        thresholds = result.get("thresholds")
        clean_thresholds: list[dict[str, Any]] = []
        if isinstance(thresholds, list):
            for entry in thresholds:
                if not isinstance(entry, dict):
                    continue
                try:
                    warns = int(entry.get("warns", 0))
                except (TypeError, ValueError):
                    continue
                if warns < 1:
                    continue
                clean_entry = dict(entry)
                clean_entry["warns"] = warns
                clean_thresholds.append(clean_entry)
        result["thresholds"] = clean_thresholds
        overrides = result.get("overrides")
        result["overrides"] = (
            {str(k): v for k, v in overrides.items() if isinstance(v, dict)}
            if isinstance(overrides, dict)
            else {}
        )
        try:
            result["warn_decay_days"] = min(
                3650, max(0, int(result.get("warn_decay_days") or 0))
            )
        except (TypeError, ValueError):
            result["warn_decay_days"] = 0
        result["enabled"] = bool(result.get("enabled"))
    elif section == "antialt":
        try:
            result["min_age"] = min(36500, max(1, int(result.get("min_age") or 1)))
        except (TypeError, ValueError):
            result["min_age"] = DEFAULT_ANTIALT["min_age"]
        try:
            result["level"] = min(3, max(1, int(result.get("level") or 1)))
        except (TypeError, ValueError):
            result["level"] = DEFAULT_ANTIALT["level"]
        result["enabled"] = bool(result.get("enabled"))
    return result


class ProtectionService:
    """Read/write ``automation_config`` with one set of validated defaults."""

    def __init__(
        self,
        pool: Any | None,
        entitlements: EntitlementService | None = None,
    ) -> None:
        self.db = pool
        self.entitlements = entitlements
        self._cache: dict[tuple[int, str], dict[str, Any]] = {}
        self._cache_expires: dict[tuple[int, str], float] = {}

    def invalidate(self, guild_id: int | None = None) -> None:
        if guild_id is None:
            self._cache.clear()
            self._cache_expires.clear()
        else:
            for key in [key for key in self._cache if key[0] == guild_id]:
                self._cache.pop(key, None)
                self._cache_expires.pop(key, None)

    async def is_configured(self, guild_id: int, section: str) -> bool:
        """Whether the guild has any automation config persisted."""

        column = _SECTION_COLUMNS.get(section)
        if column is None or self.db is None:
            return False
        return bool(
            await self.db.fetchval(
                f"SELECT EXISTS(SELECT 1 FROM automation_config "
                f"WHERE guild_id=$1 AND {column} <> '{{}}'::jsonb)",
                guild_id,
            )
        )

    async def tier_for(self, guild_id: int) -> Tier:
        if self.entitlements is not None:
            return await self.entitlements.tier_for(guild_id)
        if self.db is None:
            return Tier.FREE
        return await EntitlementService(self.db).fetch_tier(guild_id)

    @staticmethod
    def required_tier(module: str, setting: str | None = None) -> Tier:
        if setting in PRO_SETTINGS:
            return minimum_tier(Feature.PROTECTION_LOCKDOWN)
        return MODULE_TIERS.get(module, minimum_tier(Feature.AUTOMOD_MODULES))

    async def get(self, guild_id: int, section: str = "automod") -> dict[str, Any]:
        if section not in _SECTION_COLUMNS:
            raise ValueError(f"Unknown protection section: {section}")
        key = (guild_id, section)
        now = time.monotonic()
        cached = self._cache.get(key)
        if cached is not None and self._cache_expires.get(key, 0.0) > now:
            return deepcopy(cached)

        config: dict[str, Any] = {}
        if self.db is not None:
            row = await run_with_db_retry(
                lambda: self.db.fetchrow(
                    "SELECT automod, antialt, safety FROM automation_config "
                    "WHERE guild_id=$1",
                    guild_id,
                ),
                pool=self.db,
                label=f"ProtectionService.get (guild {guild_id}, {section})",
                default=_DB_ERROR,
            )
            if row is _DB_ERROR:
                fallback = (
                    deepcopy(cached)
                    if cached is not None
                    else _normalize(section, config)
                )
                self._cache[key] = deepcopy(fallback)
                self._cache_expires[key] = time.monotonic() + _ERROR_CACHE_TTL_SECONDS
                return fallback
            if row is not None:
                config = _parse_jsonb(row[section])

        normalized = _normalize(section, config)
        self._cache[key] = deepcopy(normalized)
        self._cache_expires[key] = time.monotonic() + _CACHE_TTL_SECONDS
        return normalized

    async def set(
        self, guild_id: int, section: str, config: dict[str, Any]
    ) -> dict[str, Any]:
        column = _SECTION_COLUMNS.get(section)
        if column is None:
            raise ValueError(f"Unknown protection section: {section}")

        normalized = _normalize(section, config)
        if self.db is not None:
            await self.db.execute(
                f"""INSERT INTO automation_config (guild_id, {column}, version)
                    VALUES ($1, $2::jsonb, 1)
                    ON CONFLICT (guild_id) DO UPDATE
                    SET {column}=EXCLUDED.{column},
                        version=automation_config.version + 1,
                        updated_at=NOW()""",
                guild_id,
                json.dumps(normalized, default=str),
            )
        self.invalidate(guild_id)
        key = (guild_id, section)
        self._cache[key] = deepcopy(normalized)
        self._cache_expires[key] = time.monotonic() + _CACHE_TTL_SECONDS
        return normalized

    async def update(
        self,
        guild_id: int,
        section: str,
        mutate: Callable[[dict[str, Any]], None | dict[str, Any]],
    ) -> dict[str, Any]:
        """Transactional read-modify-write helper that avoids lost updates."""

        column = _SECTION_COLUMNS.get(section)
        if column is None:
            raise ValueError(f"Unknown protection section: {section}")

        if self.db is not None and hasattr(self.db, "acquire"):
            async with self.db.acquire() as connection:
                async with connection.transaction():
                    raw = await connection.fetchval(
                        f"SELECT {column} FROM automation_config "
                        "WHERE guild_id=$1 FOR UPDATE",
                        guild_id,
                    )
                    config = _normalize(section, _parse_jsonb(raw))
                    result = mutate(config)
                    if isinstance(result, dict):
                        config = result
                    normalized = _normalize(section, config)
                    await connection.execute(
                        f"""INSERT INTO automation_config (guild_id, {column}, version)
                            VALUES ($1, $2::jsonb, 1)
                            ON CONFLICT (guild_id) DO UPDATE
                            SET {column}=EXCLUDED.{column},
                                version=automation_config.version + 1,
                                updated_at=NOW()""",
                        guild_id,
                        json.dumps(normalized, default=str),
                    )
            self.invalidate(guild_id)
            key = (guild_id, section)
            self._cache[key] = deepcopy(normalized)
            self._cache_expires[key] = time.monotonic() + _CACHE_TTL_SECONDS
            return normalized

        config = await self.get(guild_id, section)
        result = mutate(config)
        if isinstance(result, dict):
            config = result
        return await self.set(guild_id, section, config)

    async def automod(self, guild_id: int) -> dict[str, Any]:
        return await self.get(guild_id, "automod")

    async def antialt(self, guild_id: int) -> dict[str, Any]:
        return await self.get(guild_id, "antialt")

    async def safety(self, guild_id: int) -> dict[str, Any]:
        return await self.get(guild_id, "safety")

    async def set_automod(self, guild_id: int, config: dict[str, Any]) -> None:
        await self.set(guild_id, "automod", config)

    async def set_antialt(self, guild_id: int, config: dict[str, Any]) -> None:
        await self.set(guild_id, "antialt", config)

    async def set_safety(self, guild_id: int, config: dict[str, Any]) -> None:
        await self.set(guild_id, "safety", config)

    async def automod_enabled(self, guild_id: int) -> bool:
        return bool((await self.automod(guild_id)).get("enabled"))

    async def antialt_enabled(self, guild_id: int) -> bool:
        return bool((await self.antialt(guild_id)).get("enabled"))

    async def thresholds(self, guild_id: int) -> list[dict[str, Any]]:
        thresholds = (await self.automod(guild_id)).get("thresholds") or []
        valid: list[dict[str, Any]] = []
        for entry in thresholds:
            if not isinstance(entry, dict):
                continue
            try:
                int(entry.get("warns", 0))
            except (TypeError, ValueError):
                continue
            valid.append(entry)
        return sorted(valid, key=lambda entry: int(entry.get("warns", 0)))

    async def warn_decay_days(self, guild_id: int) -> int:
        return int((await self.automod(guild_id)).get("warn_decay_days") or 0)

    async def module_settings(
        self, guild_id: int, module: str, channel_id: int | None = None
    ) -> dict[str, Any]:
        config = await self.automod(guild_id)
        settings = deepcopy(module_defaults(module))
        settings.update(config.get(module) or {})
        if channel_id is not None:
            overrides = config.get("overrides") or {}
            override = overrides.get(str(channel_id)) or {}
            if isinstance(override, dict) and isinstance(override.get(module), dict):
                settings.update(override[module])
        return settings

    async def module_enabled(
        self, guild_id: int, module: str, channel_id: int | None = None
    ) -> bool:
        return is_module_enabled(await self.automod(guild_id), module, channel_id)

    async def detect_rules(
        self,
        guild_id: int,
        channel_id: int | None = None,
        *,
        can_read_message_content: bool = True,
        tier: Tier | None = None,
    ) -> list[tuple[str, dict[str, Any]]]:
        """Return the active detection rules and their resolved settings.

        Content scanners are omitted when the Message Content intent is
        unavailable, and plan limits (module tier, Free active-module cap, and
        Plus-only per-channel overrides) are enforced without deleting stored
        configuration so upgrades restore previous settings cleanly.
        """

        config = await self.automod(guild_id)
        if not config.get("enabled"):
            return []
        resolved_tier = tier if tier is not None else await self.tier_for(guild_id)
        allow_overrides = resolved_tier >= Tier.PLUS
        effective_channel_id = channel_id if allow_overrides else None
        module_cap = limit_for_tier(Limit.AUTOMOD_MODULES, resolved_tier)
        rules: list[tuple[str, dict[str, Any]]] = []
        for module in ALL_MODULES:
            if resolved_tier < self.required_tier(module):
                continue
            if module in CONTENT_MODULES and not can_read_message_content:
                continue
            if not is_module_enabled(config, module, effective_channel_id):
                continue
            settings = deepcopy(module_defaults(module))
            settings.update(config.get(module) or {})
            if allow_overrides and channel_id is not None:
                overrides = config.get("overrides") or {}
                override = overrides.get(str(channel_id)) or {}
                if isinstance(override, dict) and isinstance(
                    override.get(module), dict
                ):
                    settings.update(override[module])
            rules.append((module, settings))
            if module_cap is not None and len(rules) >= module_cap:
                break
        return rules
