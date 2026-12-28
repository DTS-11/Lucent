"""Regression tests for defects found during the pre-release audit."""

from __future__ import annotations

import asyncio
import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs.mod import Mod
from cogs_hidden.safety_hooks import AutoModConfig
from services.logs import LogService
from services.protection import ProtectionService
from utils.ui import TicketSettings
from workflows.actions import ActionRegistry, build_variables
from workflows.engine import WorkflowEngine
from workflows.triggers import WorkflowContext


class _FakeRole:
    def __init__(self, position: int) -> None:
        self.position = position

    def __le__(self, other: object) -> bool:
        return self.position <= getattr(other, "position", 0)

    def __lt__(self, other: object) -> bool:
        return self.position < getattr(other, "position", 0)

    def __ge__(self, other: object) -> bool:
        return self.position >= getattr(other, "position", 0)

    def __gt__(self, other: object) -> bool:
        return self.position > getattr(other, "position", 0)


def _fake_member(
    user_id: int,
    *,
    role_pos: int = 1,
    name: str = "User",
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.name = name
    member.display_name = name
    member.mention = f"<@{user_id}>"
    member.top_role = _FakeRole(role_pos)
    member.kick = AsyncMock()
    member.ban = AsyncMock()
    member.timeout = AsyncMock()
    member.edit = AsyncMock()
    return member


def test_service_caches_expire_for_dashboard_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [100.0]
    monkeypatch.setattr("services.logs.time.monotonic", lambda: now[0])
    monkeypatch.setattr("services.protection.time.monotonic", lambda: now[0])
    monkeypatch.setattr("workflows.engine.time.monotonic", lambda: now[0])

    db = MagicMock()
    db.fetchrow = AsyncMock(
        return_value={"guild_id": 1, "log_channel_id": 10, "log_modules": ["all"]}
    )

    logs = LogService(db)
    asyncio.run(logs.get(1))
    asyncio.run(logs.get(1))
    assert db.fetchrow.await_count == 1

    now[0] += 35.0
    asyncio.run(logs.get(1))
    assert db.fetchrow.await_count == 2

    db.fetchrow = AsyncMock(
        return_value={"automod": {"enabled": True}, "antialt": {}, "safety": {}}
    )
    prot = ProtectionService(db)
    asyncio.run(prot.automod(1))
    asyncio.run(prot.automod(1))
    assert db.fetchrow.await_count == 1

    now[0] += 35.0
    asyncio.run(prot.automod(1))
    assert db.fetchrow.await_count == 2

    repo = MagicMock()
    repo.list_enabled = AsyncMock(return_value=[])
    bot = SimpleNamespace(db=db, can_read_message_content=True)
    engine = WorkflowEngine(bot, repository=repo)
    asyncio.run(engine.workflows_for(1))
    asyncio.run(engine.workflows_for(1))
    assert repo.list_enabled.await_count == 1

    now[0] += 35.0
    asyncio.run(engine.workflows_for(1))
    assert repo.list_enabled.await_count == 2


def test_workflow_variables_support_guild_name_and_workflow_name() -> None:
    guild = SimpleNamespace(id=1, name="Test Guild", me=None)
    member = SimpleNamespace(id=2, name="alice", mention="<@2>")
    ctx = WorkflowContext(guild=guild, trigger_type="member_join", member=member)  # type: ignore[arg-type]
    variables = build_variables(ctx)
    assert variables["guild"] == "Test Guild"
    assert variables["guild.name"] == "Test Guild"

    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 99
    channel.permissions_for = MagicMock(
        return_value=SimpleNamespace(send_messages=True, embed_links=True)
    )
    channel.send = AsyncMock()
    guild.get_channel = MagicMock(return_value=channel)
    guild.me = SimpleNamespace(id=999)

    registry = ActionRegistry(SimpleNamespace(db=None, user=SimpleNamespace(id=999)))
    result = asyncio.run(
        registry.execute(
            {
                "type": "send_message",
                "channel_id": 99,
                "message": "{user.mention} in {guild.name} via {workflow.name}",
            },
            ctx,
            variables,
            workflow={"name": "Welcome Flow"},
        )
    )
    assert result.status == "success"
    sent_view = channel.send.await_args.kwargs["view"]
    texts = [
        item.content
        for item in sent_view.walk_children()
        if isinstance(item, discord.ui.TextDisplay)
    ]
    assert "<@2> in Test Guild via Welcome Flow" in "\n".join(texts)


def test_mod_commands_enforce_hierarchy() -> None:
    bot = MagicMock()
    bot.user = SimpleNamespace(id=999)
    bot.yes = "yes"
    bot.no = "no"
    bot.db = None

    cog = Mod(bot)
    author = _fake_member(10, role_pos=5, name="Mod")
    higher = _fake_member(20, role_pos=10, name="Admin")
    me = _fake_member(999, role_pos=20, name="Lucent")

    guild = SimpleNamespace(
        id=1, owner_id=1, me=me, get_member=lambda uid: higher if uid == 20 else None
    )
    ctx = SimpleNamespace(guild=guild, author=author, bot=bot, send=AsyncMock())

    asyncio.run(cog._kick(ctx, higher, reason="test"))  # type: ignore[arg-type]
    higher.kick.assert_not_awaited()

    asyncio.run(cog._ban(ctx, "20", reason="test"))  # type: ignore[arg-type]
    higher.ban.assert_not_awaited()

    asyncio.run(cog._timeout(ctx, higher, "10m", reason="test"))  # type: ignore[arg-type]
    higher.timeout.assert_not_awaited()

    asyncio.run(cog._setnick(ctx, higher, nick="x"))  # type: ignore[arg-type]
    higher.edit.assert_not_awaited()


def test_automod_banned_words_case_insensitive() -> None:
    bot = MagicMock()
    bot.db = None
    bot.no = "no"
    cog = AutoModConfig(bot)

    msg = MagicMock(spec=discord.Message)
    msg.content = "This has a BADWORD inside"
    msg.author = _fake_member(123)
    msg.channel = MagicMock()
    msg.channel.send = AsyncMock()
    msg.delete = AsyncMock()

    matched = asyncio.run(cog._banned_words(msg, {"words": ["BadWord"]}))
    assert matched is True
    msg.delete.assert_awaited_once()


def test_ticket_settings_resolves_interaction_channel_id() -> None:
    async def run() -> None:
        bot = MagicMock()
        bot.db = MagicMock()
        bot.db.execute = AsyncMock(return_value="UPDATE 1")
        bot.yes = "yes"
        bot.no = "no"

        view = TicketSettings(0, bot)
        thread = MagicMock(spec=discord.Thread)
        thread.edit = AsyncMock()

        member = MagicMock(spec=discord.Member)
        member.guild_permissions = SimpleNamespace(
            manage_threads=True, manage_channels=False
        )

        guild = MagicMock(spec=discord.Guild)
        guild.id = 1
        guild.get_member = MagicMock(return_value=member)
        guild.get_thread = MagicMock(return_value=thread)

        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild = guild
        interaction.channel_id = 555666777
        interaction.user = SimpleNamespace(id=42)
        interaction.response = MagicMock()
        interaction.response.send_message = AsyncMock()

        await view._close_ticket(interaction)
        guild.get_thread.assert_called_once_with(555666777)
        thread.edit.assert_awaited_once_with(archived=True, locked=True)

    asyncio.run(run())
