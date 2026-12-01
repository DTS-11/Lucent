from __future__ import annotations

import asyncio
from types import SimpleNamespace

import discord

from cogs.setup import (
    Setup,
    SetupCategorySelect,
    SetupChannelsView,
    SetupHubView,
    SetupSafetyView,
    WorkflowTypeView,
    _LogModuleSelect,
)
from core.entitlements import Limit, Tier


class _Bot:
    db = None
    can_read_message_content = True
    yes = "yes"
    no = "no"

    def get_cog(self, name: str):
        return None

    def get_channel(self, channel_id: int):
        return SimpleNamespace(mention=f"<#${channel_id}>")

    def get_guild(self, guild_id: int):
        return SimpleNamespace(
            id=guild_id, name="Guild", verification_level="low", system_channel=None
        )


class _Response:
    def __init__(self) -> None:
        self.payload = None

    async def edit_message(self, **kwargs):
        self.payload = kwargs

    async def send_message(self, **kwargs):
        self.payload = kwargs

    async def defer(self, **kwargs):
        self.deferred = kwargs


class _Interaction:
    def __init__(self, manage_guild: bool = True) -> None:
        self.response = _Response()
        self.guild = SimpleNamespace(id=22)
        self.user = SimpleNamespace(
            id=11, guild_permissions=SimpleNamespace(manage_guild=manage_guild)
        )

    async def edit_original_response(self, **kwargs):
        self.response.payload = kwargs


def test_setup_exposes_every_major_configuration_section() -> None:
    cog = Setup(_Bot())  # type: ignore[arg-type]
    hub = SetupHubView(cog, 22, 11, Tier.FREE)
    labels = {
        item.label for item in hub.children if isinstance(item, discord.ui.Button)
    }
    assert {
        "Safety",
        "Workflows",
        "Channels",
        "Tickets",
        "Moderation",
        "Server",
    } <= labels
    buttons = {
        item.label: item
        for item in hub.children
        if isinstance(item, discord.ui.Button) and item.label is not None
    }
    assert buttons["Safety"].style is discord.ButtonStyle.primary
    assert str(buttons["Safety"].emoji) == "<:raidreport:1268857575919714376>"
    assert buttons["Workflows"].style is discord.ButtonStyle.primary
    assert str(buttons["Workflows"].emoji) == "<:discordcog:1497265278550016110>"
    assert buttons["Channels"].style is discord.ButtonStyle.primary
    assert str(buttons["Channels"].emoji) == "<:textchannel:1268867364183605248>"
    assert buttons["Tickets"].style is discord.ButtonStyle.primary
    assert str(buttons["Tickets"].emoji) == "<:tickets:1268867314292625469>"
    assert buttons["Moderation"].style is discord.ButtonStyle.primary
    assert (
        str(buttons["Moderation"].emoji) == "<:certified_mod_badge:1268876753883889706>"
    )
    assert buttons["Server"].style is discord.ButtonStyle.success
    categories = SetupCategorySelect(cog, 22)
    assert {option.value for option in categories.options} >= {
        "safety",
        "workflows",
        "logging",
        "tickets",
        "moderation",
        "server",
    }
    assert any(
        isinstance(item, discord.ui.Select) for item in SetupSafetyView(hub).children
    )
    assert any(
        isinstance(item, discord.ui.Select) for item in WorkflowTypeView(hub).children
    )


def test_setup_denies_users_without_manage_server() -> None:
    from typing import Any, cast

    cog = Setup(_Bot())  # type: ignore[arg-type]
    interaction = _Interaction(manage_guild=False)
    asyncio.run(cast(Any, cog.setup_command.callback)(cog, interaction))
    assert interaction.response.payload is not None
    assert "Manage Server" in interaction.response.payload["embed"].description
    assert interaction.response.payload.get("ephemeral", False) is False


def test_log_module_select_persists_selected_events(monkeypatch) -> None:
    from typing import Any, cast

    cog = Setup(_Bot())  # type: ignore[arg-type]

    class _Logs:
        config = {"log_channel_id": 700, "log_modules": ["mod", "joins"]}

        async def set_modules(self, guild_id: int, modules: list[str]):
            self.config["log_modules"] = modules

        async def get(self, guild_id: int):
            return self.config

    logs_stub = _Logs()
    cog.logs = cast(Any, logs_stub)

    async def channels_embed(guild_id: int) -> discord.Embed:
        config = await cog.logs.get(guild_id)
        return discord.Embed(description=", ".join(config["log_modules"]))

    cog.channels_embed = channels_embed  # type: ignore[method-assign]
    parent = SetupHubView(cog, 22, 11, Tier.FREE)
    view = SetupChannelsView(parent, ["all"])
    selector = next(
        item for item in view.children if isinstance(item, _LogModuleSelect)
    )
    monkeypatch.setattr(
        _LogModuleSelect, "values", property(lambda self: ["mod", "joins"])
    )
    interaction = _Interaction()
    asyncio.run(selector.callback(cast(Any, interaction)))
    assert logs_stub.config["log_modules"] == ["mod", "joins"]
    assert interaction.response.payload is not None
    assert interaction.response.payload["embed"].description == "mod, joins"


def test_overview_displays_live_values_from_services() -> None:
    cog = Setup(_Bot())  # type: ignore[arg-type]

    class _Protection:
        async def automod(self, guild_id: int):
            return {
                "enabled": True,
                "banned_words": {"enabled": True},
                "join_rate": {"enabled": True},
                "thresholds": [{"warns": 3}],
                "warn_decay_days": 14,
            }

        async def antialt(self, guild_id: int):
            return {"enabled": False, "min_age": 12}

    class _Repo:
        async def list_all(self, guild_id: int):
            return [
                {"enabled": True, "name": "welcome"},
                {"enabled": False, "name": "disabled"},
            ]

    class _Tickets:
        async def list_panels(self, guild_id: int):
            return [{"name": "Help", "enabled": True}]

    class _Logs:
        async def get(self, guild_id: int):
            return {"log_channel_id": 700, "log_modules": ["mod", "joins"]}

    from typing import Any, cast

    cog_any = cast(Any, cog)
    cog_any.protection, cog_any.repo, cog_any.tickets, cog_any.logs = (
        _Protection(),
        _Repo(),
        _Tickets(),
        _Logs(),
    )

    async def tier(guild_id: int) -> Tier:
        return Tier.PLUS

    async def usage(guild_id: int):
        return {
            Limit.WORKFLOWS_ACTIVE: 1,
            Limit.TAGS_MAX: 4,
            Limit.ROLEMENUS_MAX: 2,
            Limit.AUTOMOD_THRESHOLDS: 1,
        }

    cog.tier = tier  # type: ignore[method-assign]
    cog.usage_counts = usage  # type: ignore[method-assign]

    embed = asyncio.run(cog.overview_embed(22))
    text = "\n".join(field.value or "" for field in embed.fields)
    assert "AutoMod: `on`" in text
    assert "Join-rate: `on`" in text
    assert "1 active / 2 total" in text
    assert "Help" in text
    assert "mod, joins" in text
    assert "14 days" in text
    assert "25" in text or "50" in text
