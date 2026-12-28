from __future__ import annotations

import asyncio
import datetime
from types import SimpleNamespace
from typing import Any, cast

import discord

from cogs_hidden.guild_logs import GuildLogs
from core.entitlements import Tier


class _Entitlements:
    async def tier_for(self, guild_id: int) -> Tier:
        return Tier.PRO


class _FakeBot:
    db = None
    can_read_message_content = True
    entitlements = _Entitlements()

    def __init__(self) -> None:
        self.sent_logs: list[tuple[Any, discord.ui.Container]] = []

    def get_guild(self, guild_id: int):
        return None

    async def send_log(self, channel: Any, *, container: discord.ui.Container) -> None:
        self.sent_logs.append((channel, container))


def _container_text(container: discord.ui.Container) -> str:
    return "\n".join(
        item.content
        for item in container.walk_children()
        if isinstance(item, discord.ui.TextDisplay)
    )


def _make_cog() -> tuple[GuildLogs, _FakeBot]:
    bot = _FakeBot()
    cog = GuildLogs(cast(Any, bot))
    fake_channel = cast(discord.TextChannel, SimpleNamespace(id=999, mention="<#999>"))
    cog._config_cache[1] = (fake_channel, frozenset({"all"}))
    return cog, bot


def test_on_message_edit_truncates_long_content_and_includes_jump_url() -> None:
    cog, bot = _make_cog()
    author = SimpleNamespace(
        id=42,
        bot=False,
        mention="<@42>",
        display_avatar=SimpleNamespace(url="https://example.com/a.png"),
        __str__=lambda self: "Alice#0001",
    )
    ch = SimpleNamespace(id=10, mention="<#10>")
    before = SimpleNamespace(
        guild=SimpleNamespace(id=1),
        author=author,
        channel=ch,
        content="a" * 1500,
    )
    after = SimpleNamespace(
        guild=SimpleNamespace(id=1),
        id=555,
        author=author,
        channel=ch,
        content="",
        jump_url="https://discord.com/channels/1/10/555",
    )
    asyncio.run(cog.on_message_edit(cast(Any, before), cast(Any, after)))
    assert len(bot.sent_logs) == 1
    text = _container_text(bot.sent_logs[0][1])
    assert "Message Edited" in text
    assert "Jump to message" in text
    assert "**Before**\n" in text
    assert "**After**\n*None*" in text


def test_on_bulk_message_delete_handles_empty_list() -> None:
    cog, bot = _make_cog()
    asyncio.run(cog.on_bulk_message_delete([]))
    assert bot.sent_logs == []


def test_on_invite_create_and_delete_do_not_require_invite_id() -> None:
    cog, bot = _make_cog()
    inviter = SimpleNamespace(
        id=77,
        mention="<@77>",
        display_avatar=SimpleNamespace(url="https://example.com/u.png"),
        __str__=lambda self: "Bob#0002",
    )
    invite = SimpleNamespace(
        guild=SimpleNamespace(id=1),
        code="abc123",
        channel=SimpleNamespace(mention="<#10>"),
        inviter=inviter,
        max_uses=0,
        expires_at=None,
    )
    asyncio.run(cog.on_invite_create(cast(Any, invite)))
    asyncio.run(cog.on_invite_delete(cast(Any, invite)))
    assert len(bot.sent_logs) == 2
    t0 = _container_text(bot.sent_logs[0][1])
    t1 = _container_text(bot.sent_logs[1][1])
    assert "Invite Code: abc123" in t0
    assert "Never" in t0
    assert "Invite Code: abc123" in t1


def test_on_guild_role_update_logs_name_even_when_position_shifts_by_one() -> None:
    cog, bot = _make_cog()
    role_before = SimpleNamespace(
        id=50,
        guild=SimpleNamespace(id=1),
        mention="<@&50>",
        name="Old",
        color=discord.Color.default(),
        hoist=False,
        mentionable=False,
        position=2,
        permissions=discord.Permissions.none(),
    )
    role_after = SimpleNamespace(
        id=50,
        guild=SimpleNamespace(id=1),
        mention="<@&50>",
        name="New",
        color=discord.Color.default(),
        hoist=False,
        mentionable=False,
        position=3,
        permissions=discord.Permissions.none(),
    )
    asyncio.run(cog.guild_role_update(cast(Any, role_before), cast(Any, role_after)))
    assert len(bot.sent_logs) == 1
    assert "**Name**\n`Old` ➜ `New`" in _container_text(bot.sent_logs[0][1])


def test_on_voice_state_update_uses_utc_timestamp() -> None:
    cog, bot = _make_cog()
    member = SimpleNamespace(
        id=12,
        guild=SimpleNamespace(id=1),
        mention="<@12>",
        display_avatar=SimpleNamespace(url="https://example.com/v.png"),
        __str__=lambda self: "Carol#0003",
    )
    before = SimpleNamespace(channel=None)
    after = SimpleNamespace(channel=SimpleNamespace(mention="<#88>"))
    asyncio.run(
        cog.on_voice_state_update(
            cast(Any, member), cast(Any, before), cast(Any, after)
        )
    )
    assert len(bot.sent_logs) == 1
    text = _container_text(bot.sent_logs[0][1])
    assert "<t:" in text


def test_all_modules_sends_member_events_on_free_tier() -> None:
    class _FreeEntitlements:
        async def tier_for(self, guild_id: int) -> Tier:
            return Tier.FREE

    class _Role:
        def __init__(self, role_id: int) -> None:
            self.id = role_id
            self.mention = f"<@&{role_id}>"

        def is_default(self) -> bool:
            return False

    cog, bot = _make_cog()
    bot.entitlements = _FreeEntitlements()

    role_a = _Role(1)
    role_b = _Role(2)
    before = SimpleNamespace(
        id=42,
        guild=SimpleNamespace(id=1),
        roles=[role_a],
        nick=None,
        mention="<@42>",
        __str__=lambda self: "Alice#0001",
    )
    after = SimpleNamespace(
        id=42,
        guild=SimpleNamespace(id=1),
        roles=[role_a, role_b],
        nick="Ali",
        mention="<@42>",
        __str__=lambda self: "Alice#0001",
    )
    asyncio.run(cog.member_role_update(cast(Any, before), cast(Any, after)))
    asyncio.run(cog.member_nickname_update(cast(Any, before), cast(Any, after)))
    assert len(bot.sent_logs) == 2
    assert "Member Roles Updated" in _container_text(bot.sent_logs[0][1])
    assert "Nickname Updated" in _container_text(bot.sent_logs[1][1])


def test_on_member_remove_kick_then_leave_does_not_deadlock() -> None:
    async def run() -> None:
        cog, bot = _make_cog()
        bot.loop = asyncio.get_running_loop()  # type: ignore[attr-defined]
        kicker = SimpleNamespace(
            id=100,
            mention="<@100>",
            __str__=lambda self: "Mod#0001",
        )
        guild = SimpleNamespace(id=1, member_count=10, get_member=lambda _id: kicker)
        kicked_member = SimpleNamespace(
            id=201,
            guild=guild,
            roles=[],
            joined_at=None,
            mention="<@201>",
            display_avatar=SimpleNamespace(url="https://example.com/1.png"),
            __str__=lambda self: "Kicked#0001",
        )
        left_member = SimpleNamespace(
            id=202,
            guild=guild,
            roles=[],
            joined_at=None,
            mention="<@202>",
            display_avatar=SimpleNamespace(url="https://example.com/2.png"),
            __str__=lambda self: "Left#0002",
        )

        async def fake_check_if_kick(member: Any) -> Any:
            return kicker if member.id == 201 else None

        cog.check_if_kick = fake_check_if_kick  # type: ignore[method-assign]
        await asyncio.wait_for(
            cog.on_member_remove(cast(Any, kicked_member)), timeout=1.0
        )
        await asyncio.wait_for(
            cog.on_member_remove(cast(Any, left_member)), timeout=1.0
        )
        assert len(bot.sent_logs) == 2
        assert "Member Kicked" in _container_text(bot.sent_logs[0][1])
        assert "Member Left" in _container_text(bot.sent_logs[1][1])

    asyncio.run(run())


def test_send_log_disables_everyone_roles_and_user_pings() -> None:
    from unittest.mock import AsyncMock
    from core.bot import Lucent

    async def run() -> None:
        webhook = SimpleNamespace(send=AsyncMock())
        channel = SimpleNamespace(id=55, send=AsyncMock())
        bot = SimpleNamespace(
            user=SimpleNamespace(
                name="Lucent",
                display_avatar=SimpleNamespace(url="https://example.com/bot.png"),
            ),
            logging_webhooks={},
            get_logging_webhook=AsyncMock(return_value=webhook),
        )
        view = discord.ui.LayoutView(timeout=None)

        await Lucent.send_log(cast(Any, bot), cast(Any, channel), view=view)
        webhook_mentions = webhook.send.await_args.kwargs["allowed_mentions"]
        assert webhook_mentions.everyone is False
        assert webhook_mentions.roles is False
        assert webhook_mentions.users is False
        assert webhook_mentions.replied_user is False

        bot.get_logging_webhook = AsyncMock(return_value=None)
        await Lucent.send_log(cast(Any, bot), cast(Any, channel), view=view)
        channel_mentions = channel.send.await_args.kwargs["allowed_mentions"]
        assert channel_mentions.everyone is False
        assert channel_mentions.roles is False
        assert channel_mentions.users is False
        assert channel_mentions.replied_user is False

    asyncio.run(run())
