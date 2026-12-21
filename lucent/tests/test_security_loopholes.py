"""Unit tests for role hierarchy and cross-guild channel guards across cogs."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from cogs.mod import Mod
from cogs.safety import AntiAlts, AutoModeration
from cogs.tickets import Tickets


def _make_bot():
    bot = MagicMock()
    bot.db = MagicMock()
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


def _make_ctx(bot, *, guild_id: int = 1, author_top: int = 10, bot_top: int = 20):
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.owner_id = 999
    owner = MagicMock(spec=discord.Member)
    owner.id = 999
    guild.owner = owner

    me = MagicMock(spec=discord.Member)
    me.top_role = _make_role(role_id=2, position=bot_top)
    guild.me = me

    author = MagicMock(spec=discord.Member)
    author.id = 123
    author.top_role = _make_role(role_id=3, position=author_top)

    ctx = MagicMock()
    ctx.bot = bot
    ctx.guild = guild
    ctx.author = author
    ctx.send = AsyncMock()
    return ctx


def test_mod_role_hierarchy_blocks_escalation():
    async def run():
        bot = _make_bot()
        cog = Mod(bot)
        ctx = _make_ctx(bot, author_top=10, bot_top=20)
        target = MagicMock(spec=discord.Member)
        target.roles = []
        target.add_roles = AsyncMock()
        target.remove_roles = AsyncMock()

        high_role = _make_role(role_id=50, position=15)
        high_role.delete = AsyncMock()
        ctx.guild.roles = [high_role]

        await cog._addrole(ctx, target, role=high_role)
        await cog._removerole(ctx, target, role=high_role)
        await cog._clone_role(ctx, high_role)
        await cog._delete_role(ctx, role=high_role)

        target.add_roles.assert_not_awaited()
        target.remove_roles.assert_not_awaited()
        high_role.delete.assert_not_awaited()
        assert ctx.send.await_count == 4

    asyncio.run(run())


def test_mod_blocks_cross_guild_channel_actions():
    async def run():
        bot = _make_bot()
        cog = Mod(bot)
        cog.log_service = MagicMock()
        cog.log_service.set_channel = AsyncMock()
        ctx = _make_ctx(bot, guild_id=1)

        other_ch = MagicMock(spec=discord.TextChannel)
        other_ch.guild = SimpleNamespace(id=2)
        other_ch.delete = AsyncMock()
        other_ch.set_permissions = AsyncMock()

        await cog._set_logs(ctx, other_ch)
        await cog._delete_channel(ctx, other_ch)
        await cog._lock_channel(ctx, channel=other_ch)
        await cog._unlock_channel(ctx, channel=other_ch)
        await cog._hide(ctx, channel=other_ch)
        await cog._expose(ctx, channel=other_ch)

        cog.log_service.set_channel.assert_not_awaited()
        other_ch.delete.assert_not_awaited()
        other_ch.set_permissions.assert_not_awaited()
        assert ctx.send.await_count == 6

    asyncio.run(run())


def test_tickets_and_safety_block_cross_guild_and_role_escalation():
    async def run():
        bot = _make_bot()
        ctx = _make_ctx(bot, guild_id=1, author_top=10, bot_top=20)
        other_ch = MagicMock(spec=discord.TextChannel)
        other_ch.guild = SimpleNamespace(id=2)
        other_ch.send = AsyncMock()

        tickets_cog = Tickets(bot)
        await tickets_cog.tsetup.callback(tickets_cog, ctx, other_ch, "Support")
        other_ch.send.assert_not_awaited()

        automod_cog = AutoModeration(bot)
        await automod_cog.automod_override.callback(
            automod_cog, ctx, other_ch, "message_spam", "off"
        )

        antialt_cog = AntiAlts(bot)
        antialt_cog._get_data = AsyncMock()
        await antialt_cog.antialt_role.callback(
            antialt_cog, ctx, _make_role(position=15)
        )
        antialt_cog._get_data.assert_not_awaited()

    asyncio.run(run())


def test_warnings_and_softban_enforce_permissions_and_hierarchy():
    async def run():
        bot = _make_bot()
        cog = Mod(bot)
        cog.moderation = MagicMock()
        cog.moderation.resolve_identifier = AsyncMock()
        cog.moderation.list_cases = AsyncMock(return_value=[])

        ctx = _make_ctx(bot, author_top=10, bot_top=20)
        ctx.author.guild_permissions = SimpleNamespace(manage_messages=False)

        other = MagicMock(spec=discord.Member)
        other.id = 555
        other.top_role = _make_role(role_id=9, position=15)

        # Non-mod cannot delete, clear, or view another member's warnings
        await cog.warnings.callback(cog, ctx, other, warn_id="abc")
        await cog.warnings.callback(cog, ctx, other, clear=True)
        await cog.warnings.callback(cog, ctx, other)
        cog.moderation.resolve_identifier.assert_not_awaited()
        cog.moderation.list_cases.assert_not_awaited()

        # Soft-ban respects hierarchy
        ctx.guild.get_member = MagicMock(return_value=other)
        ctx.guild.ban = AsyncMock()
        await cog.ban.callback(cog, ctx, str(other.id), soft=True)
        ctx.guild.ban.assert_not_awaited()

    asyncio.run(run())
