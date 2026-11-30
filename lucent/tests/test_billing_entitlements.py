from __future__ import annotations

import datetime

from core.entitlements import Tier, tier_from_row


def test_canonical_subscription_rows_resolve_free_plus_and_pro() -> None:
    end = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=30)
    assert tier_from_row(None) is Tier.FREE
    assert (
        tier_from_row({"tier": 1, "status": "active", "current_period_end": end})
        is Tier.PLUS
    )
    assert (
        tier_from_row({"tier": 2, "status": "active", "current_period_end": end})
        is Tier.PRO
    )


def test_cancellation_keeps_access_until_period_end_then_downgrades() -> None:
    future = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1)
    past = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)
    assert (
        tier_from_row({"tier": 2, "status": "cancelled", "current_period_end": future})
        is Tier.PRO
    )
    assert (
        tier_from_row({"tier": 2, "status": "cancelled", "current_period_end": past})
        is Tier.FREE
    )
    assert (
        tier_from_row({"tier": 1, "status": "past_due", "current_period_end": future})
        is Tier.FREE
    )
