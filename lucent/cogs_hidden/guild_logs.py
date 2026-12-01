"""Configurable guild logging listeners.

Contains the internal cog that records moderation, role, channel, emoji, and
member changes to configured log channels.
"""

import asyncio
from collections import defaultdict
from typing import Any, List, Sequence, Union

import discord
from discord.utils import escape_markdown
from humanfriendly import format_timespan

from core.bot import Lucent
from core.cog import Cog
from core.entitlements import Feature, Tier, minimum_tier
from utils.embed import green_embed, guild_embed, orange_embed, red_embed
from utils.formats import format_date

_FALLBACK_GUILD_ICON = "https://cdn.discordapp.com/embed/avatars/1.png"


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

    def clear_config_cache(self, guild_id: int | None = None) -> None:
        """Invalidate the cached guild log configuration.

        Other cogs call this after changing logging settings and on guild
        removal, so this is the single cache invalidation entrypoint.
        """
        if guild_id is None:
            self._config_cache.clear()
        else:
            self._config_cache.pop(guild_id, None)

    async def _guild_log_config(
        self, guild_id: int
    ) -> tuple[discord.TextChannel | None, frozenset[str]]:
        """Return the configured log channel and enabled module names."""
        cached = self._config_cache.get(guild_id)
        if cached is not None:
            return cached

        result: tuple[discord.TextChannel | None, frozenset[str]] = (None, frozenset())
        if self.bot.db is not None:
            row = await self.bot.db.fetchrow(
                "SELECT log_channel_id, log_modules FROM guild_config WHERE guild_id=$1",
                guild_id,
            )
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
                    str(name).lower() for name in (row["log_modules"] or ())
                )
                result = (channel, modules)

        self._config_cache[guild_id] = result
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
        if await self.check_log_enabled(
            guild_id, "all"
        ) or await self.check_log_enabled(guild_id, module_type):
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

        em = green_embed(
            title="Message Edited",
            description=(
                f"> **Author:** {_format_user(before.author)}\n"
                f"> **Channel:** {before.channel.mention}\n"
                f"> **Message:** [Jump to message]({after.jump_url}) (`{after.id}`)"
            ),
            timestamp=True,
        )
        em.add_field(
            name="Before",
            value=_format_text_block(before.content),
            inline=False,
        )
        em.add_field(
            name="After",
            value=_format_text_block(after.content),
            inline=False,
        )
        em.set_author(name=str(before.author), icon_url=_avatar_url(before.author))
        em.set_footer(text=f"User ID: {before.author.id} · Message ID: {after.id}")

        await self.bot.send_log(channel, embed=em)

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

        em = red_embed(
            title="Message Deleted",
            description=_truncate("\n\n".join(body_parts), 4096),
            timestamp=True,
        )
        em.set_author(name=str(msg.author), icon_url=_avatar_url(msg.author))
        em.set_footer(text=f"User ID: {msg.author.id} · Message ID: {msg.id}")

        first_attachment = msg.attachments[0] if msg.attachments else None
        if (
            first_attachment
            and first_attachment.content_type
            and first_attachment.content_type.startswith("image/")
        ):
            em.set_image(url=first_attachment.proxy_url)

        await self.bot.send_log(channel, embed=em)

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

        em = red_embed(
            title="Bulk Messages Deleted",
            description=(
                f"> **Channel:** {target_channel.mention}\n"
                f"> **Count:** {len(msgs)} messages\n"
                f"> **Authors ({len(authors)}):** {author_summary or 'Unknown'}"
            ),
            timestamp=True,
        )
        em.set_footer(text=f"Channel ID: {target_channel.id}")

        await self.bot.send_log(channel, embed=em)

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
                if entry.target and entry.target.id == user.id:
                    reason = entry.reason
                    moderator = entry.user
                    break
        except discord.errors.Forbidden:
            pass

        lines = [f"> **User:** {_format_user(user)}"]
        if moderator is not None:
            lines.append(f"> **Moderator:** {_format_user(moderator)}")
        lines.append(f"> **Reason:** {reason or 'No reason provided'}")

        em = red_embed(
            title="Member Banned",
            description="\n".join(lines),
            timestamp=True,
        )
        em.set_author(name=str(user), icon_url=_avatar_url(user))
        em.set_footer(text=f"User ID: {user.id}")

        await self.bot.send_log(channel, embed=em)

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
                if entry.target and entry.target.id == user.id:
                    reason = entry.reason
                    moderator = entry.user
                    break
        except discord.errors.Forbidden:
            pass

        lines = [f"> **User:** {_format_user(user)}"]
        if moderator is not None:
            lines.append(f"> **Moderator:** {_format_user(moderator)}")
        lines.append(f"> **Reason:** {reason or 'No reason provided'}")

        em = green_embed(
            title="Member Unbanned",
            description="\n".join(lines),
            timestamp=True,
        )
        em.set_author(name=str(user), icon_url=_avatar_url(user))
        em.set_footer(text=f"User ID: {user.id}")

        await self.bot.send_log(channel, embed=em)

    @Cog.listener(name="on_member_join")
    async def send_join_log(self, member: discord.Member):
        channel = await self._is_enabled(member.guild.id, "joins")
        if not channel:
            return

        account_age = format_timespan(
            max(0.0, (discord.utils.utcnow() - member.created_at).total_seconds())
        )
        em = green_embed(
            title="Member Joined",
            description=(
                f"> **Member:** {_format_user(member)}\n"
                f"> **Account Created:** {format_date(member.created_at)} ({account_age} ago)\n"
                f"> **Member Count:** {member.guild.member_count}"
            ),
            timestamp=True,
        )
        em.set_author(name=str(member), icon_url=_avatar_url(member))
        em.set_thumbnail(url=_avatar_url(member))
        em.set_footer(text=f"User ID: {member.id}")

        await self.bot.send_log(channel, embed=em)

    @Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        async with self.lock:
            if member.id in self.recent_kicks[member.guild.id]:
                self.recent_kicks[member.guild.id].remove(member.id)
                return

            is_kick = await self.check_if_kick(member)
            if is_kick:
                await self.handle_kick(member, is_kick)
            else:
                await self.handle_leave(member)

    async def check_if_kick(self, member: discord.Member):
        try:
            async for entry in member.guild.audit_logs(
                limit=1, action=discord.AuditLogAction.kick
            ):
                if (
                    entry.target
                    and entry.target.id == member.id
                    and (discord.utils.utcnow() - entry.created_at).total_seconds() < 5
                ):
                    return entry.user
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
            em = red_embed(
                title="<:danger:1268855303768903733> Member Kicked",
                description=(
                    f"> **Member:** {_format_user(member)}\n"
                    f"> **Moderator:** {_format_user(kicker)}"
                ),
                timestamp=True,
            )
            em.set_author(name=str(member), icon_url=_avatar_url(member))
            em.set_footer(text=f"User ID: {member.id}")

            await self.bot.send_log(channel, embed=em)

        async with self.lock:
            self.recent_kicks[member.guild.id].add(member.id)
            self.bot.loop.create_task(
                self.remove_from_recent_kicks(member.guild.id, member.id)
            )

    async def remove_from_recent_kicks(self, guild_id: int, member_id: int):
        await asyncio.sleep(10)
        async with self.lock:
            self.recent_kicks[guild_id].discard(member_id)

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

        em = red_embed(
            title="Member Left",
            description=(
                f"> **Member:** {_format_user(member)}\n"
                f"> **Joined:** {format_date(member.joined_at) if member.joined_at else 'Unknown'}\n"
                f"> **Member Count:** {member.guild.member_count}"
            ),
            timestamp=True,
        )
        em.add_field(
            name=f"Roles ({len(role_mentions)})", value=roles_text, inline=False
        )
        em.set_author(name=str(member), icon_url=_avatar_url(member))
        em.set_thumbnail(url=_avatar_url(member))
        em.set_footer(text=f"User ID: {member.id}")

        await self.bot.send_log(channel, embed=em)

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

        em = await guild_embed(
            self.bot.db,
            before.guild.id,
            title="Member Roles Updated",
            description="\n".join(lines),
            timestamp=True,
        )
        em.set_author(name=str(after), icon_url=_avatar_url(after))
        em.set_footer(text=f"User ID: {after.id}")

        await self.bot.send_log(channel, embed=em)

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

        em = orange_embed(
            title="Nickname Updated",
            description=(
                f"> **Member:** {_format_user(after)}\n"
                f"> **Before:** {before_nick}\n"
                f"> **After:** {after_nick}"
            ),
            timestamp=True,
        )
        em.set_author(name=str(after), icon_url=_avatar_url(after))
        em.set_footer(text=f"User ID: {after.id}")

        await self.bot.send_log(channel, embed=em)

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
            em = green_embed(
                title="Voice Channel Joined",
                description=(
                    f"> **Member:** {_format_user(member)}\n"
                    f"> **Channel:** {after.channel.mention}"
                ),
                timestamp=True,
            )
        elif after.channel is None and before.channel is not None:
            em = red_embed(
                title="Voice Channel Left",
                description=(
                    f"> **Member:** {_format_user(member)}\n"
                    f"> **Channel:** {before.channel.mention}"
                ),
                timestamp=True,
            )
        else:
            before_mention = before.channel.mention if before.channel else "Unknown"
            after_mention = after.channel.mention if after.channel else "Unknown"
            em = orange_embed(
                title="Voice Channel Moved",
                description=(
                    f"> **Member:** {_format_user(member)}\n"
                    f"> **From:** {before_mention}\n"
                    f"> **To:** {after_mention}"
                ),
                timestamp=True,
            )

        em.set_author(name=str(member), icon_url=_avatar_url(member))
        em.set_footer(text=f"User ID: {member.id}")

        await self.bot.send_log(channel, embed=em)

    @Cog.listener()
    async def on_guild_role_create(self, role: discord.Role):
        channel = await self._is_enabled(role.guild.id, "roles")
        if not channel:
            return

        em = green_embed(
            title="Role Created",
            description=(
                f"> **Role:** {role.mention} (`{role.id}`)\n"
                f"> **Name:** {escape_markdown(role.name)}\n"
                f"> **Color:** `{role.color}`\n"
                f"> **Hoisted:** `{role.hoist}` · **Mentionable:** `{role.mentionable}`"
            ),
            timestamp=True,
        )
        em.set_footer(text=f"Role ID: {role.id}")

        await self.bot.send_log(channel, embed=em)

    @Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role):
        channel = await self._is_enabled(role.guild.id, "roles")
        if not channel:
            return

        em = red_embed(
            title="Role Deleted",
            description=(
                f"> **Name:** {escape_markdown(role.name)}\n"
                f"> **Color:** `{role.color}`\n"
                f"> **Role ID:** `{role.id}`"
            ),
            timestamp=True,
        )
        em.set_footer(text=f"Role ID: {role.id}")

        await self.bot.send_log(channel, embed=em)

    @Cog.listener(name="on_guild_role_update")
    async def guild_role_update(self, before: discord.Role, after: discord.Role):
        channel = await self._is_enabled(before.guild.id, "roles")
        if not channel:
            return

        em = orange_embed(
            title="Role Updated",
            description=f"> **Role:** {after.mention} (`{after.id}`)",
            timestamp=True,
        )

        if before.name != after.name:
            em.add_field(
                name="Name",
                value=f"`{before.name}` ➜ `{after.name}`",
                inline=False,
            )

        if before.color != after.color:
            em.add_field(
                name="Color",
                value=f"`{before.color}` ➜ `{after.color}`",
                inline=False,
            )

        if before.hoist != after.hoist:
            em.add_field(
                name="Hoisted",
                value=f"`{before.hoist}` ➜ `{after.hoist}`",
                inline=False,
            )

        if before.mentionable != after.mentionable:
            em.add_field(
                name="Mentionable",
                value=f"`{before.mentionable}` ➜ `{after.mentionable}`",
                inline=False,
            )

        # Ignore single-step position shifts when nothing else changed to avoid noise.
        if before.position != after.position and (
            abs(before.position - after.position) > 1 or em.fields
        ):
            em.add_field(
                name="Position",
                value=f"`{before.position}` ➜ `{after.position}`",
                inline=False,
            )

        if before.permissions != after.permissions:
            before_perms = dict(before.permissions)
            after_perms = dict(after.permissions)
            perm_lines = [
                f"**{name.replace('_', ' ').title()}:** `{before_perms[name]}` ➜ `{after_perms[name]}`"
                for name in before_perms
                if before_perms[name] != after_perms[name]
            ]
            if perm_lines:
                em.add_field(
                    name="Permissions",
                    value=_truncate("\n".join(perm_lines), 1024),
                    inline=False,
                )

        if not em.fields:
            return

        em.set_footer(text=f"Role ID: {before.id}")
        await self.bot.send_log(channel, embed=em)

    @Cog.listener(name="on_guild_update")
    async def guild_update_log(self, before: discord.Guild, after: discord.Guild):
        channel = await self._is_enabled(before.id, "guild")
        if not channel:
            return

        em = orange_embed(
            title="Server Updated",
            timestamp=True,
        )
        em.set_author(name=after.name, icon_url=_guild_icon(after))
        em.set_footer(text=f"Server ID: {after.id}")

        if before.afk_channel != after.afk_channel:
            em.add_field(
                name="AFK Channel",
                value=f"`{before.afk_channel}` ➜ `{after.afk_channel}`",
                inline=False,
            )

        if before.afk_timeout != after.afk_timeout:
            em.add_field(
                name="AFK Timeout",
                value=f"`{format_timespan(before.afk_timeout)}` ➜ `{format_timespan(after.afk_timeout)}`",
                inline=False,
            )

        if before.banner != after.banner:
            em.add_field(
                name="Banner",
                value=(
                    f"{'`None`' if before.banner is None else f'[Before]({before.banner.url})'} ➜ "
                    f"{'`None`' if after.banner is None else f'[After]({after.banner.url})'}"
                ),
                inline=False,
            )

        if before.default_notifications != after.default_notifications:
            em.add_field(
                name="Default Notifications",
                value=f"`{_format_enum(before.default_notifications)}` ➜ `{_format_enum(after.default_notifications)}`",
                inline=False,
            )

        if before.description != after.description:
            em.add_field(
                name="Description",
                value=(
                    f"{_format_text_block(before.description, limit=450)} ➜ "
                    f"{_format_text_block(after.description, limit=450)}"
                ),
                inline=False,
            )

        if before.icon != after.icon:
            em.add_field(
                name="Icon",
                value=(
                    f"{'`None`' if before.icon is None else f'[Before]({before.icon.url})'} ➜ "
                    f"{'`None`' if after.icon is None else f'[After]({after.icon.url})'}"
                ),
                inline=False,
            )

        if before.mfa_level != after.mfa_level:
            em.add_field(
                name="2FA Requirement",
                value=f"`{before.mfa_level == 1}` ➜ `{after.mfa_level == 1}`",
                inline=False,
            )

        if before.name != after.name:
            em.add_field(
                name="Name", value=f"`{before.name}` ➜ `{after.name}`", inline=False
            )

        if before.owner != after.owner:
            em.add_field(
                name="Owner",
                value=f"{_format_user(before.owner)} ➜ {_format_user(after.owner)}",
                inline=False,
            )

        if before.public_updates_channel != after.public_updates_channel:
            em.add_field(
                name="Community Updates Channel",
                value=f"`{before.public_updates_channel}` ➜ `{after.public_updates_channel}`",
                inline=False,
            )

        if before.rules_channel != after.rules_channel:
            em.add_field(
                name="Rules Channel",
                value=f"`{before.rules_channel}` ➜ `{after.rules_channel}`",
                inline=False,
            )

        if before.splash != after.splash:
            em.add_field(
                name="Invite Splash",
                value=(
                    f"{'`None`' if before.splash is None else f'[Before]({before.splash.url})'} ➜ "
                    f"{'`None`' if after.splash is None else f'[After]({after.splash.url})'}"
                ),
                inline=False,
            )

        if before.system_channel != after.system_channel:
            em.add_field(
                name="System Channel",
                value=f"`{before.system_channel}` ➜ `{after.system_channel}`",
                inline=False,
            )

        if not em.fields:
            return

        await self.bot.send_log(channel, embed=em)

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
                em = green_embed(title="Emoji Created", timestamp=True)
            elif new is None:
                em = red_embed(title="Emoji Deleted", timestamp=True)
            else:
                em = orange_embed(title="Emoji Updated", timestamp=True)

            em.description = (
                f"> **Emoji:** {emoji} (`:{emoji.name}:`)\n"
                f"> **Emoji ID:** `{emoji.id}`\n"
                f"> **Created by:** {emoji.user or 'Unknown'}\n"
                f"> **Created at:** {format_date(emoji.created_at)}\n"
                f"> **URL:** [View Image]({emoji.url})"
            )
            em.set_thumbnail(url=emoji.url)
            em.set_footer(text=f"Emoji ID: {emoji.id}")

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
                        em.add_field(
                            name=label,
                            value=f"`{old_value}` ➜ `{new_value}`",
                            inline=False,
                        )
            await self.bot.send_log(channel, embed=em)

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
                em = green_embed(title="Sticker Created", timestamp=True)
            elif new is None:
                em = red_embed(title="Sticker Deleted", timestamp=True)
            else:
                em = orange_embed(title="Sticker Updated", timestamp=True)

            em.description = (
                f"> **Sticker:** {escape_markdown(sticker.name)}\n"
                f"> **Sticker ID:** `{sticker.id}`\n"
                f"> **Format:** `{_format_enum(sticker.format)}`\n"
                f"> **Created by:** {sticker.user or 'Unknown'}\n"
                f"> **Created at:** {format_date(sticker.created_at)}\n"
                f"> **URL:** [View Sticker]({sticker.url})"
            )
            em.set_thumbnail(url=sticker.url)
            em.set_footer(text=f"Sticker ID: {sticker.id}")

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
                        em.add_field(
                            name=label,
                            value=f"`{old_value}` ➜ `{new_value}`",
                            inline=False,
                        )
            await self.bot.send_log(channel, embed=em)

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
        em = green_embed(
            title=title,
            description=(
                f"> **Channel:** {channel.mention} (`{channel.id}`)\n"
                f"> **Type:** `{_format_enum(channel.type)}`\n"
                f"> **Category:** {channel.category.name if channel.category else 'None'}"
            ),
            timestamp=True,
        )
        em.set_author(name=channel.guild.name, icon_url=_guild_icon(channel.guild))
        em.set_footer(text=f"Channel ID: {channel.id}")

        await self.bot.send_log(log_channel, embed=em)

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
        em = red_embed(
            title=title,
            description=(
                f"> **Name:** {escape_markdown(channel.name)}\n"
                f"> **Type:** `{_format_enum(channel.type)}`\n"
                f"> **Category:** {channel.category.name if channel.category else 'None'}\n"
                f"> **Channel ID:** `{channel.id}`"
            ),
            timestamp=True,
        )
        em.set_author(name=channel.guild.name, icon_url=_guild_icon(channel.guild))
        em.set_footer(text=f"Channel ID: {channel.id}")

        await self.bot.send_log(log_channel, embed=em)

    @Cog.listener()
    async def on_guild_channel_update(
        self,
        before: discord.abc.GuildChannel,
        after: discord.abc.GuildChannel,
    ):
        channel = await self._is_enabled(before.guild.id, "guild")
        if not channel:
            return

        em = orange_embed(
            title="Channel Updated",
            description=f"> **Channel:** {after.mention} (`{after.id}`)",
            timestamp=True,
        )
        em.set_author(name=after.guild.name, icon_url=_guild_icon(after.guild))
        em.set_footer(text=f"Channel ID: {after.id}")

        if before.name != after.name:
            em.add_field(
                name="Name",
                value=f"`{before.name}` ➜ `{after.name}`",
                inline=False,
            )
        if before.category != after.category:
            em.add_field(
                name="Category",
                value=f"`{before.category}` ➜ `{after.category}`",
                inline=False,
            )
        if before.permissions_synced != after.permissions_synced:
            em.add_field(
                name="Permissions Synced",
                value=f"`{before.permissions_synced}` ➜ `{after.permissions_synced}`",
                inline=False,
            )
        if before.position != after.position and (
            abs(before.position - after.position) > 1 or em.fields
        ):
            em.add_field(
                name="Position",
                value=f"`{before.position}` ➜ `{after.position}`",
                inline=False,
            )
        if isinstance(before, discord.TextChannel) and isinstance(
            after, discord.TextChannel
        ):
            if before.topic != after.topic:
                em.add_field(
                    name="Topic",
                    value=(
                        f"{_format_text_block(before.topic, limit=450)} ➜ "
                        f"{_format_text_block(after.topic, limit=450)}"
                    ),
                    inline=False,
                )
            if before.slowmode_delay != after.slowmode_delay:
                em.add_field(
                    name="Slowmode",
                    value=f"`{format_timespan(before.slowmode_delay)}` ➜ `{format_timespan(after.slowmode_delay)}`",
                    inline=False,
                )
            if before.is_nsfw() != after.is_nsfw():
                em.add_field(
                    name="NSFW",
                    value=f"`{before.is_nsfw()}` ➜ `{after.is_nsfw()}`",
                    inline=False,
                )
            if before.is_news() != after.is_news():
                em.add_field(
                    name="Announcement Channel",
                    value=f"`{before.is_news()}` ➜ `{after.is_news()}`",
                    inline=False,
                )

        if em.fields:
            await self.bot.send_log(channel, embed=em)

    @Cog.listener()
    async def on_integration_create(self, integration: discord.Integration):
        channel = await self._is_enabled(integration.guild.id, "integrations")
        if not channel:
            return

        em = green_embed(
            title="Integration Created",
            description=(
                f"> **Name:** {escape_markdown(integration.name)}\n"
                f"> **Type:** `{integration.type}`\n"
                f"> **Enabled:** `{integration.enabled}`\n"
                f"> **Added by:** {_format_user(integration.user)}\n"
                f"> **Integration ID:** `{integration.id}`"
            ),
            timestamp=True,
        )
        if integration.user is not None:
            em.set_footer(
                text=str(integration.user), icon_url=_avatar_url(integration.user)
            )
        else:
            em.set_footer(text=f"Integration ID: {integration.id}")

        await self.bot.send_log(channel, embed=em)

    @Cog.listener()
    async def on_integration_update(self, integration: discord.Integration):
        channel = await self._is_enabled(integration.guild.id, "integrations")
        if not channel:
            return

        em = orange_embed(
            title="Integration Updated",
            description=(
                f"> **Name:** {escape_markdown(integration.name)}\n"
                f"> **Type:** `{integration.type}`\n"
                f"> **Enabled:** `{integration.enabled}`\n"
                f"> **User:** {_format_user(integration.user)}\n"
                f"> **Integration ID:** `{integration.id}`"
            ),
            timestamp=True,
        )
        if integration.user is not None:
            em.set_footer(
                text=str(integration.user), icon_url=_avatar_url(integration.user)
            )
        else:
            em.set_footer(text=f"Integration ID: {integration.id}")

        await self.bot.send_log(channel, embed=em)

    @Cog.listener()
    async def on_raw_integration_delete(
        self, payload: discord.RawIntegrationDeleteEvent
    ):
        channel = await self._is_enabled(payload.guild_id, "integrations")
        if not channel:
            return

        guild = self.bot.get_guild(payload.guild_id)
        em = red_embed(
            title="Integration Deleted",
            description=(
                f"> **Integration ID:** `{payload.integration_id}`\n"
                f"> **Application ID:** `{payload.application_id or 'None'}`\n"
                f"> **Server ID:** `{payload.guild_id}`"
            ),
            timestamp=True,
        )
        if guild is not None:
            em.set_footer(text=guild.name, icon_url=_guild_icon(guild))
        else:
            em.set_footer(text=f"Integration ID: {payload.integration_id}")

        await self.bot.send_log(channel, embed=em)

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

        em = green_embed(
            title="AutoMod Rule Created",
            description=self._automod_rule_description(rule),
            timestamp=True,
        )
        em.set_thumbnail(url=_guild_icon(rule.guild))
        em.set_footer(text=f"Rule ID: {rule.id}")
        await self.bot.send_log(channel, embed=em)

    @Cog.listener()
    async def on_automod_rule_update(self, rule: discord.AutoModRule):
        channel = await self._is_enabled(rule.guild.id, "automod")
        if not channel:
            return

        em = orange_embed(
            title="AutoMod Rule Updated",
            description=self._automod_rule_description(rule),
            timestamp=True,
        )
        em.set_thumbnail(url=_guild_icon(rule.guild))
        em.set_footer(text=f"Rule ID: {rule.id}")
        await self.bot.send_log(channel, embed=em)

    @Cog.listener()
    async def on_automod_rule_delete(self, rule: discord.AutoModRule):
        channel = await self._is_enabled(rule.guild.id, "automod")
        if not channel:
            return

        em = red_embed(
            title="AutoMod Rule Deleted",
            description=self._automod_rule_description(rule),
            timestamp=True,
        )
        em.set_thumbnail(url=_guild_icon(rule.guild))
        em.set_footer(text=f"Rule ID: {rule.id}")
        await self.bot.send_log(channel, embed=em)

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

        em = red_embed(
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
            timestamp=True,
        )
        em.add_field(
            name="Matched Keyword",
            value=_format_text_block(execution.matched_keyword),
            inline=True,
        )
        em.add_field(
            name="Matched Content",
            value=_format_text_block(execution.matched_content),
            inline=True,
        )
        em.add_field(
            name="Message Content",
            value=_format_text_block(execution.content),
            inline=False,
        )
        em.set_thumbnail(url=_guild_icon(execution.guild))
        em.set_footer(
            text=f"User ID: {execution.user_id} · Rule ID: {execution.rule_id}"
        )
        await self.bot.send_log(channel, embed=em)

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

        em = green_embed(
            title="Invite Created",
            description=(
                f"> **Code:** `{invite.code}`\n"
                f"> **Channel:** {invite_channel}\n"
                f"> **Created By:** {_format_user(invite.inviter)}\n"
                f"> **Max Uses:** `{max_uses}`\n"
                f"> **Expires:** {expires}"
            ),
            timestamp=True,
        )
        if invite.inviter:
            em.set_author(
                name=str(invite.inviter), icon_url=_avatar_url(invite.inviter)
            )
        em.set_footer(text=f"Invite Code: {invite.code}")

        await self.bot.send_log(channel, embed=em)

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
        em = red_embed(
            title="Invite Deleted",
            description=(
                f"> **Code:** `{invite.code}`\n> **Channel:** {invite_channel}"
            ),
            timestamp=True,
        )
        if invite.inviter:
            em.set_author(
                name=str(invite.inviter), icon_url=_avatar_url(invite.inviter)
            )
        em.set_footer(text=f"Invite Code: {invite.code}")

        await self.bot.send_log(channel, embed=em)


async def setup(bot: Lucent) -> None:
    await bot.add_cog(GuildLogs(bot))
