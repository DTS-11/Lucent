"""Centralised entitlement model, plan metadata and tier resolution.

This module deliberately has no Discord or bot imports so it can be used by
commands, services, workflow validation and future non-Discord integrations
without creating import cycles.

All feature gates and numeric quotas live here. Cogs should ask
:meth:`EntitlementService.has_feature` / :meth:`EntitlementService.get_limit`
rather than comparing raw tier integers.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass
from enum import Enum, IntEnum
from typing import Any

from core.database import run_with_db_retry

_DB_ERROR = object()
_ERROR_CACHE_TTL = datetime.timedelta(seconds=30)


class Tier(IntEnum):
    """Subscription tiers supported by the Discord engine."""

    FREE = 0
    PLUS = 1
    PRO = 2

    @property
    def label(self) -> str:
        """Customer-facing plan name without decoration."""
        return _PLAN_LABELS[self]

    @property
    def price_usd(self) -> int:
        """Monthly price in whole US dollars."""
        return _PLAN_PRICES[self]

    @property
    def tagline(self) -> str:
        return _PLAN_TAGLINES[self]

    @property
    def next(self) -> Tier | None:
        """The next paid tier, or ``None`` for the highest plan."""
        if self is Tier.FREE:
            return Tier.PLUS
        if self is Tier.PLUS:
            return Tier.PRO
        return None


class Feature(str, Enum):
    """Named capabilities that can be gated by plan."""

    WORKFLOWS_ACTIVE = "workflows.active"
    WORKFLOWS_ACTIONS = "workflows.actions"
    WORKFLOWS_ADVANCED_CONDITIONS = "workflows.advanced_conditions"
    WORKFLOWS_ADVANCED_ACTIONS = "workflows.advanced_actions"
    WORKFLOWS_FULL_CAPABILITIES = "workflows.full_capabilities"
    WORKFLOWS_HISTORY = "workflows.history"

    TAGS_MAX = "tags.max"

    ROLEMENUS_MAX = "rolemenus.max"
    ROLEMENUS_ADVANCED_CONFIGURATION = "rolemenus.advanced_configuration"
    ROLEMENUS_SELECTION_LIMITS = "rolemenus.selection_limits"

    AUTOMOD_MODULES = "automod.modules"
    AUTOMOD_ADVANCED_SETTINGS = "automod.advanced_settings"
    AUTOMOD_DECAY = "automod.decay"

    MODERATION_ADVANCED = "moderation.advanced"
    MODERATION_TEMPBAN = "moderation.tempban"

    PROTECTION_CORE = "protection.core"
    PROTECTION_ADVANCED = "protection.advanced"
    PROTECTION_LOCKDOWN = "protection.lockdown"

    ANALYTICS_ENABLED = "analytics.enabled"
    TICKETS_TRANSCRIPTS = "tickets.transcripts"
    LOGGING_ADVANCED = "logging.advanced"

    def __str__(self) -> str:
        return self.value


class Limit(str, Enum):
    """Named numeric quotas resolved through :class:`EntitlementService`."""

    WORKFLOWS_ACTIVE = "workflows.active"
    WORKFLOWS_ACTIONS = "workflows.actions"
    TAGS_MAX = "tags.max"
    TEMPLATES_MAX = "templates.max"
    ROLEMENUS_MAX = "rolemenus.max"
    AUTOMOD_MODULES = "automod.modules"
    AUTOMOD_THRESHOLDS = "automod.thresholds"

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True)
class Plan:
    """Display metadata for a single plan."""

    tier: Tier
    name: str
    price_usd: int
    tagline: str


PLANS: dict[Tier, Plan] = {
    Tier.FREE: Plan(Tier.FREE, "Free", 0, "Run your server with Lucent."),
    Tier.PLUS: Plan(Tier.PLUS, "Plus", 7, "Automate your growing server."),
    Tier.PRO: Plan(Tier.PRO, "Pro", 15, "Unlock the full Lucent experience."),
}

_PLAN_LABELS = {tier: plan.name for tier, plan in PLANS.items()}
_PLAN_PRICES = {tier: plan.price_usd for tier, plan in PLANS.items()}
_PLAN_TAGLINES = {tier: plan.tagline for tier, plan in PLANS.items()}

# A feature's value is the lowest tier that grants it. Free features are listed
# as well so callers never need to guess whether a key is valid.
FEATURE_TIERS: dict[Feature, Tier] = {
    Feature.WORKFLOWS_ACTIVE: Tier.FREE,
    Feature.WORKFLOWS_ACTIONS: Tier.FREE,
    Feature.WORKFLOWS_ADVANCED_CONDITIONS: Tier.PLUS,
    Feature.WORKFLOWS_ADVANCED_ACTIONS: Tier.PLUS,
    Feature.WORKFLOWS_FULL_CAPABILITIES: Tier.PRO,
    Feature.WORKFLOWS_HISTORY: Tier.PRO,
    Feature.TAGS_MAX: Tier.FREE,
    Feature.ROLEMENUS_MAX: Tier.FREE,
    Feature.ROLEMENUS_ADVANCED_CONFIGURATION: Tier.PLUS,
    Feature.ROLEMENUS_SELECTION_LIMITS: Tier.PRO,
    Feature.AUTOMOD_MODULES: Tier.PLUS,
    Feature.AUTOMOD_ADVANCED_SETTINGS: Tier.PLUS,
    Feature.AUTOMOD_DECAY: Tier.PRO,
    Feature.MODERATION_ADVANCED: Tier.PLUS,
    Feature.MODERATION_TEMPBAN: Tier.PRO,
    Feature.PROTECTION_CORE: Tier.FREE,
    Feature.PROTECTION_ADVANCED: Tier.PLUS,
    Feature.PROTECTION_LOCKDOWN: Tier.PRO,
    Feature.ANALYTICS_ENABLED: Tier.PRO,
    Feature.TICKETS_TRANSCRIPTS: Tier.PLUS,
    Feature.LOGGING_ADVANCED: Tier.PLUS,
}

# ``None`` means "no plan-level cap". The workflow action cap for Pro is an
# absolute schema safety limit, not an arbitrary plan number.
_LIMIT_VALUES: dict[Limit, dict[Tier, int | None]] = {
    Limit.WORKFLOWS_ACTIVE: {
        Tier.FREE: 5,
        Tier.PLUS: 25,
        Tier.PRO: None,
    },
    Limit.WORKFLOWS_ACTIONS: {
        Tier.FREE: 2,
        Tier.PLUS: 5,
        Tier.PRO: 20,
    },
    Limit.TAGS_MAX: {
        Tier.FREE: 25,
        Tier.PLUS: 50,
        Tier.PRO: 250,
    },
    Limit.TEMPLATES_MAX: {
        Tier.FREE: 3,
        Tier.PLUS: 15,
        Tier.PRO: 100,
    },
    Limit.ROLEMENUS_MAX: {
        Tier.FREE: 3,
        Tier.PLUS: 15,
        Tier.PRO: 100,
    },
    Limit.AUTOMOD_MODULES: {
        Tier.FREE: 1,
        Tier.PLUS: None,
        Tier.PRO: None,
    },
    Limit.AUTOMOD_THRESHOLDS: {
        Tier.FREE: 1,
        Tier.PLUS: None,
        Tier.PRO: None,
    },
}

# Polar's cancellation is a scheduled change: paid access lasts until the end
# of the current billing period. "canceled" is accepted for Polar's spelling.
_ACTIVE_STATUSES = frozenset({"active", "cancelled", "canceled", "trialing"})

# Billing updates are mirrored into the database by an external sync job. Cap
# how long a stale tier can survive in memory when no invalidation is possible.
TIER_CACHE_TTL = datetime.timedelta(minutes=5)


def plan(tier: Tier) -> Plan:
    """Return the display metadata for *tier*."""
    try:
        return PLANS[Tier(tier)]
    except (TypeError, ValueError):
        return PLANS[Tier.FREE]


def minimum_tier(feature: Feature | str) -> Tier:
    """Return the lowest tier that grants *feature* (unknown → Pro)."""
    try:
        key = feature if isinstance(feature, Feature) else Feature(feature)
    except ValueError:
        return Tier.PRO
    return FEATURE_TIERS[key]


def limit_for_tier(limit: Limit | str, tier: Tier) -> int | None:
    """Return the numeric cap for *limit* at *tier*."""
    try:
        key = limit if isinstance(limit, Limit) else Limit(limit)
    except ValueError:
        return None
    return _LIMIT_VALUES[key].get(Tier(tier))


# Only these caps come from a hard workflow schema limit; the rest are plan
# quotas that happen to be reached at the top tier.
_SCHEMA_CAP_LIMITS = frozenset({Limit.WORKFLOWS_ACTIONS})

_LIMIT_LABELS: dict[Limit, str] = {
    Limit.WORKFLOWS_ACTIVE: "active workflows",
    Limit.WORKFLOWS_ACTIONS: "actions per workflow",
    Limit.TAGS_MAX: "tags",
    Limit.TEMPLATES_MAX: "embed templates",
    Limit.ROLEMENUS_MAX: "role menus",
    Limit.AUTOMOD_MODULES: "automod modules",
    Limit.AUTOMOD_THRESHOLDS: "warn thresholds",
}


def upgrade_tier(gate: Feature | Limit | str, tier: Tier) -> Tier | None:
    """Return the cheapest higher tier that improves *gate*.

    Used by upgrade copy so it never hardcodes the next plan name.
    """
    tier = Tier(tier)
    if isinstance(gate, Feature):
        required = minimum_tier(gate)
    elif isinstance(gate, Limit):
        current = limit_for_tier(gate, tier)
        required = next(
            (
                candidate
                for candidate in Tier
                if candidate > tier
                and _is_better_limit(current, limit_for_tier(gate, candidate))
            ),
            None,
        )
    else:
        if gate in Feature._value2member_map_:
            required = minimum_tier(gate)
        elif gate in Limit._value2member_map_:
            current = limit_for_tier(gate, tier)
            required = next(
                (
                    candidate
                    for candidate in Tier
                    if candidate > tier
                    and _is_better_limit(current, limit_for_tier(gate, candidate))
                ),
                None,
            )
        else:
            return None

    if required is None or required <= tier:
        return None
    return required


def _is_better_limit(current: int | None, candidate: int | None) -> bool:
    if current is None:
        return False
    return candidate is None or candidate > current


def _limit_value(value: int | None) -> str:
    return "unlimited" if value is None else str(value)


def quota_message(limit: Limit, tier: Tier, *, used: int | None = None) -> str:
    """Build a concise, consistent upgrade prompt at a quota boundary."""

    label = _LIMIT_LABELS[limit]
    current = limit_for_tier(limit, tier)
    current_line = f"{plan(tier).name}: {_limit_value(current)} {label}"
    if used is not None:
        header = f"You've reached your {label} limit ({used} used)."
    else:
        header = f"You've reached your {plan(tier).name} {label} limit."

    next_tier = upgrade_tier(limit, tier)
    if next_tier is None:
        if current is None:
            note = "There is no plan-level cap."
        elif limit in _SCHEMA_CAP_LIMITS:
            note = "This is the schema safety cap."
        else:
            note = "This is the highest plan's limit."
        return f"{header}\n{current_line}. {note}"

    next_value = limit_for_tier(limit, next_tier)
    return (
        f"{header}\n{current_line}\n"
        f"{plan(next_tier).name}: {_limit_value(next_value)} {label}\n"
        f"Upgrade to {plan(next_tier).name} to create more."
    )


def feature_message(feature: Feature, tier: Tier) -> str:
    """Build a concise upgrade prompt for a plan-only capability."""

    required = minimum_tier(feature)
    name = plan(required).name
    return (
        f"This is a {name} feature. "
        f"{plan(tier).name} includes the core Lucent experience; "
        f"upgrade to {name} to unlock it."
    )


def _row_value(row: Any, key: str, default: Any = None) -> Any:
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def tier_from_row(row: Any) -> Tier:
    """Resolve a subscription row without any I/O.

    Missing, malformed, expired and cancelled-past-period rows all fall back
    to Free. A cancellation inside the paid period still grants entitlement.
    """
    if row is None:
        return Tier.FREE

    status = str(_row_value(row, "status") or "").lower()
    if status not in _ACTIVE_STATUSES:
        return Tier.FREE

    period_end = _row_value(row, "current_period_end")
    if isinstance(period_end, str):
        try:
            period_end = datetime.datetime.fromisoformat(
                period_end.replace("Z", "+00:00")
            )
        except ValueError:
            period_end = None
    if isinstance(period_end, datetime.datetime) and period_end.tzinfo is None:
        period_end = period_end.replace(tzinfo=datetime.timezone.utc)
    elif period_end is not None and not isinstance(period_end, datetime.datetime):
        return Tier.FREE
    if status in ("cancelled", "canceled"):
        # A cancellation only ends entitlement when the paid period ends.
        if period_end is None:
            return Tier.FREE
    now = datetime.datetime.now(datetime.timezone.utc)
    if period_end is not None and period_end <= now:
        return Tier.FREE

    try:
        return Tier(int(_row_value(row, "tier")))
    except (TypeError, ValueError):
        return Tier.FREE


class EntitlementService:
    """Resolve guild entitlements through a single cached code path.

    ``pool`` may be ``None`` in offline tests; in that case every guild is Free.
    Cached values are keyed by guild ID and can be invalidated after a
    subscription change. Billing updates made outside the bot (there is no
    webhook yet) become visible after ``TIER_CACHE_TTL`` at the latest.
    """

    def __init__(self, pool: Any | None = None) -> None:
        self.pool = pool
        self._tier_cache: dict[int, Tier] = {}
        self._tier_cache_expires: dict[int, datetime.datetime] = {}

    async def fetch_tier(self, guild_id: int) -> Tier:
        """Read and resolve a tier directly, bypassing the cache."""
        if self.pool is None:
            return Tier.FREE
        row = await self.pool.fetchrow(
            "SELECT tier, status, current_period_end FROM subscriptions "
            "WHERE guild_id=$1",
            guild_id,
        )
        return tier_from_row(row)

    async def tier_for(self, guild_id: int) -> Tier:
        now = datetime.datetime.now(datetime.timezone.utc)
        cached = self._tier_cache.get(guild_id)
        expires = self._tier_cache_expires.get(guild_id)
        if cached is not None and expires is not None and expires > now:
            return cached

        if self.pool is None:
            return Tier.FREE

        tier = await run_with_db_retry(
            lambda: self.fetch_tier(guild_id),
            pool=self.pool,
            label=f"Entitlement tier lookup (guild {guild_id})",
            default=_DB_ERROR,
        )
        if tier is _DB_ERROR:
            fallback = cached if cached is not None else Tier.FREE
            self._tier_cache[guild_id] = fallback
            self._tier_cache_expires[guild_id] = now + _ERROR_CACHE_TTL
            return fallback

        self._tier_cache[guild_id] = tier
        self._tier_cache_expires[guild_id] = now + TIER_CACHE_TTL
        return tier

    async def has(self, guild_id: int, required: Tier) -> bool:
        return await self.tier_for(guild_id) >= required

    async def has_feature(self, guild_id: int, feature: Feature | str) -> bool:
        """Whether *feature* is available to this guild."""
        return await self.has(guild_id, minimum_tier(feature))

    async def get_limit(self, guild_id: int, limit: Limit | str) -> int | None:
        """Resolve a numeric quota for this guild (``None`` = unlimited)."""
        return limit_for_tier(limit, await self.tier_for(guild_id))

    async def require_tier(self, guild_id: int, required: Tier) -> bool:
        """Return whether the guild meets *required* (for explicit checks)."""
        return await self.has(guild_id, required)

    async def require_feature(self, guild_id: int, feature: Feature | str) -> bool:
        """Return whether the guild may use *feature*."""
        return await self.has_feature(guild_id, feature)

    def invalidate(self, guild_id: int | None = None) -> None:
        if guild_id is None:
            self._tier_cache.clear()
            self._tier_cache_expires.clear()
        else:
            self._tier_cache.pop(guild_id, None)
            self._tier_cache_expires.pop(guild_id, None)
