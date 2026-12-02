from __future__ import annotations

import asyncio
import datetime

import pytest

import core.entitlements as entitlements_module
from core.entitlements import (
    FEATURE_TIERS,
    EntitlementService,
    Feature,
    Limit,
    Tier,
    feature_message,
    limit_for_tier,
    minimum_tier,
    plan,
    quota_message,
    tier_from_row,
    upgrade_tier,
)

FUTURE = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1)
PAST = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)


class FakePool:
    def __init__(self, row: dict | None) -> None:
        self.row = row
        self.calls = 0

    async def fetchrow(self, *args):  # noqa: ANN002, ANN201
        self.calls += 1
        return self.row


def test_cancelled_within_paid_period_keeps_entitlement() -> None:
    pool = FakePool({"tier": 2, "status": "cancelled", "current_period_end": FUTURE})
    service = EntitlementService(pool)
    assert asyncio.run(service.tier_for(1)) is Tier.PRO
    assert asyncio.run(service.has(1, Tier.PLUS)) is True

    # Polar's American spelling is accepted too.
    assert (
        tier_from_row({"tier": 1, "status": "canceled", "current_period_end": FUTURE})
        is Tier.PLUS
    )


def test_cancelled_without_period_end_is_free() -> None:
    assert (
        tier_from_row({"tier": 2, "status": "cancelled", "current_period_end": None})
        is Tier.FREE
    )


def test_active_subscription_is_cached_and_invalidated() -> None:
    pool = FakePool({"tier": 1, "status": "active", "current_period_end": FUTURE})
    service = EntitlementService(pool)
    assert asyncio.run(service.tier_for(2)) is Tier.PLUS
    assert asyncio.run(service.tier_for(2)) is Tier.PLUS
    assert pool.calls == 1

    service.invalidate(2)
    assert asyncio.run(service.tier_for(2)) is Tier.PLUS
    assert pool.calls == 2


def test_tier_cache_expires_without_external_invalidation(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(entitlements_module, "TIER_CACHE_TTL", datetime.timedelta(0))
    pool = FakePool({"tier": 1, "status": "active", "current_period_end": FUTURE})
    service = EntitlementService(pool)
    assert asyncio.run(service.tier_for(8)) is Tier.PLUS
    assert asyncio.run(service.tier_for(8)) is Tier.PLUS
    assert pool.calls == 2


def test_unknown_tier_is_safe() -> None:
    service = EntitlementService(
        FakePool({"tier": 99, "status": "active", "current_period_end": FUTURE})
    )
    assert asyncio.run(service.tier_for(3)) is Tier.FREE


def test_expired_subscription_is_free() -> None:
    service = EntitlementService(
        FakePool({"tier": 2, "status": "active", "current_period_end": PAST})
    )
    assert asyncio.run(service.tier_for(4)) is Tier.FREE


def test_inactive_status_and_missing_row_are_free() -> None:
    assert (
        tier_from_row({"tier": 2, "status": "expired", "current_period_end": FUTURE})
        is Tier.FREE
    )
    assert tier_from_row(None) is Tier.FREE
    assert asyncio.run(EntitlementService().tier_for(5)) is Tier.FREE


def test_tier_order_and_plan_metadata() -> None:
    assert Tier.FREE < Tier.PLUS < Tier.PRO
    assert [(tier.label, tier.price_usd) for tier in Tier] == [
        ("Free", 0),
        ("Plus", 7),
        ("Pro", 15),
    ]
    assert plan(Tier.PLUS).tagline
    assert Tier.FREE.next is Tier.PLUS
    assert Tier.PLUS.next is Tier.PRO
    assert Tier.PRO.next is None


@pytest.mark.parametrize(
    ("limit", "expected"),
    [
        (Limit.WORKFLOWS_ACTIVE, (5, 25, None)),
        (Limit.WORKFLOWS_ACTIONS, (2, 5, 20)),
        (Limit.TAGS_MAX, (25, 50, 250)),
        (Limit.ROLEMENUS_MAX, (3, 15, 100)),
        (Limit.AUTOMOD_MODULES, (1, None, None)),
        (Limit.AUTOMOD_THRESHOLDS, (1, None, None)),
    ],
)
def test_all_limit_ladder(limit: Limit, expected: tuple[int | None, ...]) -> None:
    assert tuple(limit_for_tier(limit, tier) for tier in Tier) == expected


@pytest.mark.parametrize(
    ("feature", "required"),
    [
        (Feature.WORKFLOWS_ACTIVE, Tier.FREE),
        (Feature.WORKFLOWS_ACTIONS, Tier.FREE),
        (Feature.TAGS_MAX, Tier.FREE),
        (Feature.ROLEMENUS_MAX, Tier.FREE),
        (Feature.PROTECTION_CORE, Tier.FREE),
        (Feature.WORKFLOWS_ADVANCED_CONDITIONS, Tier.PLUS),
        (Feature.WORKFLOWS_ADVANCED_ACTIONS, Tier.PLUS),
        (Feature.ROLEMENUS_ADVANCED_CONFIGURATION, Tier.PLUS),
        (Feature.AUTOMOD_MODULES, Tier.PLUS),
        (Feature.AUTOMOD_ADVANCED_SETTINGS, Tier.PLUS),
        (Feature.MODERATION_ADVANCED, Tier.PLUS),
        (Feature.TICKETS_TRANSCRIPTS, Tier.PLUS),
        (Feature.PROTECTION_ADVANCED, Tier.PLUS),
        (Feature.LOGGING_ADVANCED, Tier.PLUS),
        (Feature.WORKFLOWS_FULL_CAPABILITIES, Tier.PRO),
        (Feature.WORKFLOWS_HISTORY, Tier.PRO),
        (Feature.ROLEMENUS_SELECTION_LIMITS, Tier.PRO),
        (Feature.AUTOMOD_DECAY, Tier.PRO),
        (Feature.MODERATION_TEMPBAN, Tier.PRO),
        (Feature.PROTECTION_LOCKDOWN, Tier.PRO),
        (Feature.ANALYTICS_ENABLED, Tier.PRO),
    ],
)
def test_feature_requirements(feature: Feature, required: Tier) -> None:
    assert minimum_tier(feature) is required


def test_every_feature_has_an_explicit_gate() -> None:
    assert {feature for feature, _ in FEATURE_TIERS.items()} == set(Feature)


def test_feature_and_limit_helpers_on_service() -> None:
    service = EntitlementService(
        FakePool({"tier": 1, "status": "active", "current_period_end": FUTURE})
    )
    assert asyncio.run(service.has_feature(6, Feature.AUTOMOD_MODULES)) is True
    assert asyncio.run(service.require_feature(6, Feature.MODERATION_TEMPBAN)) is False
    assert asyncio.run(service.require_tier(6, Tier.PLUS)) is True
    assert asyncio.run(service.get_limit(6, Limit.TAGS_MAX)) == 50


def test_upgrade_boundaries() -> None:
    assert upgrade_tier(Limit.WORKFLOWS_ACTIVE, Tier.FREE) is Tier.PLUS
    assert upgrade_tier(Limit.WORKFLOWS_ACTIONS, Tier.PLUS) is Tier.PRO
    assert upgrade_tier(Limit.TAGS_MAX, Tier.PRO) is None
    assert upgrade_tier(Limit.AUTOMOD_MODULES, Tier.FREE) is Tier.PLUS
    assert upgrade_tier(Limit.AUTOMOD_MODULES, Tier.PLUS) is None
    assert upgrade_tier(Limit.AUTOMOD_THRESHOLDS, Tier.PLUS) is None
    assert upgrade_tier(Feature.MODERATION_TEMPBAN, Tier.FREE) is Tier.PRO
    assert upgrade_tier(Feature.WORKFLOWS_ACTIVE, Tier.FREE) is None
    assert upgrade_tier("not.a.gate", Tier.FREE) is None


def test_upgrade_copy_names_only_real_plans() -> None:
    text = quota_message(Limit.WORKFLOWS_ACTIVE, Tier.FREE, used=5)
    assert "Free: 5 active workflows" in text
    assert "Plus: 25 active workflows" in text
    assert "Upgrade to Plus" in text

    assert "schema safety cap" in quota_message(Limit.WORKFLOWS_ACTIONS, Tier.PRO)
    assert "highest plan's limit" in quota_message(Limit.TAGS_MAX, Tier.PRO)
    assert "no plan-level cap" in quota_message(Limit.WORKFLOWS_ACTIVE, Tier.PRO)
    assert "Pro" in feature_message(Feature.MODERATION_TEMPBAN, Tier.PLUS)
