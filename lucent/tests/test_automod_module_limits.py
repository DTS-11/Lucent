"""Tests for per-tier AutoMod module selection limits."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import discord
import pytest

from cogs.safety import AutoModeration, _build_automod_status_embed
from cogs.setup import SetupSafetyView
from core.entitlements import Tier
from services.protection import ProtectionService, enabled_modules


class _FakeEntitlements:
    def __init__(self, tier: Tier) -> None:
        self.tier = tier

    async def tier_for(self, guild_id: int) -> Tier:
        return self.tier


class _FakeProtection:
    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config: dict[str, Any] = dict(config or {"enabled": False})
        self.invalidated = False

    def invalidate(self, guild_id: int) -> None:
        self.invalidated = True

    def required_tier(self, module: str, setting: str | None = None) -> Tier:
        return ProtectionService.required_tier(module, setting)

    async def is_configured(self, guild_id: int, section: str) -> bool:
        return True

    async def automod(self, guild_id: int) -> dict[str, Any]:
        return dict(self.config)

    async def set_automod(self, guild_id: int, config: dict[str, Any]) -> None:
        self.config = dict(config)

    async def update(
        self, guild_id: int, section: str, mutate: Any
    ) -> dict[str, Any]:
        cfg = dict(self.config)
        mutate(cfg)
        self.config = cfg
        return cfg


class _Ctx:
    def __init__(self, guild_id: int = 1) -> None:
        self.guild = SimpleNamespace(id=guild_id, name="Test Guild", icon=None)
        self.sent: list[discord.Embed] = []

    async def send(self, *, embed: discord.Embed | None = None, **_: Any) -> None:
        if embed is not None:
            self.sent.append(embed)


def _make_safety_cog(
    tier: Tier, config: dict[str, Any] | None = None
) -> tuple[AutoModeration, _FakeProtection]:
    protection = _FakeProtection(config)
    bot = SimpleNamespace(
        db=object(),
        yes="✅",
        no="❌",
        entitlements=_FakeEntitlements(tier),
    )
    cog = AutoModeration(cast(Any, bot))
    cog.protection = cast(Any, protection)
    return cog, protection


def test_free_automod_enable_without_module_activates_only_one_module() -> None:
    cog, protection = _make_safety_cog(Tier.FREE)
    ctx = _Ctx()

    asyncio.run(cast(Any, cog.automod_enable.callback)(cog, ctx, None))

    assert protection.config["enabled"] is True
    assert len(enabled_modules(protection.config)) == 1
    assert enabled_modules(protection.config) == ["banned_words"]


def test_free_automod_enable_blocks_second_module_until_first_disabled() -> None:
    cog, protection = _make_safety_cog(
        Tier.FREE, {"enabled": True, "banned_words": {"enabled": True}}
    )
    ctx = _Ctx()

    asyncio.run(cast(Any, cog.automod_enable.callback)(cog, ctx, "all_caps"))
    assert enabled_modules(protection.config) == ["banned_words"]
    assert "limit" in (ctx.sent[-1].description or "").lower()

    # Disabling the active module frees the slot for another Free module.
    asyncio.run(cast(Any, cog.automod_disable.callback)(cog, ctx, "banned_words"))
    assert enabled_modules(protection.config) == []

    asyncio.run(cast(Any, cog.automod_enable.callback)(cog, ctx, "all_caps"))
    assert enabled_modules(protection.config) == ["all_caps"]


@pytest.mark.parametrize("tier", [Tier.PLUS, Tier.PRO])
def test_plus_and_pro_automod_can_enable_multiple_modules(tier: Tier) -> None:
    cog, protection = _make_safety_cog(tier)
    ctx = _Ctx()

    asyncio.run(cast(Any, cog.automod_enable.callback)(cog, ctx, "banned_words"))
    asyncio.run(cast(Any, cog.automod_enable.callback)(cog, ctx, "all_caps"))
    asyncio.run(cast(Any, cog.automod_enable.callback)(cog, ctx, "newline_spam"))

    assert enabled_modules(protection.config) == [
        "banned_words",
        "all_caps",
        "newline_spam",
    ]


def test_automod_status_embed_shows_active_limit_for_free_only() -> None:
    guild = cast(Any, SimpleNamespace(name="Guild", icon=None))
    free_em = _build_automod_status_embed(
        discord.Embed(),
        guild,
        enabled=True,
        module_config={"banned_words": {"enabled": True}, "thresholds": []},
        tier=Tier.FREE,
        bot_yes="yes",
        bot_no="no",
    )
    assert "**Active Modules:** 1 / 1" in (free_em.description or "")

    plus_em = _build_automod_status_embed(
        discord.Embed(),
        guild,
        enabled=True,
        module_config={"banned_words": {"enabled": True}, "thresholds": []},
        tier=Tier.PLUS,
        bot_yes="yes",
        bot_no="no",
    )
    assert "Active Modules" not in (plus_em.description or "")


class _FakeSetupInteraction:
    def __init__(self) -> None:
        self.followups: list[tuple[discord.Embed | None, bool]] = []
        self.edits: list[discord.Embed | None] = []
        self.response = SimpleNamespace(defer=self._defer)
        self.followup = SimpleNamespace(send=self._followup_send)

    async def _defer(self, **_: Any) -> None:
        return None

    async def _followup_send(
        self, *, embed: discord.Embed | None = None, ephemeral: bool = False, **_: Any
    ) -> None:
        self.followups.append((embed, ephemeral))

    async def edit_original_response(
        self, *, embed: discord.Embed | None = None, **_: Any
    ) -> None:
        self.edits.append(embed)


def _make_setup_view(
    tier: Tier, config: dict[str, Any] | None = None
) -> tuple[SetupSafetyView, _FakeProtection]:
    protection = _FakeProtection(config)

    async def _tier(guild_id: int) -> Tier:
        return tier

    cog = SimpleNamespace(
        protection=protection,
        tier=_tier,
        bot=SimpleNamespace(yes="✅", no="❌"),
    )
    parent = SimpleNamespace(user_id=1, guild_id=10, cog=cog)

    async def _build() -> SetupSafetyView:
        return SetupSafetyView(cast(Any, parent))

    return asyncio.run(_build()), protection


def test_setup_safety_view_enforces_one_module_for_free_and_multi_for_paid() -> None:
    free_view, free_prot = _make_setup_view(
        Tier.FREE, {"enabled": True, "banned_words": {"enabled": True}}
    )
    interaction = _FakeSetupInteraction()
    select = SimpleNamespace(values=["all_caps"])

    asyncio.run(
        cast(Any, SetupSafetyView.module)(free_view, interaction, select)
    )
    assert enabled_modules(free_prot.config) == ["banned_words"]
    assert interaction.followups and interaction.followups[0][1] is True

    # Toggling the already-active module off still works on Free.
    asyncio.run(
        cast(Any, SetupSafetyView.module)(
            free_view, interaction, SimpleNamespace(values=["banned_words"])
        )
    )
    assert enabled_modules(free_prot.config) == []

    for tier in (Tier.PLUS, Tier.PRO):
        paid_view, paid_prot = _make_setup_view(
            tier, {"enabled": True, "banned_words": {"enabled": True}}
        )
        paid_ix = _FakeSetupInteraction()
        asyncio.run(
            cast(Any, SetupSafetyView.module)(
                paid_view, paid_ix, SimpleNamespace(values=["all_caps"])
            )
        )
        assert enabled_modules(paid_prot.config) == ["banned_words", "all_caps"]
