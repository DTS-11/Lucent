from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import cogs_hidden.safety_hooks as safety_hooks
from cogs_hidden.safety_hooks import AutoModConfig


class _Protection:
    async def detect_rules(self, guild_id, channel_id, *, can_read_message_content):
        assert can_read_message_content is True
        return [("banned_words", {"words": ["customterm"]})]


def test_message_listener_runs_content_detector_then_delete_and_case(
    monkeypatch,
) -> None:
    monkeypatch.setattr(safety_hooks, "_has_mod_perms", lambda _message: False)
    cog: Any = AutoModConfig.__new__(AutoModConfig)
    cog.bot = SimpleNamespace(can_read_message_content=True)
    cog.protection = _Protection()
    deleted = []
    response = []
    cases = []

    async def enabled(_guild_id):
        return True

    async def allowed(_guild_id, _module):
        return True

    async def delete(message):
        deleted.append(message.id)

    async def send(_channel, text):
        response.append(text)

    async def record(message, module):
        cases.append((message.author.id, module))

    cog._is_enabled = enabled
    cog._module_allowed = allowed
    cog._delete = delete
    cog._send = send
    cog._issue_automod_warn = record
    message: Any = SimpleNamespace(
        author=SimpleNamespace(id=51, bot=False, mention="<@51>"),
        guild=SimpleNamespace(id=77),
        channel=SimpleNamespace(id=88),
        content="please do not use customterm",
        id=123,
    )

    asyncio.run(AutoModConfig.on_message(cog, message))
    assert deleted == [123]
    assert cases == [(51, "banned_words")]
    assert response and "Watch your language" in response[0]


def test_antialt_and_automod_log_modules_gate_log_channel(monkeypatch) -> None:
    import discord

    from cogs_hidden.safety_hooks import AntiAltsConfig
    from services.logs import LOG_MODULES, LogService

    assert "antialt" in LOG_MODULES
    assert "automod" in LOG_MODULES

    class FakeChannel:
        id = 555

    monkeypatch.setattr(discord, "TextChannel", FakeChannel)
    channel = FakeChannel()
    guild = SimpleNamespace(get_channel=lambda cid: channel if cid == 555 else None)
    bot = SimpleNamespace(get_guild=lambda gid: guild)

    class FakePool:
        def __init__(self, modules: list[str]) -> None:
            self.modules = modules

        async def fetchrow(self, *args: object) -> dict[str, object]:
            return {
                "guild_id": 1,
                "log_channel_id": 555,
                "log_modules": self.modules,
            }

    async def run() -> None:
        antialt: Any = AntiAltsConfig.__new__(AntiAltsConfig)
        antialt.bot = bot
        automod: Any = AutoModConfig.__new__(AutoModConfig)
        automod.bot = bot

        antialt.logs = automod.logs = LogService(FakePool(["mod"]))
        assert await antialt._get_logs_channel(1) is None
        assert await automod._get_logs_channel(1) is None

        antialt.logs = automod.logs = LogService(FakePool(["antialt"]))
        assert await antialt._get_logs_channel(1) is channel
        assert await automod._get_logs_channel(1) is None

        antialt.logs = automod.logs = LogService(FakePool(["all"]))
        assert await antialt._get_logs_channel(1) is channel
        assert await automod._get_logs_channel(1) is channel

    asyncio.run(run())
