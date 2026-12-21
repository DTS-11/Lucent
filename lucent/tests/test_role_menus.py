"""Unit tests for cogs.role_menus security and validation."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from cogs.role_menus import RoleMenus, _update_item, _update_menu


def _make_bot(db=None):
    bot = MagicMock()
    bot.db = db
    bot.yes = "✅"
    bot.no = "❌"
    return bot


def _make_role(
    role_id: int = 10,
    position: int = 5,
    *,
    is_default: bool = False,
    managed: bool = False,
):
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.position = position
    role.mention = f"<@&{role_id}>"
    role.is_default.return_value = is_default
    role.managed = managed
    role.__ge__ = lambda self, other: self.position >= other.position
    role.__gt__ = lambda self, other: self.position > other.position
    role.__le__ = lambda self, other: self.position <= other.position
    role.__lt__ = lambda self, other: self.position < other.position
    return role


def _make_ctx(
    bot,
    *,
    guild_id: int = 1,
    author_top: int = 10,
    bot_top: int = 20,
    is_owner: bool = False,
):
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    owner = MagicMock(spec=discord.Member)
    owner.id = 999
    guild.owner = owner

    me = MagicMock(spec=discord.Member)
    me.top_role = _make_role(role_id=2, position=bot_top)
    guild.me = me

    author = MagicMock(spec=discord.Member)
    author.id = 999 if is_owner else 123
    author.top_role = _make_role(role_id=3, position=author_top)
    if is_owner:
        guild.owner = author

    ctx = MagicMock()
    ctx.bot = bot
    ctx.guild = guild
    ctx.author = author
    ctx.send = AsyncMock()
    return ctx


def test_update_helpers_reject_unknown_fields():
    async def run():
        db = MagicMock()
        db.execute = AsyncMock(return_value="UPDATE 1")
        bot = _make_bot(db=db)

        assert (
            await _update_item(bot, 1, 2, 3, "emoji=$1; DROP TABLE role_menus;--", "x")
            is False
        )
        assert (
            await _update_menu(bot, 1, 2, "mode=$1; DROP TABLE role_menus;--", "single")
            is False
        )
        db.execute.assert_not_called()

    asyncio.run(run())


def test_update_helpers_use_parameterized_queries():
    async def run():
        db = MagicMock()
        db.execute = AsyncMock(return_value="UPDATE 1")
        bot = _make_bot(db=db)

        assert await _update_item(bot, 1, 2, 3, "label", "Custom") is True
        query, *args = db.execute.call_args.args
        assert "$1" in query and "Custom" not in query
        assert args == ["Custom", 2, 3, 1]

        db.execute.reset_mock()
        assert await _update_menu(bot, 1, 2, "title", "My Menu") is True
        query, *args = db.execute.call_args.args
        assert "$1" in query and "My Menu" not in query
        assert args == ["My Menu", 2, 1]

    asyncio.run(run())


def test_rm_create_rejects_empty_or_oversized_name():
    async def run():
        bot = _make_bot(db=MagicMock())
        cog = RoleMenus(bot)
        ctx = _make_ctx(bot)

        await cog.rm_create.callback(cog, ctx, "   ")
        ctx.send.assert_awaited_once()
        ctx.send.reset_mock()

        await cog.rm_create.callback(cog, ctx, "a" * 101)
        ctx.send.assert_awaited_once()

    asyncio.run(run())


def test_rm_add_blocks_privilege_escalation_and_unassignable_roles(monkeypatch):
    async def run():
        bot = _make_bot(db=MagicMock())
        cog = RoleMenus(bot)
        ctx = _make_ctx(bot, author_top=10, bot_top=20, is_owner=False)

        monkeypatch.setattr(
            "cogs.role_menus._resolve_menu", AsyncMock(return_value={"id": 1})
        )

        # @everyone
        await cog.rm_add.callback(cog, ctx, 1, _make_role(is_default=True))
        # managed role
        await cog.rm_add.callback(cog, ctx, 1, _make_role(managed=True))
        # role >= author.top_role (but < bot.top_role)
        await cog.rm_add.callback(cog, ctx, 1, _make_role(position=15))

        assert ctx.send.await_count == 3
        bot.db.acquire.assert_not_called()

    asyncio.run(run())


def test_rm_post_blocks_cross_guild_channel(monkeypatch):
    async def run():
        bot = _make_bot(db=MagicMock())
        cog = RoleMenus(bot)
        ctx = _make_ctx(bot, guild_id=1)

        resolve_mock = AsyncMock(return_value={"id": 1})
        monkeypatch.setattr("cogs.role_menus._resolve_menu", resolve_mock)

        other_channel = SimpleNamespace(guild=SimpleNamespace(id=2), mention="#other")
        await cog.rm_post.callback(cog, ctx, 1, other_channel)

        ctx.send.assert_awaited_once()
        resolve_mock.assert_not_awaited()

    asyncio.run(run())


def test_role_menu_events_auto_refreshes_updated_menus(monkeypatch):
    import datetime
    from cogs_hidden.interactions import RoleMenuEvents

    async def run():
        t0 = datetime.datetime(2026, 12, 21, 8, 0, 0, tzinfo=datetime.timezone.utc)
        t1 = datetime.datetime(2026, 12, 21, 8, 0, 10, tzinfo=datetime.timezone.utc)
        db = MagicMock()
        db.fetch = AsyncMock(return_value=[{"id": 7, "guild_id": 1, "updated_at": t1}])
        bot = _make_bot(db=db)
        cog = RoleMenuEvents(bot)
        cog._last_sync_at = t0

        refresh_mock = AsyncMock(return_value=True)
        monkeypatch.setattr("cogs_hidden.interactions.refresh_menu", refresh_mock)

        count = await cog.sync_updated_menus_once()
        assert count == 1
        refresh_mock.assert_awaited_once_with(bot, 7, 1)
        assert cog._last_sync_at == t1

    asyncio.run(run())
