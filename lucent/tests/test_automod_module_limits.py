"""Tests for per-tier AutoMod module selection limits."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import discord
import pytest

from cogs.safety import AutoModeration, _build_automod_status_container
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

    async def update(self, guild_id: int, section: str, mutate: Any) -> dict[str, Any]:
        cfg = dict(self.config)
        mutate(cfg)
        self.config = cfg
        return cfg


def _container_text(obj: Any) -> str:
    if obj is None:
        return ""
    if isinstance(obj, discord.ui.LayoutView):
        parts = []
        for item in obj.walk_children():
            if isinstance(item, discord.ui.TextDisplay):
                parts.append(item.content)
        return "\n".join(parts)
    if isinstance(obj, discord.ui.Container):
        parts = []
        for item in obj.walk_children():
            if isinstance(item, discord.ui.TextDisplay):
                parts.append(item.content)
        return "\n".join(parts)
    return str(obj)


class _Ctx:
    def __init__(self, guild_id: int = 1) -> None:
        self.guild = SimpleNamespace(id=guild_id, name="Test Guild", icon=None)
        self.sent: list[Any] = []

    async def send(self, *, view: Any = None, **_: Any) -> None:
        if view is not None:
            self.sent.append(view)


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
    assert "limit" in _container_text(ctx.sent[-1]).lower()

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


def test_automod_status_container_shows_active_limit_for_free_only() -> None:
    guild = cast(Any, SimpleNamespace(name="Guild", icon=None))
    free_c = _build_automod_status_container(
        guild,
        enabled=True,
        module_config={"banned_words": {"enabled": True}, "thresholds": []},
        tier=Tier.FREE,
        bot_yes="yes",
        bot_no="no",
    )
    assert "**Active Modules:** 1 / 1" in _container_text(free_c)

    plus_c = _build_automod_status_container(
        guild,
        enabled=True,
        module_config={"banned_words": {"enabled": True}, "thresholds": []},
        tier=Tier.PLUS,
        bot_yes="yes",
        bot_no="no",
    )
    assert "Active Modules" not in _container_text(plus_c)


class _FakeSetupInteraction:
    def __init__(self) -> None:
        self.followups: list[tuple[Any, bool]] = []
        self.edits: list[Any] = []
        self.response = SimpleNamespace(defer=self._defer)
        self.followup = SimpleNamespace(send=self._followup_send)

    async def _defer(self, **_: Any) -> None:
        return None

    async def _followup_send(
        self, *, view: Any = None, ephemeral: bool = False, **_: Any
    ) -> None:
        self.followups.append((view, ephemeral))

    async def edit_original_response(self, *, view: Any = None, **_: Any) -> None:
        self.edits.append(view)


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
    free_view.module_select._values = ["all_caps"]  # type: ignore[attr-defined]

    asyncio.run(free_view.module(cast(Any, interaction)))
    assert enabled_modules(free_prot.config) == ["banned_words"]
    assert interaction.followups and interaction.followups[0][1] is True

    # Toggling the already-active module off still works on Free.
    free_view.module_select._values = ["banned_words"]  # type: ignore[attr-defined]
    asyncio.run(free_view.module(cast(Any, interaction)))
    assert enabled_modules(free_prot.config) == []

    for tier in (Tier.PLUS, Tier.PRO):
        paid_view, paid_prot = _make_setup_view(
            tier, {"enabled": True, "banned_words": {"enabled": True}}
        )
        paid_ix = _FakeSetupInteraction()
        paid_view.module_select._values = ["all_caps"]  # type: ignore[attr-defined]
        asyncio.run(paid_view.module(cast(Any, paid_ix)))
        assert enabled_modules(paid_prot.config) == ["banned_words", "all_caps"]
