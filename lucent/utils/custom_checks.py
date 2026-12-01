"""Command checks for the Discord surface.

All tier resolution goes through :class:`core.entitlements.EntitlementService`;
no cog or utility keeps its own premium cache. Feature keys are defined once in
``core.entitlements`` so command gates and UI copy stay in sync.
"""

from __future__ import annotations

from discord.ext import commands
from discord.ext.commands import Context

from core.entitlements import (
    EntitlementService,
    Feature,
    Tier,
    feature_message,
    minimum_tier,
)
from utils.config import UPGRADE_URL


class PremiumCheck(commands.CheckFailure):
    """Raised when a command requires a higher entitlement tier."""


def premium(tier: Tier | Feature = Tier.PLUS):
    """Require at least ``tier`` for the current guild.

    A :class:`~core.entitlements.Feature` may be passed instead of a raw tier;
    its minimum tier is looked up from the central feature table.
    """

    if isinstance(tier, Feature):
        feature: Feature | None = tier
        required: Tier = minimum_tier(tier)
    else:
        feature = None
        required = tier

    async def predicate(ctx: Context) -> bool:
        if ctx.guild is None:
            raise commands.CheckFailure(
                f"{ctx.bot.no} This command can only be used in a server."
            )

        service = getattr(ctx.bot, "entitlements", None)
        if service is None:
            granted = Tier.FREE
        else:
            granted = await service.tier_for(ctx.guild.id)

        if granted >= required:
            return True

        message = (
            feature_message(feature, granted)
            if feature is not None
            else f"This is a {required.label} feature."
        )
        raise PremiumCheck(f"{ctx.bot.no} {message} [Upgrade]({UPGRADE_URL}).")

    return commands.check(predicate)


def requires(feature: Feature):
    """Require a named capability rather than a raw tier number."""
    return premium(feature)


async def is_premium_guild(pool, guild_id: int) -> bool:
    """Return whether a guild has any paid entitlement.

    Prefer the bot's entitlement service when available; this helper exists for
    non-application code paths that only hold a database pool. Resolution is
    delegated to the entitlement service so cancellation/period rules match.
    """

    tier = await EntitlementService(pool).fetch_tier(guild_id)
    return tier >= Tier.PLUS


def clear_tier_cache(guild_id: int | None = None) -> None:
    """Compatibility no-op; cache invalidation is owned by the service."""
