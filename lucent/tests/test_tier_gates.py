"""Feature gates and user-facing tier copy for the Free/Plus/Pro model."""

from __future__ import annotations

import asyncio
import datetime

import pytest
from discord.ext import commands

from cogs.help import _plan_comparison, _plan_overview
from cogs.setup import _plan_line, _usage_lines
from core.entitlements import EntitlementService, Feature, Limit, Tier
from utils.config import UPGRADE_URL
from utils.custom_checks import (
    PremiumCheck,
    is_premium_guild,
    premium,
    requires,
)

FUTURE = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1)
PAST = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)


class FakePool:
    def __init__(self, row: dict | None) -> None:
        self.row = row

    async def fetchrow(self, *args):  # noqa: ANN002, ANN201
        return self.row


class _Guild:
    id = 7


class _Bot:
    no = "no"

    def __init__(self, row: dict | None) -> None:
        self.entitlements = EntitlementService(FakePool(row))


class _Ctx:
    guild = _Guild()

    def __init__(self, row: dict | None) -> None:
        self.bot = _Bot(row)


def _row(tier: int, status: str = "active", end=FUTURE) -> dict:
    return {"tier": tier, "status": status, "current_period_end": end}


def test_feature_gate_names_required_plan_and_upgrade_link() -> None:
    check = premium(Feature.MODERATION_TEMPBAN)
    with pytest.raises(PremiumCheck) as exc:
        asyncio.run(check.predicate(_Ctx(_row(0))))  # type: ignore[arg-type]
    assert "Pro" in str(exc.value)
    assert UPGRADE_URL in str(exc.value)

    check = requires(Feature.AUTOMOD_MODULES)
    assert asyncio.run(check.predicate(_Ctx(_row(1)))) is True  # type: ignore[arg-type]


def test_raw_tier_gate_still_works() -> None:
    check = premium(Tier.PRO)
    assert asyncio.run(check.predicate(_Ctx(_row(2)))) is True  # type: ignore[arg-type]
    with pytest.raises(PremiumCheck):
        asyncio.run(check.predicate(_Ctx(_row(1))))  # type: ignore[arg-type]


def test_guild_only_gate_failure() -> None:
    ctx = _Ctx(_row(2))
    ctx.guild = None  # type: ignore[assignment]
    with pytest.raises(commands.CheckFailure):
        asyncio.run(premium(Tier.PLUS).predicate(ctx))  # type: ignore[arg-type]


def test_premium_guild_helper_uses_entitlement_rules() -> None:
    assert asyncio.run(is_premium_guild(FakePool(_row(1, "cancelled")), 7)) is True
    assert asyncio.run(is_premium_guild(FakePool(_row(2, "active", PAST)), 7)) is False
    assert asyncio.run(is_premium_guild(FakePool(None), 7)) is False


def test_help_plan_copy_has_all_tiers_and_prices() -> None:
    overview = _plan_overview()
    comparison = _plan_comparison()
    for text in (overview, comparison):
        assert "Free" in text and "$0" in text
        assert "Plus" in text and "$7/month" in text
        assert "Pro" in text and "$15/month" in text
    assert "unlimited" in comparison.casefold()


def test_setup_plan_and_usage_copy_uses_central_limits() -> None:
    line = _plan_line(Tier.PLUS)
    assert "Plus" in line
    assert "25 workflows" in line
    assert "50 tags" in line
    assert "15 role menus" in line

    usage = _usage_lines(
        Tier.FREE,
        {
            Limit.WORKFLOWS_ACTIVE: 5,
            Limit.TAGS_MAX: 25,
            Limit.ROLEMENUS_MAX: 3,
            Limit.AUTOMOD_THRESHOLDS: 1,
        },
    )
    assert "Active workflows: 5 / 5" in usage
    assert "Tags: 25 / 25" in usage
    assert "unlimited" not in usage.casefold()

    pro_usage = _usage_lines(Tier.PRO, {Limit.WORKFLOWS_ACTIVE: 9})
    assert "Active workflows: 9 / unlimited" in pro_usage
    assert "Actions per workflow: 20" in pro_usage
