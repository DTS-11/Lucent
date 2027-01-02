"""Configurable guild logging listeners.

Contains the internal cog that records moderation, role, channel, emoji, and
member changes to configured log channels.
"""

import asyncio
import time
from collections import defaultdict
from typing import Any, List, Sequence, Union

import discord
from discord.utils import escape_markdown
from humanfriendly import format_timespan

from core.bot import Lucent
from core.cog import Cog
from core.database import run_with_db_retry
from core.entitlements import Feature, Tier, minimum_tier
from utils.container import (
    green_container,
    make_container,
    orange_container,
    red_container,
)
from utils.formats import format_date

_FALLBACK_GUILD_ICON = "https://cdn.discordapp.com/embed/avatars/1.png"
_CONFIG_CACHE_TTL_SECONDS = 300.0
_CONFIG_ERROR_CACHE_TTL_SECONDS = 30.0
_DB_ERROR = object()


def _truncate(text: str, limit: int = 1024) -> str:
    """Truncate text to fit Discord embed limits."""
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _avatar_url(user: discord.abc.User | None) -> str | None:
    """Return a user's display avatar URL, if available."""
    if user is None:
        return None
    return user.display_avatar.url


def _guild_icon(guild: discord.Guild | None) -> str:
    """Return the guild icon URL or Discord's default fallback icon."""
    if guild is not None and guild.icon is not None:
        return guild.icon.url
    return _FALLBACK_GUILD_ICON


def _format_user(user: discord.abc.User | None) -> str:
    """Format a user with mention, escaped tag, and ID."""
    if user is None:
        return "Unknown"
    return f"{user.mention} ({escape_markdown(str(user))} · `{user.id}`)"


def _format_text_block(text: str | None, *, limit: int = 1000) -> str:
    """Format optional text safely for an embed field."""
    if not text:
        return "*None*"
    return _truncate(text, limit)


def _format_mentions(items: Sequence[Any], *, empty: str = "None") -> str:
    """Format a sequence of channels or roles into mentions."""
    if not items:
        return empty
    mentions = [getattr(item, "mention", str(item)) for item in items]
    return _truncate(", ".join(mentions), 1024)


def _format_enum(value: Any) -> str:
    """Turn a Discord enum or string into a readable title-cased label."""
    name = getattr(value, "name", None)
    if isinstance(name, str):
        return name.replace("_", " ").title()
    return str(value).replace("_", " ").title()


def _format_automod_actions(actions: Sequence[discord.AutoModRuleAction]) -> str:
    """Format AutoMod actions into a readable summary."""
    if not actions:
        return "None"
    parts: list[str] = []
    for action in actions:
        label = _format_enum(action.type)
        details: list[str] = []
        if getattr(action, "channel_id", None):
            details.append(f"<#{action.channel_id}>")
        if getattr(action, "duration", None):
            details.append(format_timespan(action.duration.total_seconds()))
        if details:
            parts.append(f"{label} ({', '.join(details)})")
        else:
            parts.append(label)
    return _truncate(", ".join(parts), 1024)


class GuildLogs(Cog):
    """Log everything in your server!"""

    def __init__(self, bot: Lucent):
        self.bot: Lucent = bot
        self.recent_kicks = defaultdict(set)
        self.lock = asyncio.Lock()
        self._config_cache: dict[
            int, tuple[discord.TextChannel | None, frozenset[str]]
        ] = {}
        self._config_cache_expires: dict[int, float] = {}

    def clear_config_cache(self, guild_id: int | None = None) -> None:
        """Invalidate the cached guild log configuration.

        Other cogs call this after changing logging settings and on guild
        removal, so this is the single cache invalidation entrypoint.
        """
        if guild_id is None:
            self._config_cache.clear()
            self._config_cache_expires.clear()
        else:
            self._config_cache.pop(guild_id, None)
            self._config_cache_expires.pop(guild_id, None)

    async def _guild_log_config(
        self, guild_id: int
    ) -> tuple[discord.TextChannel | None, frozenset[str]]:
        """Return the configured log channel and enabled module names."""
        now = time.monotonic()
        cached = self._config_cache.get(guild_id)
        if (
            cached is not None
            and self._config_cache_expires.get(guild_id, float("inf")) > now
        ):
            return cached

        result: tuple[discord.TextChannel | None, frozenset[str]] = (None, frozenset())
        if self.bot.db is not None:
            row = await run_with_db_retry(
                lambda: self.bot.db.fetchrow(
                    "SELECT log_channel_id, log_modules FROM guild_config WHERE guild_id=$1",
                    guild_id,
                ),
                pool=self.bot.db,
                label=f"Guild log config lookup (guild {guild_id})",
                default=_DB_ERROR,
            )
            if row is _DB_ERROR:
                fallback = cached if cached is not None else result
                self._config_cache[guild_id] = fallback
                self._config_cache_expires[guild_id] = (
                    time.monotonic() + _CONFIG_ERROR_CACHE_TTL_SECONDS
                )
                return fallback
            if row and row["log_channel_id"] is not None:
                guild = self.bot.get_guild(guild_id)
                channel = guild.get_channel(row["log_channel_id"]) if guild else None
                if channel is None and guild is not None:
                    try:
                        channel = await guild.fetch_channel(row["log_channel_id"])
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        channel = None
                if not isinstance(channel, discord.TextChannel):
                    channel = None
                modules = frozenset(
                    str(name).lower()
                    for name in (
                        row["log_modules"]
                        if row["log_modules"] is not None
                        else ("all",)
                    )
                )
                result = (channel, modules)

        self._config_cache[guild_id] = result
        ttl = (
            _CONFIG_ERROR_CACHE_TTL_SECONDS
            if self.bot.db is None
            else _CONFIG_CACHE_TTL_SECONDS
        )
        self._config_cache_expires[guild_id] = time.monotonic() + ttl
        return result

    async def get_logs_channel(self, guild_id: int) -> Union[discord.TextChannel, None]:
        """Return the configured log channel, if it is still reachable."""
        channel, _ = await self._guild_log_config(guild_id)
        return channel

    async def check_log_enabled(self, guild_id: int, module_type: str) -> bool:
        """Return whether ``module_type`` or ``all`` logging is enabled."""
        _, modules = await self._guild_log_config(guild_id)
        module = module_type.lower()
        service = getattr(self.bot, "entitlements", None)
        tier = await service.tier_for(guild_id) if service is not None else Tier.FREE
        advanced = {"integrations", "invites", "messages", "voice"}
        if module in advanced and tier < minimum_tier(Feature.LOGGING_ADVANCED):
            return False
        if module == "all":
            return "all" in modules and tier >= minimum_tier(Feature.LOGGING_ADVANCED)
        return "all" in modules or module in modules

    async def _is_enabled(
        self, guild_id: int, module_type: str
    ) -> discord.TextChannel | None:
        """Return the log channel if logging for ``module_type`` is enabled."""
        channel = await self.get_logs_channel(guild_id)
        if not channel:
            return None
        if await self.check_log_enabled(guild_id, module_type):
            return channel
        return None

    @Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message):
        if not before.guild or not after.guild:
            return
        if before.author.bot:
            return
        if before.content == after.content:
            return

        channel = await self._is_enabled(before.guild.id, "messages")
        if not channel:
            return

        c = green_container(
            title="Message Edited",
            description=(
                f"> **Author:** {_format_user(before.author)}\n"
                f"> **Channel:** {before.channel.mention}\n"
                f"> **Message:** [Jump to message]({after.jump_url}) (`{after.id}`)"
            ),
            header=f"-# {before.author}",
            fields=[
                ("Before", _format_text_block(before.content)),
                ("After", _format_text_block(after.content)),
            ],
            footer=f"User ID: {before.author.id} · Message ID: {after.id}",
            timestamp=True,
        )

        await self.bot.send_log(channel, container=c)

    @Cog.listener()
    async def on_message_delete(self, msg: discord.Message):
        if not msg.guild or msg.author.bot:
            return

        channel = await self._is_enabled(msg.guild.id, "messages")
        if not channel:
            return

        metadata = (
            f"> **Author:** {_format_user(msg.author)}\n"
            f"> **Channel:** {msg.channel.mention}\n"
            f"> **Sent:** {format_date(msg.created_at)}\n"
            f"> **Message ID:** `{msg.id}`"
        )

        body_parts: list[str] = [metadata]
        if msg.content:
            body_parts.append(f"**Content**\n{_truncate(msg.content, 2000)}")
        elif not msg.attachments:
            body_parts.append("**Content**\n*No text content*")

        if msg.attachments:
            attachment_lines = "\n".join(
                f"• [{escape_markdown(a.filename)}]({a.proxy_url})"
                for a in msg.attachments[:10]
            )
            if len(msg.attachments) > 10:
                attachment_lines += f"\n• *...and {len(msg.attachments) - 10} more*"
            body_parts.append(
                f"**Attachments ({len(msg.attachments)})**\n{attachment_lines}"
            )

        first_attachment = msg.attachments[0] if msg.attachments else None
        image_url = (
            first_attachment.proxy_url
            if (
                first_attachment
                and first_attachment.content_type
                and first_attachment.content_type.startswith("image/")
            )
            else None
        )

        c = red_container(
            title="Message Deleted",
            description=_truncate("\n\n".join(body_parts), 3800),
            header=f"-# {msg.author}",
            image_url=image_url,
            footer=f"User ID: {msg.author.id} · Message ID: {msg.id}",
            timestamp=True,
        )

        await self.bot.send_log(channel, container=c)

    @Cog.listener()
    async def on_bulk_message_delete(self, msgs: List[discord.Message]):
        if not msgs or not msgs[0].guild:
            return

        guild = msgs[0].guild
        channel = await self._is_enabled(guild.id, "messages")
        if not channel:
            return

        target_channel = msgs[0].channel
        authors: list[str] = []
        seen_ids: set[int] = set()
        for m in msgs:
            if m.author.id not in seen_ids:
                seen_ids.add(m.author.id)
                authors.append(f"{m.author.mention} (`{m.author.id}`)")

        author_summary = ", ".join(authors[:5])
        if len(authors) > 5:
            author_summary += f" *+{len(authors) - 5} more*"

        c = red_container(
            title="Bulk Messages Deleted",
            description=(
                f"> **Channel:** {target_channel.mention}\n"
                f"> **Count:** {len(msgs)} messages\n"
                f"> **Authors ({len(authors)}):** {author_summary or 'Unknown'}"
            ),
            footer=f"Channel ID: {target_channel.id}",
            timestamp=True,
        )

        await self.bot.send_log(channel, container=c)

    @Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.User):
        channel = await self._is_enabled(guild.id, "mod")
        if not channel:
            return

        reason = None
        moderator = None
        try:
            async for entry in guild.audit_logs(
                limit=5, action=discord.AuditLogAction.ban
            ):
                if (
                    entry.target
                    and entry.target.id == user.id
                    and (discord.utils.utcnow() - entry.created_at).total_seconds() < 15
                ):
                    reason = entry.reason
                    moderator = entry.user
                    break
        except discord.errors.Forbidden:
            pass

        lines = [f"> **User:** {_format_user(user)}"]
        if moderator is not None:
            lines.append(f"> **Moderator:** {_format_user(moderator)}")
        lines.append(f"> **Reason:** {reason or 'No reason provided'}")

        c = red_container(
            title="Member Banned",
            description="\n".join(lines),
            header=f"-# {user}",
            footer=f"User ID: {user.id}",
            timestamp=True,
        )

        await self.bot.send_log(channel, container=c)

    @Cog.listener()
    async def on_member_unban(self, guild: discord.Guild, user: discord.User):
        channel = await self._is_enabled(guild.id, "mod")
        if not channel:
            return

        reason = None
        moderator = None
        try:
            async for entry in guild.audit_logs(
                limit=5, action=discord.AuditLogAction.unban
            ):
                if (
                    entry.target
                    and entry.target.id == user.id
                    and (discord.utils.utcnow() - entry.created_at).total_seconds() < 15
                ):
                    reason = entry.reason
                    moderator = entry.user
                    break
        except discord.errors.Forbidden:
            pass

        lines = [f"> **User:** {_format_user(user)}"]
        if moderator is not None:
            lines.append(f"> **Moderator:** {_format_user(moderator)}")
        lines.append(f"> **Reason:** {reason or 'No reason provided'}")

        c = green_container(
            title="Member Unbanned",
            description="\n".join(lines),
            header=f"-# {user}",
            footer=f"User ID: {user.id}",
            timestamp=True,
        )

        await self.bot.send_log(channel, container=c)

    @Cog.listener(name="on_member_join")
    async def send_join_log(self, member: discord.Member):
        channel = await self._is_enabled(member.guild.id, "joins")
        if not channel:
            return

        account_age = format_timespan(
            max(0.0, (discord.utils.utcnow() - member.created_at).total_seconds())
        )
        c = green_container(
            title="Member Joined",
            description=(
                f"> **Member:** {_format_user(member)}\n"
                f"> **Account Created:** {format_date(member.created_at)} ({account_age} ago)\n"
                f"> **Member Count:** {member.guild.member_count}"
            ),
            header=f"-# {member}",
            thumbnail_url=_avatar_url(member),
            footer=f"User ID: {member.id}",
            timestamp=True,
        )

        await self.bot.send_log(channel, container=c)

    @Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        kick_info = await self.check_if_kick(member)
        if kick_info:
            if isinstance(kick_info, tuple) and len(kick_info) == 2:
                kicker, entry_id = kick_info
                async with self.lock:
                    if entry_id in self.recent_kicks[member.guild.id]:
                        return
                    self.recent_kicks[member.guild.id].add(entry_id)
                    self.bot.loop.create_task(
                        self.remove_from_recent_kicks(member.guild.id, entry_id)
                    )
            else:
                kicker = kick_info
            await self.handle_kick(member, kicker)
        else:
            await self.handle_leave(member)

    async def check_if_kick(self, member: discord.Member):
        try:
            async for entry in member.guild.audit_logs(
                limit=5, action=discord.AuditLogAction.kick
            ):
                if (
                    entry.target
                    and entry.target.id == member.id
                    and (discord.utils.utcnow() - entry.created_at).total_seconds() < 15
                ):
                    return (entry.user, entry.id)
        except discord.errors.Forbidden:
            pass
        return None

    async def handle_kick(
        self, member: discord.Member, kicker: Union[discord.Member, discord.User]
    ):
        if isinstance(kicker, discord.User):
            kicker = member.guild.get_member(kicker.id) or kicker

        channel = await self._is_enabled(member.guild.id, "mod")
        if channel:
            c = red_container(
                title="<:danger:1268855303768903733> Member Kicked",
                description=(
                    f"> **Member:** {_format_user(member)}\n"
                    f"> **Moderator:** {_format_user(kicker)}"
                ),
                header=f"-# {member}",
                footer=f"User ID: {member.id}",
                timestamp=True,
            )

            await self.bot.send_log(channel, container=c)

    async def remove_from_recent_kicks(self, guild_id: int, entry_id: int):
        await asyncio.sleep(30)
        async with self.lock:
            self.recent_kicks[guild_id].discard(entry_id)

    async def handle_leave(self, member: discord.Member):
        channel = await self._is_enabled(member.guild.id, "joins")
        if not channel:
            return

        role_mentions = [
            role.mention for role in reversed(member.roles) if not role.is_default()
        ]
        roles_text = (
            _truncate(" ".join(role_mentions), 1024) if role_mentions else "No roles"
        )

        c = red_container(
            title="Member Left",
            description=(
                f"> **Member:** {_format_user(member)}\n"
                f"> **Joined:** {format_date(member.joined_at) if member.joined_at else 'Unknown'}\n"
                f"> **Member Count:** {member.guild.member_count}"
            ),
            header=f"-# {member}",
            fields=[(f"Roles ({len(role_mentions)})", roles_text)],
            thumbnail_url=_avatar_url(member),
            footer=f"User ID: {member.id}",
            timestamp=True,
        )

        await self.bot.send_log(channel, container=c)

    @Cog.listener(name="on_member_update")
    async def member_role_update(self, before: discord.Member, after: discord.Member):
        if before.roles == after.roles:
            return

        channel = await self._is_enabled(before.guild.id, "member")
        if not channel:
            return

        before_set = set(before.roles)
        after_set = set(after.roles)
        added = [r for r in after.roles if r not in before_set]
        removed = [r for r in before.roles if r not in after_set]
        if not added and not removed:
            return

        lines = [f"> **Member:** {_format_user(after)}"]
        if added:
            lines.append(f"> **Added:** {_format_mentions(added)}")
        if removed:
            lines.append(f"> **Removed:** {_format_mentions(removed)}")

        c = make_container(
            title="Member Roles Updated",
            description="\n".join(lines),
            header=f"-# {after}",
            footer=f"User ID: {after.id}",
            timestamp=True,
        )

        await self.bot.send_log(channel, container=c)

    @Cog.listener(name="on_member_update")
    async def member_nickname_update(
        self, before: discord.Member, after: discord.Member
    ):
        if before.nick == after.nick:
            return

        channel = await self._is_enabled(before.guild.id, "member")
        if not channel:
            return

        before_nick = escape_markdown(before.nick) if before.nick else "*None*"
        after_nick = escape_markdown(after.nick) if after.nick else "*None*"

        c = orange_container(
            title="Nickname Updated",
            description=(
                f"> **Member:** {_format_user(after)}\n"
                f"> **Before:** {before_nick}\n"
                f"> **After:** {after_nick}"
            ),
            header=f"-# {after}",
            footer=f"User ID: {after.id}",
            timestamp=True,
        )

        await self.bot.send_log(channel, container=c)

    @Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ):
        if before.channel == after.channel:
            return

        channel = await self._is_enabled(member.guild.id, "voice")
        if not channel:
            return

        if before.channel is None and after.channel is not None:
            c = green_container(
                title="Voice Channel Joined",
                description=(
                    f"> **Member:** {_format_user(member)}\n"
                    f"> **Channel:** {after.channel.mention}"
                ),
                header=f"-# {member}",
                footer=f"User ID: {member.id}",
                timestamp=True,
            )
        elif after.channel is None and before.channel is not None:
            c = red_container(
                title="Voice Channel Left",
                description=(
                    f"> **Member:** {_format_user(member)}\n"
                    f"> **Channel:** {before.channel.mention}"
                ),
                header=f"-# {member}",
                footer=f"User ID: {member.id}",
                timestamp=True,
            )
        else:
            before_mention = before.channel.mention if before.channel else "Unknown"
            after_mention = after.channel.mention if after.channel else "Unknown"
            c = orange_container(
                title="Voice Channel Moved",
                description=(
                    f"> **Member:** {_format_user(member)}\n"
                    f"> **From:** {before_mention}\n"
                    f"> **To:** {after_mention}"
                ),
                header=f"-# {member}",
                footer=f"User ID: {member.id}",
                timestamp=True,
            )

        await self.bot.send_log(channel, container=c)

    @Cog.listener()
    async def on_guild_role_create(self, role: discord.Role):
        channel = await self._is_enabled(role.guild.id, "roles")
        if not channel:
            return

        c = green_container(
            title="Role Created",
            description=(
                f"> **Role:** {role.mention} (`{role.id}`)\n"
                f"> **Name:** {escape_markdown(role.name)}\n"
                f"> **Color:** `{role.color}`\n"
                f"> **Hoisted:** `{role.hoist}` · **Mentionable:** `{role.mentionable}`"
            ),
            footer=f"Role ID: {role.id}",
            timestamp=True,
        )

        await self.bot.send_log(channel, container=c)

    @Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role):
        channel = await self._is_enabled(role.guild.id, "roles")
        if not channel:
            return

        c = red_container(
            title="Role Deleted",
            description=(
                f"> **Name:** {escape_markdown(role.name)}\n"
                f"> **Color:** `{role.color}`\n"
                f"> **Role ID:** `{role.id}`"
            ),
            footer=f"Role ID: {role.id}",
            timestamp=True,
        )

        await self.bot.send_log(channel, container=c)

    @Cog.listener(name="on_guild_role_update")
    async def guild_role_update(self, before: discord.Role, after: discord.Role):
        channel = await self._is_enabled(before.guild.id, "roles")
        if not channel:
            return

        fields: list[tuple[str, str]] = []

        if before.name != after.name:
            fields.append(("Name", f"`{before.name}` ➜ `{after.name}`"))

        if before.color != after.color:
            fields.append(("Color", f"`{before.color}` ➜ `{after.color}`"))

        if before.hoist != after.hoist:
            fields.append(("Hoisted", f"`{before.hoist}` ➜ `{after.hoist}`"))

        if before.mentionable != after.mentionable:
            fields.append(
                ("Mentionable", f"`{before.mentionable}` ➜ `{after.mentionable}`")
            )

        # Ignore single-step position shifts when nothing else changed to avoid noise.
        if before.position != after.position and (
            abs(before.position - after.position) > 1 or fields
        ):
            fields.append(("Position", f"`{before.position}` ➜ `{after.position}`"))

        if before.permissions != after.permissions:
            before_perms = dict(before.permissions)
            after_perms = dict(after.permissions)
            perm_lines = [
                f"**{name.replace('_', ' ').title()}:** `{before_perms[name]}` ➜ `{after_perms[name]}`"
                for name in before_perms
                if before_perms[name] != after_perms[name]
            ]
            if perm_lines:
                fields.append(("Permissions", _truncate("\n".join(perm_lines), 1024)))

        if not fields:
            return

        c = orange_container(
            title="Role Updated",
            description=f"> **Role:** {after.mention} (`{after.id}`)",
            fields=fields,
            footer=f"Role ID: {before.id}",
            timestamp=True,
        )
        await self.bot.send_log(channel, container=c)

    @Cog.listener(name="on_guild_update")
    async def guild_update_log(self, before: discord.Guild, after: discord.Guild):
        channel = await self._is_enabled(before.id, "guild")
        if not channel:
            return

        fields: list[tuple[str, str]] = []

        if before.afk_channel != after.afk_channel:
            fields.append(
                ("AFK Channel", f"`{before.afk_channel}` ➜ `{after.afk_channel}`")
            )

        if before.afk_timeout != after.afk_timeout:
            fields.append(
                (
                    "AFK Timeout",
                    f"`{format_timespan(before.afk_timeout)}` ➜ `{format_timespan(after.afk_timeout)}`",
                )
            )

        if before.banner != after.banner:
            fields.append(
                (
                    "Banner",
                    f"{'`None`' if before.banner is None else f'[Before]({before.banner.url})'} ➜ "
                    f"{'`None`' if after.banner is None else f'[After]({after.banner.url})'}",
                )
            )

        if before.default_notifications != after.default_notifications:
            fields.append(
                (
                    "Default Notifications",
                    f"`{_format_enum(before.default_notifications)}` ➜ `{_format_enum(after.default_notifications)}`",
                )
            )

        if before.description != after.description:
            fields.append(
                (
                    "Description",
                    f"{_format_text_block(before.description, limit=450)} ➜ "
                    f"{_format_text_block(after.description, limit=450)}",
                )
            )

        if before.icon != after.icon:
            fields.append(
                (
                    "Icon",
                    f"{'`None`' if before.icon is None else f'[Before]({before.icon.url})'} ➜ "
                    f"{'`None`' if after.icon is None else f'[After]({after.icon.url})'}",
                )
            )

        if before.mfa_level != after.mfa_level:
            fields.append(
                (
                    "2FA Requirement",
                    f"`{before.mfa_level == discord.MFALevel.require_2fa}` ➜ `{after.mfa_level == discord.MFALevel.require_2fa}`",
                )
            )

        if before.name != after.name:
            fields.append(("Name", f"`{before.name}` ➜ `{after.name}`"))

        if before.owner != after.owner:
            fields.append(
                ("Owner", f"{_format_user(before.owner)} ➜ {_format_user(after.owner)}")
            )

        if before.public_updates_channel != after.public_updates_channel:
            fields.append(
                (
                    "Community Updates Channel",
                    f"`{before.public_updates_channel}` ➜ `{after.public_updates_channel}`",
                )
            )

        if before.rules_channel != after.rules_channel:
            fields.append(
                (
                    "Rules Channel",
                    f"`{before.rules_channel}` ➜ `{after.rules_channel}`",
                )
            )

        if before.splash != after.splash:
            fields.append(
                (
                    "Invite Splash",
                    f"{'`None`' if before.splash is None else f'[Before]({before.splash.url})'} ➜ "
                    f"{'`None`' if after.splash is None else f'[After]({after.splash.url})'}",
                )
            )

        if before.system_channel != after.system_channel:
            fields.append(
                (
                    "System Channel",
                    f"`{before.system_channel}` ➜ `{after.system_channel}`",
                )
            )

        if not fields:
            return

        c = orange_container(
            title="Server Updated",
            header=f"-# {after.name}",
            fields=fields,
            footer=f"Server ID: {after.id}",
            timestamp=True,
        )
        await self.bot.send_log(channel, container=c)

    @Cog.listener()
    async def on_guild_emojis_update(
        self,
        guild: discord.Guild,
        before: Sequence[discord.Emoji],
        after: Sequence[discord.Emoji],
    ):
        channel = await self._is_enabled(guild.id, "guild")
        if not channel:
            return

        before_by_id = {emoji.id: emoji for emoji in before}
        after_by_id = {emoji.id: emoji for emoji in after}
        for emoji_id in sorted(set(before_by_id) | set(after_by_id)):
            old = before_by_id.get(emoji_id)
            new = after_by_id.get(emoji_id)
            emoji = new or old
            if emoji is None:
                continue

            if old is None:
                title, builder = "Emoji Created", green_container
            elif new is None:
                title, builder = "Emoji Deleted", red_container
            else:
                title, builder = "Emoji Updated", orange_container

            fields: list[tuple[str, str]] = []
            if old is not None and new is not None:
                changes = (
                    ("Name", "name"),
                    ("Animated", "animated"),
                    ("Available", "available"),
                    ("Managed", "managed"),
                    ("Colons Required", "require_colons"),
                )
                for label, attribute in changes:
                    old_value = getattr(old, attribute, None)
                    new_value = getattr(new, attribute, None)
                    if old_value != new_value:
                        fields.append((label, f"`{old_value}` ➜ `{new_value}`"))

            c = builder(
                title=title,
                description=(
                    f"> **Emoji:** {emoji} (`:{emoji.name}:`)\n"
                    f"> **Emoji ID:** `{emoji.id}`\n"
                    f"> **Created by:** {emoji.user or 'Unknown'}\n"
                    f"> **Created at:** {format_date(emoji.created_at)}\n"
                    f"> **URL:** [View Image]({emoji.url})"
                ),
                fields=fields or None,
                thumbnail_url=emoji.url,
                footer=f"Emoji ID: {emoji.id}",
                timestamp=True,
            )
            await self.bot.send_log(channel, container=c)

    @Cog.listener()
    async def on_guild_stickers_update(
        self,
        guild: discord.Guild,
        before: Sequence[discord.GuildSticker],
        after: Sequence[discord.GuildSticker],
    ):
        channel = await self._is_enabled(guild.id, "guild")
        if not channel:
            return

        before_by_id = {sticker.id: sticker for sticker in before}
        after_by_id = {sticker.id: sticker for sticker in after}
        for sticker_id in sorted(set(before_by_id) | set(after_by_id)):
            old = before_by_id.get(sticker_id)
            new = after_by_id.get(sticker_id)
            sticker = new or old
            if sticker is None:
                continue

            if old is None:
                title, builder = "Sticker Created", green_container
            elif new is None:
                title, builder = "Sticker Deleted", red_container
            else:
                title, builder = "Sticker Updated", orange_container

            fields: list[tuple[str, str]] = []
            if old is not None and new is not None:
                changes = (
                    ("Name", "name"),
                    ("Description", "description"),
                    ("Available", "available"),
                    ("Emoji", "emoji"),
                )
                for label, attribute in changes:
                    old_value = getattr(old, attribute, None)
                    new_value = getattr(new, attribute, None)
                    if old_value != new_value:
                        fields.append((label, f"`{old_value}` ➜ `{new_value}`"))

            c = builder(
                title=title,
                description=(
                    f"> **Sticker:** {escape_markdown(sticker.name)}\n"
                    f"> **Sticker ID:** `{sticker.id}`\n"
                    f"> **Format:** `{_format_enum(sticker.format)}`\n"
                    f"> **Created by:** {sticker.user or 'Unknown'}\n"
                    f"> **Created at:** {format_date(sticker.created_at)}\n"
                    f"> **URL:** [View Sticker]({sticker.url})"
                ),
                fields=fields or None,
                thumbnail_url=sticker.url,
                footer=f"Sticker ID: {sticker.id}",
                timestamp=True,
            )
            await self.bot.send_log(channel, container=c)

    @Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel):
        log_channel = await self._is_enabled(channel.guild.id, "guild")
        if not log_channel:
            return

        title = (
            "Category Created"
            if isinstance(channel, discord.CategoryChannel)
            else "Channel Created"
        )
        c = green_container(
            title=title,
            description=(
                f"> **Channel:** {channel.mention} (`{channel.id}`)\n"
                f"> **Type:** `{_format_enum(channel.type)}`\n"
                f"> **Category:** {channel.category.name if channel.category else 'None'}"
            ),
            header=f"-# {channel.guild.name}",
            footer=f"Channel ID: {channel.id}",
            timestamp=True,
        )

        await self.bot.send_log(log_channel, container=c)

    @Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel):
        log_channel = await self._is_enabled(channel.guild.id, "guild")
        if not log_channel:
            return

        title = (
            "Category Deleted"
            if isinstance(channel, discord.CategoryChannel)
            else "Channel Deleted"
        )
        c = red_container(
            title=title,
            description=(
                f"> **Name:** {escape_markdown(channel.name)}\n"
                f"> **Type:** `{_format_enum(channel.type)}`\n"
                f"> **Category:** {channel.category.name if channel.category else 'None'}\n"
                f"> **Channel ID:** `{channel.id}`"
            ),
            header=f"-# {channel.guild.name}",
            footer=f"Channel ID: {channel.id}",
            timestamp=True,
        )

        await self.bot.send_log(log_channel, container=c)

    @Cog.listener()
    async def on_guild_channel_update(
        self,
        before: discord.abc.GuildChannel,
        after: discord.abc.GuildChannel,
    ):
        channel = await self._is_enabled(before.guild.id, "guild")
        if not channel:
            return

        fields: list[tuple[str, str]] = []

        if before.name != after.name:
            fields.append(("Name", f"`{before.name}` ➜ `{after.name}`"))
        if before.category != after.category:
            fields.append(("Category", f"`{before.category}` ➜ `{after.category}`"))
        if before.permissions_synced != after.permissions_synced:
            fields.append(
                (
                    "Permissions Synced",
                    f"`{before.permissions_synced}` ➜ `{after.permissions_synced}`",
                )
            )
        if before.position != after.position and (
            abs(before.position - after.position) > 1 or fields
        ):
            fields.append(("Position", f"`{before.position}` ➜ `{after.position}`"))
        if isinstance(before, discord.TextChannel) and isinstance(
            after, discord.TextChannel
        ):
            if before.topic != after.topic:
                fields.append(
                    (
                        "Topic",
                        f"{_format_text_block(before.topic, limit=450)} ➜ "
                        f"{_format_text_block(after.topic, limit=450)}",
                    )
                )
            if before.slowmode_delay != after.slowmode_delay:
                fields.append(
                    (
                        "Slowmode",
                        f"`{format_timespan(before.slowmode_delay)}` ➜ `{format_timespan(after.slowmode_delay)}`",
                    )
                )
            if before.is_nsfw() != after.is_nsfw():
                fields.append(("NSFW", f"`{before.is_nsfw()}` ➜ `{after.is_nsfw()}`"))
            if before.is_news() != after.is_news():
                fields.append(
                    (
                        "Announcement Channel",
                        f"`{before.is_news()}` ➜ `{after.is_news()}`",
                    )
                )

        if fields:
            c = orange_container(
                title="Channel Updated",
                description=f"> **Channel:** {after.mention} (`{after.id}`)",
                header=f"-# {after.guild.name}",
                fields=fields,
                footer=f"Channel ID: {after.id}",
                timestamp=True,
            )
            await self.bot.send_log(channel, container=c)

    @Cog.listener()
    async def on_integration_create(self, integration: discord.Integration):
        channel = await self._is_enabled(integration.guild.id, "integrations")
        if not channel:
            return

        footer = (
            str(integration.user)
            if integration.user is not None
            else f"Integration ID: {integration.id}"
        )
        c = green_container(
            title="Integration Created",
            description=(
                f"> **Name:** {escape_markdown(integration.name)}\n"
                f"> **Type:** `{integration.type}`\n"
                f"> **Enabled:** `{integration.enabled}`\n"
                f"> **Added by:** {_format_user(integration.user)}\n"
                f"> **Integration ID:** `{integration.id}`"
            ),
            footer=footer,
            timestamp=True,
        )

        await self.bot.send_log(channel, container=c)

    @Cog.listener()
    async def on_integration_update(self, integration: discord.Integration):
        channel = await self._is_enabled(integration.guild.id, "integrations")
        if not channel:
            return

        footer = (
            str(integration.user)
            if integration.user is not None
            else f"Integration ID: {integration.id}"
        )
        c = orange_container(
            title="Integration Updated",
            description=(
                f"> **Name:** {escape_markdown(integration.name)}\n"
                f"> **Type:** `{integration.type}`\n"
                f"> **Enabled:** `{integration.enabled}`\n"
                f"> **User:** {_format_user(integration.user)}\n"
                f"> **Integration ID:** `{integration.id}`"
            ),
            footer=footer,
            timestamp=True,
        )

        await self.bot.send_log(channel, container=c)

    @Cog.listener()
    async def on_raw_integration_delete(
        self, payload: discord.RawIntegrationDeleteEvent
    ):
        channel = await self._is_enabled(payload.guild_id, "integrations")
        if not channel:
            return

        guild = self.bot.get_guild(payload.guild_id)
        footer = (
            guild.name
            if guild is not None
            else f"Integration ID: {payload.integration_id}"
        )
        c = red_container(
            title="Integration Deleted",
            description=(
                f"> **Integration ID:** `{payload.integration_id}`\n"
                f"> **Application ID:** `{payload.application_id or 'None'}`\n"
                f"> **Server ID:** `{payload.guild_id}`"
            ),
            footer=footer,
            timestamp=True,
        )

        await self.bot.send_log(channel, container=c)

    def _automod_rule_description(self, rule: discord.AutoModRule) -> str:
        return (
            f"> **Rule:** {escape_markdown(rule.name)} (`{rule.id}`)\n"
            f"> **Creator:** {_format_user(rule.creator) if rule.creator else f'`{rule.creator_id}`'}\n"
            f"> **Trigger:** `{_format_enum(rule.trigger.type)}`\n"
            f"> **Actions:** {_format_automod_actions(rule.actions)}\n"
            f"> **Enabled:** `{rule.enabled}`\n"
            f"> **Exempt Channels:** {_format_mentions(rule.exempt_channels)}\n"
            f"> **Exempt Roles:** {_format_mentions(rule.exempt_roles)}"
        )

    @Cog.listener()
    async def on_automod_rule_create(self, rule: discord.AutoModRule):
        channel = await self._is_enabled(rule.guild.id, "automod")
        if not channel:
            return

        c = green_container(
            title="AutoMod Rule Created",
            description=self._automod_rule_description(rule),
            thumbnail_url=_guild_icon(rule.guild),
            footer=f"Rule ID: {rule.id}",
            timestamp=True,
        )
        await self.bot.send_log(channel, container=c)

    @Cog.listener()
    async def on_automod_rule_update(self, rule: discord.AutoModRule):
        channel = await self._is_enabled(rule.guild.id, "automod")
        if not channel:
            return

        c = orange_container(
            title="AutoMod Rule Updated",
            description=self._automod_rule_description(rule),
            thumbnail_url=_guild_icon(rule.guild),
            footer=f"Rule ID: {rule.id}",
            timestamp=True,
        )
        await self.bot.send_log(channel, container=c)

    @Cog.listener()
    async def on_automod_rule_delete(self, rule: discord.AutoModRule):
        channel = await self._is_enabled(rule.guild.id, "automod")
        if not channel:
            return

        c = red_container(
            title="AutoMod Rule Deleted",
            description=self._automod_rule_description(rule),
            thumbnail_url=_guild_icon(rule.guild),
            footer=f"Rule ID: {rule.id}",
            timestamp=True,
        )
        await self.bot.send_log(channel, container=c)

    @Cog.listener()
    async def on_automod_action(self, execution: discord.AutoModAction):
        channel = await self._is_enabled(execution.guild_id, "automod")
        if not channel:
            return

        user_display = (
            _format_user(execution.member)
            if execution.member
            else f"<@{execution.user_id}> (`{execution.user_id}`)"
        )
        channel_display = (
            execution.channel.mention
            if execution.channel
            else (f"<#{execution.channel_id}>" if execution.channel_id else "Unknown")
        )

        c = red_container(
            title="AutoMod Action Taken",
            description=(
                f"> **Action:** `{_format_enum(execution.action.type)}`\n"
                f"> **Trigger Type:** `{_format_enum(execution.rule_trigger_type)}`\n"
                f"> **User:** {user_display}\n"
                f"> **Channel:** {channel_display}\n"
                f"> **Rule ID:** `{execution.rule_id}`\n"
                f"> **Message ID:** `{execution.message_id or 'None'}`\n"
                f"> **Alert Message ID:** `{execution.alert_system_message_id or 'None'}`"
            ),
            fields=[
                ("Matched Keyword", _format_text_block(execution.matched_keyword)),
                ("Matched Content", _format_text_block(execution.matched_content)),
                ("Message Content", _format_text_block(execution.content)),
            ],
            thumbnail_url=_guild_icon(execution.guild),
            footer=f"User ID: {execution.user_id} · Rule ID: {execution.rule_id}",
            timestamp=True,
        )
        await self.bot.send_log(channel, container=c)

    @Cog.listener()
    async def on_invite_create(self, invite: discord.Invite):
        if invite.guild is None:
            return

        channel = await self._is_enabled(invite.guild.id, "invites")
        if not channel:
            return

        invite_channel = (
            invite.channel.mention
            if hasattr(invite.channel, "mention")
            else str(invite.channel or "Unknown")
        )
        max_uses = "Unlimited" if not invite.max_uses else str(invite.max_uses)
        expires = format_date(invite.expires_at) if invite.expires_at else "Never"

        c = green_container(
            title="Invite Created",
            description=(
                f"> **Code:** `{invite.code}`\n"
                f"> **Channel:** {invite_channel}\n"
                f"> **Created By:** {_format_user(invite.inviter)}\n"
                f"> **Max Uses:** `{max_uses}`\n"
                f"> **Expires:** {expires}"
            ),
            header=f"-# {invite.inviter}" if invite.inviter else None,
            footer=f"Invite Code: {invite.code}",
            timestamp=True,
        )

        await self.bot.send_log(channel, container=c)

    @Cog.listener()
    async def on_invite_delete(self, invite: discord.Invite):
        if invite.guild is None:
            return

        channel = await self._is_enabled(invite.guild.id, "invites")
        if not channel:
            return

        invite_channel = (
            invite.channel.mention
            if hasattr(invite.channel, "mention")
            else str(invite.channel or "Unknown")
        )
        c = red_container(
            title="Invite Deleted",
            description=(
                f"> **Code:** `{invite.code}`\n> **Channel:** {invite_channel}"
            ),
            header=f"-# {invite.inviter}" if invite.inviter else None,
            footer=f"Invite Code: {invite.code}",
            timestamp=True,
        )

        await self.bot.send_log(channel, container=c)


async def setup(bot: Lucent) -> None:
    await bot.add_cog(GuildLogs(bot))
