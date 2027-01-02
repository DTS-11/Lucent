"""Moderation and server-insight commands.

Contains the public ``Mod`` cog for staff actions such as bans, timeouts, warnings,
prune, slowmode, and the ``insights`` overview with workflow analytics.
"""

from __future__ import annotations

import datetime
import re
import uuid
from typing import Any, Literal, Optional, cast

import discord
import humanfriendly
from discord.ext import commands
from discord.ext.commands import Context

from core.bot import Lucent
from core.cog import Cog
from core.entitlements import Feature
from services import get_logs, get_moderation, get_protection, get_tickets
from services.logs import LOG_MODULES as _LOG_MODULES
from services.moderation import WARN_ACTIONS, short_case_id
from utils.config import ANTIHOIST_CHARS
from utils.container import (
    container_view,
    green_view,
    make_container,
    normal_view,
    orange_container,
    orange_view,
    red_view,
)
from utils.custom_checks import premium
from utils.ui import ConfirmationView, Paginator


class _InteractionContext:
    """Minimal ``Context`` shim so context menus reuse the slash command bodies."""

    def __init__(self, interaction: discord.Interaction) -> None:
        self.interaction = interaction
        self.author = interaction.user
        self.guild = interaction.guild
        self.bot = interaction.client

    @property
    def channel(self) -> discord.abc.Messageable | None:
        ch = self.interaction.channel
        return ch if isinstance(ch, discord.abc.Messageable) else None

    async def defer(self, *args: Any, **kwargs: Any) -> Any:
        """Mirror ``Context.defer`` for shared command bodies."""

        return await self.interaction.response.defer(*args, **kwargs)

    async def send(self, *args: Any, **kwargs: Any) -> Any:
        """Send moderation feedback for context-menu invocations."""
        if self.interaction.response.is_done():
            return await self.interaction.followup.send(*args, **kwargs)
        return await self.interaction.response.send_message(*args, **kwargs)


async def _invoke(
    command: Any, cog: Mod, ctx: Context, *args: Any, **kwargs: Any
) -> None:
    """Call a cog command body with an explicit cog instance."""
    await command.callback(cog, ctx, *args, **kwargs)


def _validate_duration(value: str) -> tuple[float | None, str | None]:
    """Parse a human-friendly duration, returning seconds or an error message."""
    try:
        seconds = humanfriendly.parse_timespan(value.strip())
    except (humanfriendly.InvalidTimespan, ValueError, TypeError):
        return None, "Use a duration like `30m`, `1h`, or `7d`."
    if seconds <= 0:
        return None, "Duration must be greater than zero."
    if seconds > 28 * 24 * 60 * 60:
        return None, "Discord limits timeouts to 28 days."
    return seconds, None


class _ReasonModal(discord.ui.Modal):
    """Reason prompt shared by the Ban, Kick, and Warn context menus."""

    reason = discord.ui.TextInput(
        label="Reason",
        placeholder="No reason provided.",
        required=False,
        max_length=200,
    )

    def __init__(self, cog: Mod, member: discord.Member, action: str) -> None:
        super().__init__(title=f"{action.title()} {member.display_name}"[:45])
        self.cog = cog
        self.member = member
        self.action = action

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)
        ctx = cast(Context, _InteractionContext(interaction))
        reason = self.reason.value or None
        if self.action == "ban":
            await _invoke(
                self.cog.ban, self.cog, ctx, str(self.member.id), reason=reason
            )
        elif self.action == "kick":
            await _invoke(
                self.cog.kick, self.cog, ctx, str(self.member.id), reason=reason
            )
        else:
            await _invoke(
                self.cog.warn,
                self.cog,
                ctx,
                self.member,
                reason=reason or "No reason provided.",
            )


class _TimeoutModal(discord.ui.Modal, title="Timeout member"):
    duration = discord.ui.TextInput(
        label="Duration", placeholder="1h", default="1h", max_length=20
    )
    reason = discord.ui.TextInput(
        label="Reason",
        placeholder="No reason provided.",
        required=False,
        max_length=200,
    )

    def __init__(self, cog: Mod, member: discord.Member) -> None:
        super().__init__()
        self.cog = cog
        self.member = member

    async def on_submit(self, interaction: discord.Interaction) -> None:
        _, error = _validate_duration(self.duration.value)
        if error is not None:
            bot = cast(Lucent, interaction.client)
            await interaction.response.send_message(
                view=red_view(description=f"{bot.no} {error}"),
                ephemeral=True,
            )
            return
        await interaction.response.defer(thinking=True)
        ctx = cast(Context, _InteractionContext(interaction))
        await _invoke(
            self.cog.timeout,
            self.cog,
            ctx,
            self.member,
            self.duration.value,
            reason=self.reason.value or None,
        )


class Mod(Cog, emoji=1268851270136107048):
    """Keep your server safe!"""

    def __init__(self, bot: Lucent):
        self.bot: Lucent = bot
        self.moderation = get_moderation(bot)
        self.log_service = get_logs(bot)
        self.protection = get_protection(bot)
        self.tickets = get_tickets(bot)

    def clear_log_config_cache(self, guild_id: int | None = None) -> None:
        """Invalidate the shared service caches that own this configuration."""

        self.log_service.invalidate(guild_id)
        self.protection.invalidate(guild_id)

        for cog_name in ("GuildLogs", "AutoModConfig", "AntiAltsConfig"):
            cog = self.bot.get_cog(cog_name)
            clear_cache = getattr(cog, "clear_config_cache", None)
            if callable(clear_cache):
                try:
                    clear_cache(guild_id)
                except TypeError:
                    clear_cache()

    @staticmethod
    def _hierarchy_error(ctx: Context, member: discord.Member) -> str | None:
        """Return a clear reason why a member cannot be moderated, if any."""
        if not ctx.guild:
            return "This action can only be used in a server."
        if member.id == ctx.author.id:
            return "You can't target yourself."
        if ctx.bot.user is not None and member.id == ctx.bot.user.id:
            return "You can't target me."
        author = ctx.author if isinstance(ctx.author, discord.Member) else None
        if (
            author is not None
            and author.top_role <= member.top_role
            and ctx.guild.owner_id != author.id
        ):
            return "You can't target someone with an equal or higher role."
        me = ctx.guild.me
        if me is not None and me.top_role <= member.top_role:
            return "I can't target someone with an equal or higher role."
        return None

    async def _reject_hierarchy(self, ctx: Context, member: discord.Member) -> bool:
        """Send an error and return True when *member* fails hierarchy checks."""
        if err := self._hierarchy_error(ctx, member):
            await ctx.send(view=red_view(description=f"{self.bot.no} {err}"))
            return True
        return False

    @staticmethod
    def _role_hierarchy_error(ctx: Context, role: discord.Role) -> str | None:
        """Return a reason why a role cannot be managed by the caller or bot, if any."""
        if not ctx.guild:
            return "This action can only be used in a server."
        if role.is_default() or role.managed:
            return "That role cannot be managed manually."
        author = ctx.author if isinstance(ctx.author, discord.Member) else None
        if (
            author is not None
            and author.top_role <= role
            and ctx.guild.owner_id != author.id
        ):
            return "You can't manage a role equal to or higher than your top role."
        me = ctx.guild.me
        if me is not None and me.top_role <= role:
            return "I can't manage a role equal to or higher than my top role."
        return None

    @staticmethod
    def _extract_ids(value: str) -> list[int]:
        """Extract Discord snowflakes from mentions, raw IDs, or a mixed string."""
        return [int(match) for match in re.findall(r"\d{17,20}", value)]

    @classmethod
    def _parse_members(cls, ctx: Context, value: str) -> list[discord.Member]:
        """Resolve space/comma separated member mentions or IDs in this guild."""
        if not ctx.guild:
            return []

        members: list[discord.Member] = []
        for member_id in cls._extract_ids(value):
            member = ctx.guild.get_member(member_id)
            if member is not None and member not in members:
                members.append(member)
        return members

    @classmethod
    def _parse_roles(cls, ctx: Context, value: str) -> list[discord.Role] | None:
        """Resolve role mentions or IDs, returning None if any token is invalid."""
        if not ctx.guild:
            return []

        roles: list[discord.Role] = []
        for token in value.replace(",", " ").split():
            ids = cls._extract_ids(token)
            role = ctx.guild.get_role(ids[0]) if ids else None
            if role is None:
                return None
            if role not in roles:
                roles.append(role)
        return roles

    @staticmethod
    def _parse_channel(
        ctx: Context, value: str
    ) -> discord.abc.GuildChannel | discord.Thread | None:
        """Resolve a channel mention or ID in this guild."""
        ids = Mod._extract_ids(value)
        if not ids or ctx.guild is None:
            return None
        return ctx.guild.get_channel_or_thread(ids[0])

    async def _set_logs(self, ctx: Context, channel: discord.TextChannel):
        """
        Set a guild logs channel.
        To replace the log channel, simply run this command again.
        """

        if not ctx.guild or self.bot.db is None:
            return

        if channel.guild.id != ctx.guild.id:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Channel must be in this server."
                )
            )

        await self.log_service.set_channel(ctx.guild.id, channel.id, modules=["all"])
        self.clear_log_config_cache(ctx.guild.id)

        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Guild logs channel set to {channel.mention}\nDefault logging config set to `all`. Use `@Lucent logs <modules>` to change it."
            )
        )

    async def _set_logconfig(self, ctx: Context, modules: str = ""):
        """
        Choose what events the bot needs to log.

        **Available Modules**
        `All:` Log everything
        `Antialt:` Log every anti-alt action
        `Automod:` Log every automod action
        `Guild:` Log every guild updates
        `Integrations:` Log every integration creations/updates/deletions
        `Invites:` Log every invite creations/deletions
        `Joins:` Log every member joins/leaves
        `Member:` Log every member updates
        `Messages:` Log every message edits/deletions
        `Mod:` Log every moderation action
        `Roles:` Log every guild role updates
        `Voice:` Log every voice state updates

        **Usage**
        `1.` `@Lucent logs #channel messages mod ...`
        `2.` `@Lucent logs #channel all`
        """

        if not ctx.guild or self.bot.db is None:
            return

        try:
            enabled, removed = await self.log_service.set_modules(ctx.guild.id, modules)
        except ValueError as exc:
            return await ctx.send(
                view=red_view(
                    title=f"{self.bot.no} Invalid Module",
                    description=f"{exc}\n\nAvailable modules: {', '.join(_LOG_MODULES)}",
                )
            )
        self.clear_log_config_cache(ctx.guild.id)

        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Logging enabled for: {', '.join(enabled)}."
            )
        )

        if removed:
            await ctx.send(
                view=green_view(
                    description=f"{self.bot.yes} Logging disabled for: {', '.join(removed)}."
                )
            )

    async def _insights(self, ctx: Context):
        """Get detailed server insights."""

        if not ctx.guild or not self.bot.db:
            return

        guild = ctx.guild
        db = self.bot.db

        if ctx.interaction is not None:
            await ctx.defer()

        async with ctx.typing():
            today_start = discord.utils.utcnow().replace(
                hour=0, minute=0, second=0, microsecond=0
            )

            total_members = guild.member_count or len(guild.members)
            online_members = sum(
                1 for m in guild.members if m.status != discord.Status.offline
            )
            leaves_today = 0

            try:
                async for entry in guild.audit_logs(
                    limit=50, action=discord.AuditLogAction.member_prune
                ):
                    if entry.created_at >= today_start and entry.target is not None:
                        leaves_today += int(getattr(entry.target, "value", 0) or 0)
            except (discord.HTTPException, AttributeError, TypeError, ValueError):
                pass

            mod_stats = await self.moderation.insights(guild.id)
            warning_count = mod_stats["warning_count"]

            starboard_count = (
                await db.fetchval(
                    "SELECT COUNT(*) FROM star_info WHERE guild_id=$1", guild.id
                )
                or 0
            )

            ticket_stats = await self.tickets.insights(guild.id)
            active_tickets = ticket_stats["open"]

            def _leaderboard(rows: list[dict], id_key: str) -> str:
                if not rows:
                    return "*None recorded yet.*"
                lines = []
                for idx, row in enumerate(rows, start=1):
                    user = guild.get_member(row[id_key])
                    name = (
                        discord.utils.escape_markdown(user.display_name)
                        if user
                        else f"<@{row[id_key]}>"
                    )
                    lines.append(f"`{idx}.` {name} — **{row['count']}**")
                return "\n".join(lines)

            warned_text = _leaderboard(mod_stats["top_warned"], "user_id")
            mods_text = _leaderboard(mod_stats["top_moderators"], "mod_id")

            total_tickets = ticket_stats["total"]
            closed_tickets = ticket_stats["closed"]
            open_tickets = ticket_stats["open"]
            avg_res = ticket_stats["avg_resolution"]
            staff_text = _leaderboard(ticket_stats["top_staff"], "user_id")

            automod_config = await self.protection.automod_enabled(guild.id)
            antialt_config = await self.protection.antialt_enabled(guild.id)
            logs_channel_set = await self.log_service.get_channel_id(guild.id)

            def check_enabled(val):
                return f"{self.bot.yes} Enabled" if val else f"{self.bot.no} Disabled"

            thumb = guild.icon.url if guild.icon else None
            header = f"-# {guild.name}"

            stats_c = make_container(
                title="📊  Server Insights",
                header=header,
                fields=[
                    (
                        "Community",
                        f"<:members:1268853443968106547> **Members:** `{total_members:,}`\n"
                        f"<:newmember:1268853457855709255> **Online:** `{online_members:,}`\n"
                        f"<:leave:1268858477997199436> **Pruned Today:** `{leaves_today:,}`",
                    ),
                    (
                        "Activity",
                        f"<:ticketbadge:1268879389324611595> **Open Tickets:** `{active_tickets:,}`\n"
                        f"<:danger:1268855303768903733> **Warnings:** `{warning_count:,}`\n"
                        f"<:star:1268881885480620075> **Starboard:** `{starboard_count:,}`",
                    ),
                ],
                thumbnail_url=thumb,
                timestamp=True,
            )

            mod_c = make_container(
                title="<:certified_mod_badge:1268876753883889706>  Moderation Insights",
                header=header,
                fields=[
                    ("Most Warned Users", warned_text),
                    ("Active Moderators", mods_text),
                ],
                footer="Total warnings: " + f"{warning_count:,}",
                thumbnail_url=thumb,
                timestamp=True,
            )

            ticket_c = make_container(
                title="<:ticketbadge:1268879389324611595>  Ticket Analytics",
                header=header,
                fields=[
                    (
                        "Ticket Volume",
                        f"📬 **Created:** `{total_tickets:,}`\n"
                        f"<:Unlocked:1390689325234258030> **Open:** `{open_tickets:,}`\n"
                        f"<:Locked:1390689313930608701> **Closed:** `{closed_tickets:,}`\n"
                        f"<:timer:1268872526549745736> **Avg Resolution:** "
                        f"`{f'{avg_res:.1f}m' if avg_res else 'N/A'}`",
                    ),
                    (
                        "<:squaredstaff:1268863165542961172> Staff Leaderboard",
                        staff_text,
                    ),
                ],
                thumbnail_url=thumb,
                timestamp=True,
            )

            config_c = make_container(
                title="<:discordcog:1497265278550016110>  Configuration Status",
                header=header,
                fields=[
                    (
                        "Protection",
                        f"<:wrench:1268855253768339476> **AutoMod:** {check_enabled(automod_config)}\n"
                        f"<:raidreport:1268857575919714376> **Anti-Alt:** {check_enabled(antialt_config)}",
                    ),
                    (
                        "Systems",
                        f"<:logs:1497265635183431770> **Logs:** {check_enabled(logs_channel_set)}\n"
                        f"<:ticketbadge:1268879389324611595> **Tickets:** {self.bot.yes} Enabled",
                    ),
                ],
                thumbnail_url=thumb,
                timestamp=True,
            )

            workflow_total = (
                await db.fetchval(
                    "SELECT COUNT(*) FROM workflows WHERE guild_id=$1", guild.id
                )
                or 0
            )
            workflow_active = (
                await db.fetchval(
                    "SELECT COUNT(*) FROM workflows WHERE guild_id=$1 AND enabled=TRUE",
                    guild.id,
                )
                or 0
            )
            top_trigger = await db.fetchrow(
                "SELECT trigger_type, COUNT(*) AS count FROM workflows "
                "WHERE guild_id=$1 GROUP BY trigger_type ORDER BY count DESC LIMIT 1",
                guild.id,
            )
            top_trigger_str = (
                f"`{top_trigger['trigger_type']}` ({top_trigger['count']})"
                if top_trigger
                else "*None*"
            )

            workflow_c = make_container(
                title="⚡  Workflow Analytics",
                header=header,
                fields=[
                    (
                        "Status",
                        f"**Active:** `{workflow_active:,}` / `{workflow_total:,}` total\n"
                        f"**Top Trigger:** {top_trigger_str}",
                    )
                ],
                thumbnail_url=thumb,
                timestamp=True,
            )

            paginator = Paginator(ctx, [stats_c, mod_c, ticket_c, config_c, workflow_c])
            await ctx.send(view=paginator)

    async def _prune(self, ctx: Context, days: int, roles: str = ""):
        """Kicks inactive members. Roles are space/comma separated mentions or IDs."""

        if not ctx.guild:
            return

        parsed_roles = self._parse_roles(ctx, roles)
        if parsed_roles is None:
            return await ctx.send(
                view=red_view(description=f"{self.bot.no} Invalid role provided.")
            )

        if ctx.interaction is not None:
            await ctx.defer()

        if days < 1 or days > 30:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Prune days must be between 1 and 30."
                )
            )
        reason = f"Prune members initiated by {ctx.author}"
        try:
            est_pruned = await ctx.guild.estimate_pruned_members(
                days=days, roles=parsed_roles
            )
        except discord.HTTPException as exc:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Could not estimate pruned members: {exc}"
                )
            )
        confirm = ConfirmationView(
            ctx,
            60,
            container=orange_container(
                description=f"<:warning:1268855244033363968> Are you sure that you want to prune **{est_pruned}** members?"
            ),
        )
        msg = await ctx.send(view=confirm)
        await confirm.wait()

        if not confirm.value:
            return await msg.edit(
                view=red_view(description=f"{self.bot.no} Aborted pruning members.")
            )
        try:
            await msg.delete()
        except discord.HTTPException:
            pass
        m = await ctx.send(view=orange_view(description="Pruning members..."))

        try:
            await ctx.guild.prune_members(
                days=days, roles=parsed_roles, reason=reason, compute_prune_count=False
            )

        except discord.HTTPException:
            await m.edit(
                view=red_view(description=f"{self.bot.no} Failed to prune members.")
            )

        else:
            await m.edit(
                view=green_view(description=f"{self.bot.yes} Members have been pruned.")
            )

    async def _modnick(self, ctx: Context, member: discord.Member):
        """Sets a random moderated nickname."""

        if await self._reject_hierarchy(ctx, member):
            return
        try:
            nick = f"Moderated Nickname {uuid.uuid4()}"[:24]
            await member.edit(nick=nick)
            await ctx.send(
                view=green_view(
                    description=f"{self.bot.yes} Nickname changed to `{nick}`"
                )
            )

        except discord.HTTPException:
            await ctx.send(
                view=red_view(description=f"{self.bot.no} Something went wrong.")
            )

    async def _setnick(self, ctx: Context, member: discord.Member, *, nick: str):
        """Sets a custom nickname."""

        if await self._reject_hierarchy(ctx, member):
            return
        try:
            await member.edit(nick=nick)
            await ctx.send(
                view=green_view(
                    description=f"{self.bot.yes} Nickname for {member.name} was changed to {member.mention}"
                )
            )

        except discord.HTTPException:
            await ctx.send(
                view=red_view(description=f"{self.bot.no} Something went wrong.")
            )

    async def _decancer(self, ctx: Context, member: discord.Member):
        """
        Removes special characters from the user's name
        and renames them as "Moderated Nickname"
        """

        if await self._reject_hierarchy(ctx, member):
            return
        try:
            if (
                member.display_name
                and member.display_name[0] in ANTIHOIST_CHARS
                and not member.display_name.startswith("[AFK] ")
            ):
                await member.edit(
                    nick="Moderated Nickname",
                    reason=f"Decancered member (req. by: {ctx.author}).",
                )
                await ctx.send(
                    view=green_view(
                        description=f"{self.bot.yes} Successfully decancered {member.mention}"
                    )
                )
            else:
                await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} No special characters found."
                    )
                )

        except discord.HTTPException:
            await ctx.send(
                view=red_view(description=f"{self.bot.no} Something went wrong.")
            )

    async def _slowmode(self, ctx: Context, seconds: Optional[int] = None):
        """
        Change the slowmode.
        If no values are given, the bot returns slowmode of the current channel.
        """

        if isinstance(ctx.channel, discord.DMChannel):
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Slow-mode cannot be checked/added."
                )
            )

        if isinstance(
            ctx.channel,
            (
                discord.TextChannel,
                discord.StageChannel,
                discord.ForumChannel,
                discord.Thread,
            ),
        ):
            if seconds is None:
                seconds = ctx.channel.slowmode_delay
                return await ctx.send(
                    view=normal_view(
                        description=f"The slowmode in this channel is `{seconds}` seconds"
                    )
                )

            elif seconds < 0:
                return await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} Slowmode must be a positive number"
                    )
                )

            if seconds > 21600:
                return await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} Slowmode cannot exceed 21600 seconds (6 hours)."
                    )
                )

            await ctx.channel.edit(slowmode_delay=seconds)
            await ctx.send(
                view=green_view(
                    description=f"{self.bot.yes} Slow-mode in this channel has been set to {f'`{seconds}` seconds.' if seconds != 0 else 'none. Chat goes brrrr...'}"
                )
            )

    async def _lock_group(self, ctx: Context):
        """Lock management commands."""

        if ctx.subcommand_passed is None:
            await ctx.send_help(ctx.command)

    async def _lock_channel(
        self,
        ctx: Context,
        role: discord.Role | None = None,
        channel: discord.TextChannel | None = None,
    ):
        """
        Locks a channel with role requirement.
        If role is not given, the bot takes the default role of the guild which is @everyone.
        """

        if ctx.guild is not None:
            role = role or ctx.guild.default_role
            if channel is None and isinstance(ctx.channel, discord.TextChannel):
                channel = ctx.channel

            if isinstance(channel, discord.TextChannel):
                if channel.guild.id != ctx.guild.id:
                    return await ctx.send(
                        view=red_view(
                            description=f"{self.bot.no} Channel must be in this server."
                        )
                    )
                overwrite = channel.overwrites_for(role)
                overwrite.send_messages = False
                overwrite.add_reactions = False

                await channel.set_permissions(role, overwrite=overwrite)
                if ctx.interaction is None:
                    await ctx.message.add_reaction("🔒")
                await ctx.send(
                    view=green_view(
                        title="🔒 Locked",
                        description=f"{self.bot.yes} Channel has been locked for {role.mention}",
                        timestamp=True,
                    )
                )

            else:
                await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} This command can only be used on text channels."
                    )
                )

    async def _lock_server(self, ctx: Context, role: discord.Role | None):
        """
        Locks the whole server with role requirement.
        If role is not given, the bot takes the default role of the guild which is @everyone.
        """

        if ctx.guild is not None:
            role = role or ctx.guild.default_role
            reason = f"Action done by {ctx.author}"
            if ctx.interaction is not None:
                await ctx.defer()
            confirm = ConfirmationView(
                ctx,
                60,
                container=orange_container(
                    description="<:warning:1268855244033363968> Are you sure you want to lock the server?"
                ),
            )
            msg = await ctx.send(view=confirm)
            await confirm.wait()

            if not confirm.value:
                return await msg.edit(
                    view=red_view(
                        description=f"{self.bot.no} Aborted lockdown process."
                    )
                )
            try:
                await msg.delete()
            except discord.HTTPException:
                pass
            m = await ctx.send(
                view=orange_view(description="Server lockdown initiated...")
            )

            failed = 0
            for tc in ctx.guild.text_channels:
                try:
                    await tc.set_permissions(
                        role, send_messages=False, add_reactions=False, reason=reason
                    )
                except discord.HTTPException:
                    failed += 1

            for vc in ctx.guild.voice_channels:
                try:
                    await vc.set_permissions(
                        role, connect=False, speak=False, reason=reason
                    )
                except discord.HTTPException:
                    failed += 1

            suffix = f"\n⚠️ Failed to update {failed} channel(s)." if failed else ""
            await m.edit(
                view=green_view(
                    title="🔒 Server Locked",
                    description=f"{self.bot.yes} The server has been locked by a staff member. You are **not timed out**.{suffix}",
                    header=f"-# {ctx.author}",
                    footer=ctx.guild.name,
                    timestamp=True,
                )
            )

    async def _unlock_group(self, ctx: Context):
        """Unlock management commands."""

        if ctx.subcommand_passed is None:
            await ctx.send_help(ctx.command)

    async def _unlock_channel(
        self,
        ctx: Context,
        role: discord.Role | None = None,
        channel: discord.TextChannel | None = None,
    ):
        """
        Unlocks a channel with role requirement.
        If role is not given, the bot takes the default role of the guild which is @everyone.
        """

        if ctx.guild is not None:
            role = role or ctx.guild.default_role
            if channel is None and isinstance(ctx.channel, discord.TextChannel):
                channel = ctx.channel

            if isinstance(channel, discord.TextChannel):
                if channel.guild.id != ctx.guild.id:
                    return await ctx.send(
                        view=red_view(
                            description=f"{self.bot.no} Channel must be in this server."
                        )
                    )
                overwrite = channel.overwrites_for(role)
                overwrite.send_messages = True
                overwrite.add_reactions = True

                await channel.set_permissions(role, overwrite=overwrite)
                if ctx.interaction is None:
                    await ctx.message.add_reaction("🔓")
                await ctx.send(
                    view=green_view(
                        title="🔓 Unlocked",
                        description=f"{self.bot.yes} Channel has been unlocked for {role.mention}",
                        timestamp=True,
                    )
                )

            else:
                await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} This command can only be used on text channels."
                    )
                )

    async def _unlock_server(self, ctx: Context, role: discord.Role | None):
        """
        Unlocks the whole server with role requirement.
        If role is not given, the bot takes the default role of the guild which is @everyone.
        """

        if ctx.guild is not None:
            role = role or ctx.guild.default_role
            reason = f"Action done by {ctx.author}"
            if ctx.interaction is not None:
                await ctx.defer()
            confirm = ConfirmationView(
                ctx,
                60,
                container=orange_container(
                    description="<:warning:1268855244033363968> Are you sure you want to unlock the server?"
                ),
            )
            msg = await ctx.send(view=confirm)
            await confirm.wait()

            if not confirm.value:
                return await msg.edit(
                    view=red_view(description=f"{self.bot.no} Aborted unlock process.")
                )
            try:
                await msg.delete()
            except discord.HTTPException:
                pass
            m = await ctx.send(
                view=orange_view(description="Server unlock initiated...")
            )

            failed = 0
            for tc in ctx.guild.text_channels:
                try:
                    await tc.set_permissions(
                        role,
                        send_messages=None,
                        add_reactions=None,
                        reason=reason,
                    )
                except discord.HTTPException:
                    failed += 1

            for vc in ctx.guild.voice_channels:
                try:
                    await vc.set_permissions(
                        role, connect=None, speak=None, reason=reason
                    )
                except discord.HTTPException:
                    failed += 1

            suffix = f"\n⚠️ Failed to update {failed} channel(s)." if failed else ""
            await m.edit(
                view=green_view(
                    title="🔓 Server Unlocked",
                    description=f"{self.bot.yes} The server has been unlocked.{suffix}",
                    header=f"-# {ctx.author}",
                    footer=ctx.guild.name,
                    timestamp=True,
                )
            )

    async def _hide(
        self,
        ctx: Context,
        role: discord.Role | None = None,
        channel: discord.TextChannel | None = None,
    ):
        """
        Hides a channel.
        If no role is given, defaults to @everyone.
        """

        if ctx.guild is not None:
            role = role or ctx.guild.default_role
            if channel is None and isinstance(ctx.channel, discord.TextChannel):
                channel = ctx.channel

            if isinstance(channel, discord.TextChannel):
                if channel.guild.id != ctx.guild.id:
                    return await ctx.send(
                        view=red_view(
                            description=f"{self.bot.no} Channel must be in this server."
                        )
                    )
                overwrite = channel.overwrites_for(role)
                overwrite.view_channel = False

                await channel.set_permissions(role, overwrite=overwrite)
                await ctx.send(
                    view=green_view(
                        title="🔓 Hidden",
                        description=f"{self.bot.yes} Channel has been hidden from {role.mention}",
                        timestamp=True,
                    )
                )

            else:
                await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} This command can only be used on text channels."
                    )
                )

    async def _expose(
        self,
        ctx: Context,
        role: discord.Role | None = None,
        channel: discord.TextChannel | None = None,
    ):
        """
        Exposes a channel.
        If no role is given, defaults to @everyone."""

        if ctx.guild is not None:
            role = role or ctx.guild.default_role
            if channel is None and isinstance(ctx.channel, discord.TextChannel):
                channel = ctx.channel

            if isinstance(channel, discord.TextChannel):
                if channel.guild.id != ctx.guild.id:
                    return await ctx.send(
                        view=red_view(
                            description=f"{self.bot.no} Channel must be in this server."
                        )
                    )
                overwrite = channel.overwrites_for(role)
                overwrite.view_channel = True

                await channel.set_permissions(role, overwrite=overwrite)
                await ctx.send(
                    view=green_view(
                        title="🔓 Exposed",
                        description=f"{self.bot.yes} Channel has been exposed to {role.mention}",
                        timestamp=True,
                    )
                )

            else:
                await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} This command can only be used on text channels."
                    )
                )

    async def _purge_messages(self, ctx: Context, amount: int = 100):
        """
        Deletes certain amount of messages.
        If no amount is given, it deletes upto 100 messages.
        """

        if isinstance(ctx.channel, discord.DMChannel):
            return await ctx.send(
                view=red_view(description=f"{self.bot.no} Messages cannot be cleared.")
            )

        if amount > 100:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} I can only purge 100 messages at a time."
                )
            )

        elif amount <= 0:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Purge amount must be a positive number."
                )
            )

        else:
            if isinstance(
                ctx.channel,
                (
                    discord.TextChannel,
                    discord.StageChannel,
                    discord.VoiceChannel,
                    discord.Thread,
                ),
            ):
                if ctx.interaction is None:
                    try:
                        await ctx.message.delete()
                    except discord.HTTPException:
                        pass
                deleted = await ctx.channel.purge(limit=amount)
                await ctx.send(
                    view=green_view(
                        description=f"{self.bot.yes} {len(deleted)} messages cleared by {ctx.author.mention}"
                    ),
                    delete_after=2.5,
                )
            else:
                await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} This command is not supported in this channel type."
                    )
                )

    async def _cleanup_bots(self, ctx: Context, amount: int = 100):
        """
        Cleans up bot's messages in the current channel.
        If no amount is given, it deletes upto 100 messages.
        """

        def is_bot(m: discord.Message) -> bool:
            return m.author == self.bot.user

        if isinstance(ctx.channel, discord.DMChannel):
            return await ctx.send(
                view=red_view(description=f"{self.bot.no} Cannot clear messages.")
            )

        if amount <= 0:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Cleanup amount must be greater than zero."
                )
            )

        if amount > 100:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} I can only clear upto 100 messages at a time."
                )
            )

        else:
            if isinstance(
                ctx.channel,
                (
                    discord.TextChannel,
                    discord.StageChannel,
                    discord.VoiceChannel,
                    discord.Thread,
                ),
            ):
                deleted = await ctx.channel.purge(limit=amount, check=is_bot)
                await ctx.send(
                    view=green_view(
                        description=f"{self.bot.yes} {len(deleted)} bot messages cleared by {ctx.author.mention}"
                    ),
                    delete_after=2.5,
                )
            else:
                await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} This command is not supported in this channel type."
                    )
                )

    async def _kick(self, ctx: Context, member: discord.Member, *, reason: str | None):
        """Kicks a member."""

        if await self._reject_hierarchy(ctx, member):
            return
        reason = reason or f"Kicked by {ctx.author} (ID: {ctx.author.id})"
        await member.kick(reason=reason)
        if ctx.guild:
            await self.moderation.record_manual(
                ctx.guild.id, member.id, ctx.author.id, "kick", reason=reason
            )
            self.bot.dispatch(
                "moderation_event",
                ctx.guild,
                {
                    "action_type": "kick",
                    "source": "manual",
                    "user_id": member.id,
                    "moderator_user_id": ctx.author.id,
                    "reason": reason,
                },
            )
        await ctx.send(
            view=green_view(description=f"{self.bot.yes} Kicked {member.mention}")
        )

    async def _masskick(
        self,
        ctx: Context,
        members: str,
        *,
        reason: str | None,
    ):
        """
        Kick multiple members.
        You can only kick users who are in the server.
        Supply space/comma separated member mentions or IDs.
        """

        targets = self._parse_members(ctx, members)
        if not targets:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} One or more required arguments are missing."
                )
            )

        kicked = 0
        for member in targets:
            if self._hierarchy_error(ctx, member) is not None:
                continue
            item_reason = reason or f"Kicked by {ctx.author} (ID: {ctx.author.id})"
            await member.kick(reason=item_reason)
            if ctx.guild:
                await self.moderation.record_manual(
                    ctx.guild.id, member.id, ctx.author.id, "kick", reason=item_reason
                )
                self.bot.dispatch(
                    "moderation_event",
                    ctx.guild,
                    {
                        "action_type": "kick",
                        "source": "manual",
                        "user_id": member.id,
                        "moderator_user_id": ctx.author.id,
                        "reason": item_reason,
                    },
                )
            kicked += 1
        if kicked == 0:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Could not kick any of those members due to role hierarchy."
                )
            )
        await ctx.send(
            view=green_view(description=f"{self.bot.yes} Kicked {kicked} member(s)")
        )

    async def _ban(self, ctx: Context, member: str, *, reason: str | None):
        """
        Bans a member whether or not they're in the server.
        Supply a member mention or a user ID.
        """

        reason = reason or f"Banned by {ctx.author} (ID: {ctx.author.id})"

        if ctx.guild is None:
            return

        ids = self._extract_ids(member)
        if not ids:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Could not resolve a member mention or user ID."
                )
            )

        user_id = ids[0]
        if user_id == ctx.author.id:
            return await ctx.send(
                view=red_view(description=f"{self.bot.no} You can't target yourself.")
            )
        if ctx.bot.user is not None and user_id == ctx.bot.user.id:
            return await ctx.send(
                view=red_view(description=f"{self.bot.no} You can't target me.")
            )
        target = ctx.guild.get_member(user_id)
        if target is not None:
            if await self._reject_hierarchy(ctx, target):
                return
            await target.ban(reason=f"{reason}")
            await self.moderation.record_manual(
                ctx.guild.id, user_id, ctx.author.id, "ban", reason=reason
            )
            self.bot.dispatch(
                "moderation_event",
                ctx.guild,
                {
                    "action_type": "ban",
                    "source": "manual",
                    "user_id": user_id,
                    "moderator_user_id": ctx.author.id,
                    "reason": reason,
                },
            )
            await ctx.send(
                view=green_view(description=f"{self.bot.yes} Banned {target.mention}")
            )
        else:
            await ctx.guild.ban(discord.Object(id=user_id), reason=f"{reason}")
            await self.moderation.record_manual(
                ctx.guild.id, user_id, ctx.author.id, "ban", reason=reason
            )
            self.bot.dispatch(
                "moderation_event",
                ctx.guild,
                {
                    "action_type": "ban",
                    "source": "manual",
                    "user_id": user_id,
                    "moderator_user_id": ctx.author.id,
                    "reason": reason,
                },
            )
            try:
                user = await self.bot.fetch_user(user_id)
            except discord.HTTPException:
                user = None
            display = str(user) if user is not None else f"<@{user_id}>"
            await ctx.send(
                view=green_view(description=f"{self.bot.yes} Banned {display}")
            )

    async def _banlist(self, ctx: Context):
        """Get a list of all the banned members."""

        if not ctx.guild:
            return

        try:
            banned_users = []
            containers = []

            async for ban_entry in ctx.guild.bans(limit=None):
                banned_users.append(f"{ban_entry.user} (ID: {ban_entry.user.id})")

            if not banned_users:
                return await ctx.send(
                    view=red_view(
                        title=f"{self.bot.no} Banned Users",
                        description="There are no banned users in this server.",
                        timestamp=True,
                    )
                )

            for i in range(0, len(banned_users), 10):
                containers.append(
                    make_container(
                        title="Banned Users",
                        description="- " + "\n- ".join(banned_users[i : i + 10]),
                        timestamp=True,
                    )
                )

            if len(containers) == 1:
                return await ctx.send(view=container_view(containers[0]))
            else:
                paginator = Paginator(ctx, containers)
                return await ctx.send(view=paginator)

        except discord.Forbidden:
            await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} I don't have permission to view the ban list."
                )
            )
        except discord.HTTPException as e:
            await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} An error occurred while fetching the ban list: {str(e)}"
                )
            )
        except Exception as e:
            await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} An unexpected error occurred: {str(e)}"
                )
            )

    async def _massban(
        self,
        ctx: Context,
        members: str,
        *,
        reason: str | None,
    ):
        """
        Mass bans multiple members.
        You can only ban users, who are in the server.
        Supply space/comma separated member mentions or IDs.
        """

        targets = self._parse_members(ctx, members)
        if not targets:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} One or more required arguments are missing."
                )
            )

        audit = reason or f"Banned by {ctx.author} (ID: {ctx.author.id})"
        banned = 0
        for target in targets:
            if self._hierarchy_error(ctx, target) is not None:
                continue
            await target.ban(reason=audit)
            if ctx.guild:
                await self.moderation.record_manual(
                    ctx.guild.id, target.id, ctx.author.id, "ban", reason=audit
                )
                self.bot.dispatch(
                    "moderation_event",
                    ctx.guild,
                    {
                        "action_type": "ban",
                        "source": "manual",
                        "user_id": target.id,
                        "moderator_user_id": ctx.author.id,
                        "reason": audit,
                    },
                )
            banned += 1
            await ctx.send(
                view=green_view(description=f"{self.bot.yes} Banned {target}")
            )
        if banned == 0:
            await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Could not ban any of those members due to role hierarchy."
                )
            )

    async def _softban(
        self, ctx: Context, member: discord.Member, *, reason: str | None
    ):
        """Soft bans a member.

        A softban is basically banning the member from the server but
        then unbanning the member as well. This allows you to essentially
        kick the member while removing their messages.
        """

        if not ctx.guild:
            return
        if await self._reject_hierarchy(ctx, member):
            return

        reason = reason or f"Banned by {ctx.author} (ID: {ctx.author.id})"
        await ctx.guild.ban(member, reason=reason)
        try:
            await ctx.guild.unban(member, reason=reason)
        except discord.HTTPException:
            await self.moderation.record_manual(
                ctx.guild.id,
                member.id,
                ctx.author.id,
                "ban",
                reason=reason,
                metadata={"softban_unban_failed": True},
            )
            return await ctx.send(
                view=red_view(
                    description=(
                        f"{self.bot.no} {member.mention} was **banned**, "
                        "but the follow-up unban failed. Unban them manually if intended."
                    )
                )
            )
        await self.moderation.record_manual(
            ctx.guild.id,
            member.id,
            ctx.author.id,
            "kick",
            reason=reason,
            metadata={"softban": True},
        )
        self.bot.dispatch(
            "moderation_event",
            ctx.guild,
            {
                "action_type": "kick",
                "source": "manual",
                "user_id": member.id,
                "moderator_user_id": ctx.author.id,
                "reason": reason,
                "softban": True,
            },
        )
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Sucessfully soft-banned {member.mention}."
            )
        )

    async def _unban(self, ctx: Context, id: int):
        """Unbans a member."""

        try:
            if ctx.guild is not None:
                user = self.bot.get_user(id)
                if user is None:
                    try:
                        user = await self.bot.fetch_user(id)
                    except discord.HTTPException:
                        user = None
                reason = f"Unbanned by {ctx.author} (ID: {ctx.author.id})"
                await ctx.guild.unban(discord.Object(id=id), reason=reason)
                await self.moderation.record_manual(
                    ctx.guild.id, id, ctx.author.id, "unban", reason=reason
                )
                self.bot.dispatch(
                    "moderation_event",
                    ctx.guild,
                    {
                        "action_type": "unban",
                        "source": "manual",
                        "user_id": id,
                        "moderator_user_id": ctx.author.id,
                    },
                )
                await ctx.send(
                    view=green_view(
                        description=f"{self.bot.yes} Unbanned {user or f'<@{id}>'}"
                    )
                )

        except discord.NotFound:
            await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Not a valid previously banned member or the member could not be found."
                )
            )

    async def _timeout(
        self,
        ctx: Context,
        member: discord.Member,
        duration: str,
        *,
        reason: str | None,
    ):
        """
        Timeouts a member for a specific duration.
        Maximum duration of timeout: 28 days (API limitation)
        Use 5m for 5 mins, 1h for 1 hour etc...
        """

        if await self._reject_hierarchy(ctx, member):
            return
        reason = reason or f"Action done by {ctx.author}"
        _, error = _validate_duration(duration)
        if error is not None:
            return await ctx.send(view=red_view(description=f"{self.bot.no} {error}"))
        humanly_duration = humanfriendly.parse_timespan(duration)

        await member.timeout(
            discord.utils.utcnow() + datetime.timedelta(seconds=humanly_duration),
            reason=reason,
        )
        if ctx.guild:
            await self.moderation.record_manual(
                ctx.guild.id,
                member.id,
                ctx.author.id,
                "timeout",
                reason=reason,
                duration_seconds=int(humanly_duration),
            )
            self.bot.dispatch(
                "moderation_event",
                ctx.guild,
                {
                    "action_type": "timeout",
                    "source": "manual",
                    "user_id": member.id,
                    "moderator_user_id": ctx.author.id,
                    "reason": reason,
                    "duration_seconds": int(humanly_duration),
                },
            )
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} {member.mention} has been timed out for {duration}."
            )
        )

    async def _remove_timeout(
        self, ctx: Context, member: discord.Member, *, reason: str | None
    ):
        """Removes a member from timeout."""

        if await self._reject_hierarchy(ctx, member):
            return
        reason = reason or f"Action done by {ctx.author}"
        await member.timeout(None, reason=reason)
        if ctx.guild:
            await self.moderation.resolve_active(
                ctx.guild.id,
                member.id,
                resolved_by=ctx.author.id,
                action_types=("timeout",),
            )
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} {member.mention} has been removed from timeout!"
            )
        )

    async def _addrole(self, ctx: Context, user: discord.Member, *, role: discord.Role):
        """Assign role to a user."""
        if err := self._role_hierarchy_error(ctx, role):
            return await ctx.send(view=red_view(description=f"{self.bot.no} {err}"))

        if role not in user.roles:
            await user.add_roles(role)
            await ctx.send(
                view=green_view(
                    description=f"{self.bot.yes} Successfully added {role.mention} to {user.mention}"
                )
            )

        else:
            await ctx.send(
                view=orange_view(
                    description=f"{self.bot.no} {user.mention} already has {role.mention} role."
                )
            )

    async def _removerole(
        self, ctx: Context, user: discord.Member, *, role: discord.Role
    ):
        """Remove role from a user."""
        if err := self._role_hierarchy_error(ctx, role):
            return await ctx.send(view=red_view(description=f"{self.bot.no} {err}"))

        if role in user.roles:
            await user.remove_roles(role)
            await ctx.send(
                view=green_view(
                    description=f"{self.bot.yes} Successfully removed {role.mention} from {user.mention}"
                )
            )
        else:
            await ctx.send(
                view=orange_view(
                    description=f"{self.bot.no} {user.mention} does not have {role.mention} role."
                )
            )

    async def _clone_role(self, ctx: Context, role: discord.Role):
        """Clone a role."""
        if not ctx.guild:
            return

        if err := self._role_hierarchy_error(ctx, role):
            return await ctx.send(view=red_view(description=f"{self.bot.no} {err}"))

        new_role = await ctx.guild.create_role(
            name=role.name,
            permissions=role.permissions,
            colour=role.colour,
            hoist=role.hoist,
            mentionable=role.mentionable,
            reason=f"Role cloned by {ctx.author}",
        )

        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Role **{new_role.mention}** cloned successfully!"
            )
        )

    async def _create_role(
        self,
        ctx: Context,
        name: str,
        color: str | None = None,
        hoist: bool = False,
    ):
        """Create a new role with color and hoist options."""

        parsed_color: discord.Color = discord.Color.default()
        if color:
            try:
                parsed_color = discord.Color.from_str(color)
            except ValueError:
                _named_colors = {
                    "default": discord.Color.default,
                    "teal": discord.Color.teal,
                    "dark_teal": discord.Color.dark_teal,
                    "green": discord.Color.green,
                    "dark_green": discord.Color.dark_green,
                    "blue": discord.Color.blue,
                    "dark_blue": discord.Color.dark_blue,
                    "purple": discord.Color.purple,
                    "dark_purple": discord.Color.dark_purple,
                    "magenta": discord.Color.magenta,
                    "dark_magenta": discord.Color.dark_magenta,
                    "gold": discord.Color.gold,
                    "dark_gold": discord.Color.dark_gold,
                    "orange": discord.Color.orange,
                    "dark_orange": discord.Color.dark_orange,
                    "red": discord.Color.red,
                    "dark_red": discord.Color.dark_red,
                    "lighter_grey": discord.Color.lighter_grey,
                    "dark_grey": discord.Color.dark_grey,
                    "light_grey": discord.Color.light_grey,
                    "darker_grey": discord.Color.darker_grey,
                    "blurple": discord.Color.blurple,
                    "greyple": discord.Color.greyple,
                    "yellow": discord.Color.yellow,
                }
                factory = _named_colors.get(color.strip().lower().replace(" ", "_"))
                if factory is None:
                    return await ctx.send(
                        view=red_view(
                            description=f"{self.bot.no} Invalid color: `{color}`."
                        )
                    )
                parsed_color = factory()

        if ctx.guild is not None:
            await ctx.guild.create_role(
                reason=f"Role created by {ctx.author}",
                name=name,
                color=parsed_color,
                hoist=hoist,
            )
            await ctx.send(
                view=green_view(
                    description=f"{self.bot.yes} Role created successfully!"
                )
            )

    async def _delete_role(self, ctx: Context, *, role: discord.Role):
        """Delete a role."""

        if ctx.guild is not None:
            if err := self._role_hierarchy_error(ctx, role):
                return await ctx.send(view=red_view(description=f"{self.bot.no} {err}"))
            if role in ctx.guild.roles:
                await role.delete()
                await ctx.send(
                    view=green_view(
                        description=f"{self.bot.yes} Role deleted successfully!"
                    )
                )

    async def _role_list(self, ctx: Context):
        """List all the server roles."""

        if ctx.guild is not None:
            roles = sorted(ctx.guild.roles, key=lambda x: x.position, reverse=True)
            containers = []

            chunk_size = 10
            role_chunks = [
                roles[i : i + chunk_size] for i in range(0, len(roles), chunk_size)
            ]

            for chunk in role_chunks:
                description = "\n\n".join(
                    [f"{role.mention} `({role.id})` • {role.name}" for role in chunk]
                )
                containers.append(
                    make_container(
                        title=f"{ctx.guild.name} Roles ({len(roles)})",
                        description=description,
                        thumbnail_url=ctx.guild.icon.url if ctx.guild.icon else None,
                        timestamp=True,
                    )
                )

            if not containers:
                return await ctx.send(
                    view=orange_view(description=f"{self.bot.no} No roles to display.")
                )

            if len(containers) == 1:
                return await ctx.send(view=container_view(containers[0]))
            else:
                view = Paginator(ctx, containers)
                return await ctx.send(view=view)

    async def _create_channel(self, ctx: Context, name: str):
        """Creates a new channel."""

        if ctx.guild is not None:
            await ctx.guild.create_text_channel(name)
            await ctx.send(
                view=green_view(
                    description=f"{self.bot.yes} Channel created successfully!"
                )
            )

    async def _delete_channel(
        self, ctx: Context, channel: discord.TextChannel | discord.ForumChannel
    ):
        """Delete a channel."""
        if ctx.guild and channel.guild.id != ctx.guild.id:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Channel must be in this server."
                )
            )

        await channel.delete()
        await ctx.send(
            view=green_view(description=f"{self.bot.yes} Channel deleted successfully!")
        )

    async def _channel_list(self, ctx: Context):
        """List all the server channels."""

        if ctx.guild is not None:
            channels = [
                channel
                for channel in ctx.guild.channels
                if not isinstance(channel, discord.CategoryChannel)
            ]
            containers = []

            channels_by_category = {}
            channels_without_category = []

            for channel in channels:
                if isinstance(channel, discord.TextChannel) and channel.category:
                    category_id = str(channel.category.id)
                    if category_id not in channels_by_category:
                        channels_by_category[category_id] = {
                            "category": channel.category,
                            "channels": [],
                        }
                    channels_by_category[category_id]["channels"].append(channel)
                else:
                    channels_without_category.append(channel)

            thumb = ctx.guild.icon.url if ctx.guild.icon else None
            if channels_without_category:
                description = "".join(
                    [
                        f"```asciidoc\nNo category\n\t{channel.name} :: {channel.type} :: {channel.id}\n```"
                        for channel in channels_without_category
                    ]
                )

                containers.append(
                    make_container(
                        title=f"{ctx.guild.name} Channels ({len(channels)})",
                        description=description,
                        thumbnail_url=thumb,
                        timestamp=True,
                    )
                )

            for category_info in channels_by_category.values():
                category = category_info["category"]
                category_name = category.name if category else "No category"
                category_id = category.id if category else "No category"

                description = "".join(
                    [
                        f"```asciidoc\n{category_name} :: '{category_id}'\n\t{channel.name} :: {channel.type} :: {channel.id}\n```"
                        for channel in category_info["channels"]
                    ]
                )

                containers.append(
                    make_container(
                        title=f"{ctx.guild.name} Channels ({len(channels)})",
                        description=description,
                        thumbnail_url=thumb,
                        timestamp=True,
                    )
                )

            if not containers:
                return await ctx.send(
                    view=orange_view(
                        description=f"{self.bot.no} No channels to display."
                    )
                )

            if len(containers) == 1:
                return await ctx.send(view=container_view(containers[0]))
            else:
                view = Paginator(ctx, containers)
                return await ctx.send(view=view)

    async def _channel_topic(
        self,
        ctx: Context,
        channel: str | None = None,
        *,
        text: str,
    ):
        """
        Change the channel topic.
        If no channel is given, it will default to the current channel.
        Supply a channel mention or ID when specifying one.
        """

        target = self._parse_channel(ctx, channel) if channel else ctx.channel
        if target is None or not isinstance(
            target, (discord.TextChannel, discord.ForumChannel)
        ):
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} You can only change the topic of text/forum channels."
                )
            )

        try:
            await target.edit(topic=text)  # type: ignore

        except discord.HTTPException:
            await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} You can only change the topic of text/forum channels."
                )
            )

        else:
            await ctx.send(
                view=green_view(
                    description=f"{self.bot.yes} Channel topic changed successfully!"
                )
            )

    async def _warn(
        self,
        ctx: Context,
        member: discord.Member,
        *,
        reason: str = "No reason provided.",
    ):
        """Warn a member. Auto-actions fire if warn thresholds are configured."""

        if not ctx.guild or not self.bot.db:
            return

        if member.id in (ctx.author.id, self.bot.user.id):  # type: ignore
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} You can't warn yourself or the bot."
                )
            )

        if (
            ctx.author.top_role.position <= member.top_role.position  # type: ignore
            and ctx.guild.owner_id != ctx.author.id
        ):
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} You can't warn someone with an equal or higher role."
                )
            )

        if (
            ctx.guild.me is None
            or ctx.guild.me.top_role.position <= member.top_role.position
        ):
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} I can't warn someone with a higher or equal role to mine."
                )
            )

        await self.moderation.record_manual(
            ctx.guild.id,
            member.id,
            ctx.author.id,
            "warn",
            reason=reason,
        )
        self.bot.dispatch(
            "moderation_event",
            ctx.guild,
            {
                "action_type": "warn",
                "source": "manual",
                "user_id": member.id,
                "moderator_user_id": ctx.author.id,
                "reason": reason,
            },
        )

        warn_count = await self.moderation.warn_count(
            ctx.guild.id,
            member.id,
            decay_days=await self.protection.warn_decay_days(ctx.guild.id),
        )

        automod_cog = self.bot.get_cog("AutoModConfig")
        thresholds = await self.protection.thresholds(ctx.guild.id)

        next_action_str = ""
        for t in sorted(thresholds, key=lambda x: x["warns"]):
            if t["warns"] > warn_count:
                next_action_str = (
                    f"\n⚠️ Next action at **{t['warns']} warns**: "
                    f"{t['action'].replace('_', ' ').title()}"
                )
                break

        await ctx.send(
            view=orange_view(
                title="<:warning:1268855244033363968>  Member Warned",
                description=(
                    f"**Member:** {member.mention}\n"
                    f"**Moderator:** {ctx.author.mention}\n"
                    f"**Reason:** {reason}\n"
                    f"**Total warns:** `{warn_count}`" + next_action_str
                ),
                header=f"-# {ctx.author}",
                thumbnail_url=member.display_avatar.url,
                timestamp=True,
            )
        )

        try:
            await member.send(
                view=orange_view(
                    title=f"You received a warning in {ctx.guild.name}",
                    description=(
                        f"**Reason:** {reason}\n"
                        f"**Moderator:** {ctx.author}\n"
                        f"**Your total warns:** `{warn_count}`" + next_action_str
                    ),
                    thumbnail_url=ctx.guild.icon.url if ctx.guild.icon else None,
                    timestamp=True,
                )
            )
        except discord.HTTPException:
            pass

        if automod_cog and hasattr(automod_cog, "check_warn_threshold"):
            await automod_cog.check_warn_threshold(  # type: ignore[union-attr]
                member.id, ctx.guild.id, warn_count=warn_count
            )

    async def _warnings(
        self,
        ctx: Context,
        member: discord.User | discord.Member | None = None,
    ):
        """Show all warnings for a member (defaults to yourself)."""

        member = member or ctx.author
        if not ctx.guild or not self.bot.db:
            return

        records = await self.moderation.list_cases(
            ctx.guild.id,
            subject_user_id=member.id,
            action_types=WARN_ACTIONS,
            status="active",
            limit=500,
        )

        if not records:
            return await ctx.send(
                view=green_view(
                    title=f"Warnings — {member.name}",
                    description=f"{self.bot.yes} This member has no warnings.",
                    thumbnail_url=member.display_avatar.url,
                    timestamp=True,
                )
            )

        thresholds = await self.protection.thresholds(ctx.guild.id)

        total = len(records)
        threshold_note = ""
        for t in sorted(thresholds, key=lambda x: int(x["warns"])):
            if total >= int(t["warns"]):
                threshold_note = (
                    f"\n⚠️ **{t['warns']}-warn threshold** reached → "
                    f"**{str(t['action']).replace('_', ' ').title()}**"
                )

        chunks = [records[i : i + 5] for i in range(0, total, 5)]
        containers = []

        for chunk in chunks:
            lines = []
            for r in chunk:
                mod = ctx.guild.get_member(r["moderator_user_id"])
                mod_str = mod.mention if mod else f"`{r['moderator_user_id']}`"
                reason_display = r["reason"] or "No reason provided."
                ts = (
                    f"<t:{int(r['created_at'].timestamp())}:R>"
                    if r["created_at"]
                    else ""
                )
                lines.append(
                    f"**ID `{short_case_id(r['case_id'])}`** {ts}\n"
                    f"Reason: {discord.utils.escape_markdown(reason_display)}\n"
                    f"Moderator: {mod_str}\n"
                )

            containers.append(
                make_container(
                    title=f"Warnings — {member.name}  ({total} total)",
                    description="\n".join(lines) + threshold_note,
                    thumbnail_url=member.display_avatar.url,
                    timestamp=True,
                )
            )

        if len(containers) == 1:
            return await ctx.send(view=container_view(containers[0]))

        view = Paginator(ctx, containers)
        await ctx.send(view=view)

    async def _deletewarn(self, ctx: Context, member: discord.Member, warn_id: str):
        """Soft-resolve a specific warning by its case ID (full or short)."""

        if not ctx.guild or not self.bot.db:
            return

        case = await self.moderation.resolve_identifier(
            ctx.guild.id,
            warn_id,
            subject_user_id=member.id,
        )
        if (
            case is None
            or case.get("status") != "active"
            or case.get("action_type") not in WARN_ACTIONS
        ):
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Warn ID `{warn_id}` not found for {member.mention}."
                )
            )

        resolved = await self.moderation.resolve_case(
            ctx.guild.id,
            case["case_id"],
            resolved_by=ctx.author.id,
        )
        if not resolved:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Warn ID `{warn_id}` could not be removed."
                )
            )
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Warn ID `{warn_id}` deleted for {member.mention}."
            )
        )

    async def _clearwarns(self, ctx: Context, member: discord.Member):
        """Clear ALL warnings for a member.  [Plus]"""

        if not ctx.guild or not self.bot.db:
            return

        count = await self.moderation.warn_count(ctx.guild.id, member.id)

        if count == 0:
            return await ctx.send(
                view=orange_view(
                    description=f"{self.bot.no} {member.mention} has no warnings to clear."
                )
            )

        if ctx.interaction is not None:
            await ctx.defer()
        confirm = ConfirmationView(
            ctx,
            30,
            container=orange_container(
                description=(
                    f"<:warning:1268855244033363968> This will clear "
                    f"**{count}** warning(s) for {member.mention}. Are you sure?"
                )
            ),
        )
        msg = await ctx.send(view=confirm)
        await confirm.wait()

        if not confirm.value:
            return await msg.edit(
                view=red_view(
                    description=f"{self.bot.no} Cancelled — no warns were deleted."
                ),
            )

        resolved = await self.moderation.resolve_warnings(
            ctx.guild.id, member.id, resolved_by=ctx.author.id
        )
        await msg.edit(
            view=green_view(
                description=f"{self.bot.yes} Cleared **{resolved}** warning(s) for {member.mention}."
            ),
        )

    @commands.command(name="ban")
    @commands.guild_only()
    @commands.has_permissions(ban_members=True)
    @commands.bot_has_permissions(ban_members=True)
    @commands.cooldown(1, 10, commands.BucketType.user)
    async def ban(
        self,
        ctx: Context,
        targets: str,
        *,
        reason: str | None = None,
        soft: bool = False,
    ) -> Any:
        """Ban one or more members; prefix reason with soft:true to ban then unban."""
        ids = self._extract_ids(targets)
        if not ids or ctx.guild is None:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Provide at least one member mention or user ID."
                )
            )

        if reason:
            soft_match = re.match(
                r"^soft\s*[:=]\s*(true|false|yes|no|1|0)(?:\s+(.*))?$",
                reason.strip(),
                re.IGNORECASE | re.DOTALL,
            )
            if soft_match:
                soft = soft_match.group(1).lower() in {"true", "yes", "1"}
                reason = (soft_match.group(2) or "").strip() or None

        audit = reason or f"Banned by {ctx.author} (ID: {ctx.author.id})"
        if soft:
            banned: list[str] = []
            unban_failed: list[str] = []
            bot_id = getattr(self.bot.user, "id", None)
            for user_id in ids:
                if user_id == ctx.author.id or (bot_id is not None and user_id == bot_id):
                    continue
                member = ctx.guild.get_member(user_id)
                if (
                    member is not None
                    and self._hierarchy_error(ctx, member) is not None
                ):
                    continue
                try:
                    await ctx.guild.ban(
                        member or discord.Object(id=user_id), reason=audit
                    )
                except discord.HTTPException:
                    continue
                try:
                    await ctx.guild.unban(discord.Object(id=user_id), reason=audit)
                except discord.HTTPException:
                    await self.moderation.record_manual(
                        ctx.guild.id,
                        user_id,
                        ctx.author.id,
                        "ban",
                        reason=audit,
                        metadata={"softban_unban_failed": True},
                    )
                    unban_failed.append(f"<@{user_id}>")
                    continue
                await self.moderation.record_manual(
                    ctx.guild.id,
                    user_id,
                    ctx.author.id,
                    "kick",
                    reason=audit,
                    metadata={"softban": True},
                )
                self.bot.dispatch(
                    "moderation_event",
                    ctx.guild,
                    {
                        "action_type": "kick",
                        "source": "manual",
                        "user_id": user_id,
                        "moderator_user_id": ctx.author.id,
                        "softban": True,
                    },
                )
                banned.append(f"<@{user_id}>")
            if not banned and not unban_failed:
                return await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} Could not soft-ban those users."
                    )
                )
            if unban_failed:
                parts = []
                if banned:
                    parts.append(f"Soft-banned {', '.join(banned)}.")
                parts.append(
                    f"Banned {', '.join(unban_failed)}, but the follow-up unban failed."
                )
                return await ctx.send(
                    view=red_view(description=f"{self.bot.no} {' '.join(parts)}")
                )
            return await ctx.send(
                view=green_view(
                    description=f"{self.bot.yes} Soft-banned {', '.join(banned)}."
                )
            )

        if len(ids) == 1:
            await self._ban(ctx, targets, reason=reason)
        else:
            await self._massban(ctx, targets, reason=reason)

    @commands.command(name="unban")
    @commands.guild_only()
    @commands.has_permissions(ban_members=True)
    @commands.bot_has_permissions(ban_members=True)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def unban(self, ctx: Context, user_id: int) -> Any:
        """Unban a user by ID."""
        await self._unban(ctx, user_id)

    @commands.command(name="banlist")
    @commands.guild_only()
    @commands.has_permissions(ban_members=True)
    @commands.cooldown(1, 10, commands.BucketType.guild)
    async def banlist(self, ctx: Context) -> Any:
        """List banned users in this server."""
        await self._banlist(ctx)

    @commands.command(name="kick")
    @commands.guild_only()
    @commands.has_permissions(kick_members=True)
    @commands.bot_has_permissions(kick_members=True)
    @commands.cooldown(1, 10, commands.BucketType.user)
    async def kick(
        self, ctx: Context, targets: str, *, reason: str | None = None
    ) -> Any:
        """Kick one or more members currently in the server."""
        ids = self._extract_ids(targets)
        if not ids or ctx.guild is None:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Provide at least one member mention or ID."
                )
            )
        if len(ids) == 1:
            member = ctx.guild.get_member(ids[0])
            if member is None:
                return await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} That member is not in this server."
                    )
                )
            await self._kick(ctx, member, reason=reason)
        else:
            await self._masskick(ctx, targets, reason=reason)

    @commands.command(name="timeout")
    @commands.guild_only()
    @commands.has_permissions(moderate_members=True)
    @commands.bot_has_permissions(moderate_members=True)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def timeout(
        self,
        ctx: Context,
        member: discord.Member,
        duration: str | None = None,
        *,
        reason: str | None = None,
    ) -> Any:
        """Timeout a member; omit the duration to remove their timeout."""
        if duration is None:
            await self._remove_timeout(ctx, member, reason=reason)
        else:
            await self._timeout(ctx, member, duration, reason=reason)

    @commands.command(name="warn")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def warn(
        self,
        ctx: Context,
        member: discord.Member,
        *,
        reason: str = "No reason provided.",
    ) -> Any:
        """Warn a member. Automod thresholds fire when configured."""
        await self._warn(ctx, member, reason=reason)

    @commands.command(name="warnings")
    @commands.guild_only()
    @commands.cooldown(1, 3, commands.BucketType.user)
    async def warnings(
        self,
        ctx: Context,
        member: discord.Member | None = None,
        warn_id: str | None = None,
        clear: bool = False,
    ) -> Any:
        """List warnings; supply warn_id to delete one or clear:true for all."""
        is_mod = (
            isinstance(ctx.author, discord.Member)
            and ctx.author.guild_permissions.manage_messages
        )
        if (
            clear
            or warn_id is not None
            or (member is not None and member != ctx.author)
        ):
            if not is_mod:
                return await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} You need the **Manage Messages** permission to manage or view other members' warnings."
                    )
                )

        if clear:
            if member is None:
                return await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} Specify a member to clear warnings for."
                    )
                )
            try:
                await premium(Feature.MODERATION_ADVANCED).predicate(ctx)
            except commands.CheckFailure as exc:
                return await ctx.send(view=red_view(description=f"{self.bot.no} {exc}"))
            await self._clearwarns(ctx, member)
        elif warn_id is not None:
            if member is None:
                return await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} Specify a member and warn ID."
                    )
                )
            await self._deletewarn(ctx, member, warn_id)
        else:
            await self._warnings(ctx, member)

    @commands.command(name="clear")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @commands.bot_has_permissions(manage_messages=True)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def clear(
        self, ctx: Context, amount: int = 100, bot_only: bool = False
    ) -> Any:
        """Clear messages; bot_only:true removes only this bot's messages."""
        if bot_only:
            await self._cleanup_bots(ctx, amount)
        else:
            await self._purge_messages(ctx, amount)

    @commands.command(name="slowmode")
    @commands.guild_only()
    @commands.has_permissions(manage_channels=True)
    @commands.bot_has_permissions(manage_channels=True)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def slowmode(self, ctx: Context, seconds: int | None = None) -> Any:
        """Show or set this channel's slowmode delay in seconds."""
        await self._slowmode(ctx, seconds)

    @commands.command(name="prune")
    @commands.guild_only()
    @commands.has_permissions(kick_members=True, manage_guild=True)
    @commands.bot_has_permissions(kick_members=True, manage_guild=True)
    @commands.cooldown(1, 10, commands.BucketType.guild)
    async def prune(self, ctx: Context, days: int, roles: str = "") -> Any:
        """Kick inactive members; roles are space/comma separated mentions or IDs."""
        await self._prune(ctx, days, roles)

    @commands.command(name="nick")
    @commands.guild_only()
    @commands.has_permissions(manage_nicknames=True)
    @commands.bot_has_permissions(manage_nicknames=True)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def nick(
        self, ctx: Context, member: discord.Member, nickname: str | None = None
    ) -> Any:
        """Set a nickname; omit it to apply a moderated placeholder."""
        if nickname:
            await self._setnick(ctx, member, nick=nickname)
        else:
            await self._modnick(ctx, member)

    @commands.command(name="decancer")
    @commands.guild_only()
    @commands.has_permissions(manage_nicknames=True)
    @commands.bot_has_permissions(manage_nicknames=True)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def decancer(self, ctx: Context, member: discord.Member) -> Any:
        """Rename a member whose name starts with hoisting characters."""
        await self._decancer(ctx, member)

    @commands.command(name="visibility")
    @commands.guild_only()
    @commands.has_permissions(manage_channels=True)
    @commands.bot_has_permissions(manage_channels=True)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def visibility(
        self,
        ctx: Context,
        hide: bool = True,
        role: discord.Role | None = None,
        channel: discord.TextChannel | None = None,
    ) -> Any:
        """Hide or expose a channel for a role."""
        if hide:
            await self._hide(ctx, role, channel)
        else:
            await self._expose(ctx, role, channel)

    @commands.command(name="lock")
    @commands.guild_only()
    @commands.has_permissions(manage_channels=True)
    @commands.bot_has_permissions(manage_channels=True)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def lock(
        self,
        ctx: Context,
        target: Literal["channel", "server"] = "channel",
        locked: bool = True,
        role: discord.Role | None = None,
        channel: discord.TextChannel | None = None,
    ) -> Any:
        """Lock or unlock a channel or the whole server."""
        if target == "channel":
            if locked:
                await self._lock_channel(ctx, role, channel)
            else:
                await self._unlock_channel(ctx, role, channel)
        else:
            # Channel locks are core moderation; locking an entire server is
            # part of the full protection/lockdown toolkit.
            try:
                await premium(Feature.PROTECTION_LOCKDOWN).predicate(ctx)
            except commands.CheckFailure as exc:
                return await ctx.send(view=red_view(description=f"{self.bot.no} {exc}"))
            if locked:
                await self._lock_server(ctx, role)
            else:
                await self._unlock_server(ctx, role)

    @commands.command(name="role")
    @commands.guild_only()
    @commands.has_permissions(manage_roles=True)
    @commands.bot_has_permissions(manage_roles=True)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def role(
        self,
        ctx: Context,
        action: Literal["add", "remove", "create", "delete", "clone", "list"],
        member: discord.Member | None = None,
        role: discord.Role | None = None,
        name: str | None = None,
        color: str | None = None,
        hoist: bool = False,
    ) -> Any:
        """Manage roles with a single command."""
        missing = f"{self.bot.no} Provide the arguments needed for `{action}`."
        if action in ("add", "remove"):
            if member is None or role is None:
                return await ctx.send(view=red_view(description=missing))
            if action == "add":
                await self._addrole(ctx, member, role=role)
            else:
                await self._removerole(ctx, member, role=role)
        elif action == "create":
            if not name:
                return await ctx.send(view=red_view(description=missing))
            await self._create_role(ctx, name, color=color, hoist=hoist)
        elif action in ("delete", "clone"):
            if role is None:
                return await ctx.send(view=red_view(description=missing))
            if action == "delete":
                await self._delete_role(ctx, role=role)
            else:
                await self._clone_role(ctx, role)
        else:
            await self._role_list(ctx)

    @commands.command(name="channel")
    @commands.guild_only()
    @commands.has_permissions(manage_channels=True)
    @commands.bot_has_permissions(manage_channels=True)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def channel(
        self,
        ctx: Context,
        action: Literal["create", "delete", "list", "topic"],
        name: str | None = None,
        channel: discord.TextChannel | discord.ForumChannel | None = None,
        text: str | None = None,
    ) -> Any:
        """Manage channels with a single command."""
        missing = f"{self.bot.no} Provide the arguments needed for `{action}`."
        if action == "create":
            if not name:
                return await ctx.send(view=red_view(description=missing))
            await self._create_channel(ctx, name)
        elif action == "delete":
            if channel is None:
                return await ctx.send(view=red_view(description=missing))
            await self._delete_channel(ctx, channel)
        elif action == "topic":
            if text is None:
                return await ctx.send(view=red_view(description=missing))
            await self._channel_topic(
                ctx, str(channel.id) if channel else None, text=text
            )
        else:
            await self._channel_list(ctx)

    @commands.command(name="logs")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @commands.cooldown(2, 60, commands.BucketType.user)
    async def logs(
        self,
        ctx: Context,
        channel: discord.TextChannel | None = None,
        *,
        modules: str = "",
    ) -> Any:
        """Set the log channel and/or the events that are logged."""
        if channel is None and not modules:
            return await ctx.send(
                view=green_view(
                    description="Use `@Lucent logs #channel <modules>` to set the log channel and/or configure logging."
                )
            )
        if channel is not None:
            await self._set_logs(ctx, channel)
        if modules:
            await self._set_logconfig(ctx, modules)

    @commands.command(name="insights")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @commands.cooldown(1, 30, commands.BucketType.user)
    async def insights(self, ctx: Context) -> Any:
        """Detailed server insights (Pro)."""
        try:
            await premium(Feature.ANALYTICS_ENABLED).predicate(ctx)
        except commands.CheckFailure as exc:
            return await ctx.send(view=red_view(description=str(exc)))
        await self._insights(ctx)


def _mod_cog(interaction: discord.Interaction) -> Mod:
    cog = cast(Lucent, interaction.client).get_cog("Mod")
    if cog is None:
        raise discord.app_commands.CheckFailure("The moderation cog is not loaded.")
    return cast(Mod, cog)


def _context_cooldown_key(interaction: discord.Interaction) -> tuple[int | None, int]:
    """Mirror the slash commands' per-user cooldown bucket."""
    return interaction.guild_id, interaction.user.id


async def _reject_target(
    interaction: discord.Interaction, cog: Mod, member: discord.Member
) -> bool:
    """Reject hierarchy-invalid targets with a private, actionable message."""
    ctx = cast(Context, _InteractionContext(interaction))
    error = cog._hierarchy_error(ctx, member)
    if error is None:
        return False
    bot = cast(Lucent, interaction.client)
    await interaction.response.send_message(
        view=red_view(description=f"{bot.no} {error}")
    )
    return True


@discord.app_commands.context_menu(name="Ban")
@discord.app_commands.guild_only()
@discord.app_commands.default_permissions(ban_members=True)
@discord.app_commands.checks.has_permissions(ban_members=True)
@discord.app_commands.checks.bot_has_permissions(ban_members=True)
@discord.app_commands.checks.cooldown(1, 10, key=_context_cooldown_key)
async def ban_context(interaction: discord.Interaction, member: discord.Member) -> None:
    """Ban a member from the right-click menu (asks for a reason)."""
    cog = _mod_cog(interaction)
    if await _reject_target(interaction, cog, member):
        return
    await interaction.response.send_modal(_ReasonModal(cog, member, "ban"))


@discord.app_commands.context_menu(name="Kick")
@discord.app_commands.guild_only()
@discord.app_commands.default_permissions(kick_members=True)
@discord.app_commands.checks.has_permissions(kick_members=True)
@discord.app_commands.checks.bot_has_permissions(kick_members=True)
@discord.app_commands.checks.cooldown(1, 10, key=_context_cooldown_key)
async def kick_context(
    interaction: discord.Interaction, member: discord.Member
) -> None:
    """Kick a member from the right-click menu (asks for a reason)."""
    cog = _mod_cog(interaction)
    if await _reject_target(interaction, cog, member):
        return
    await interaction.response.send_modal(_ReasonModal(cog, member, "kick"))


@discord.app_commands.context_menu(name="Warn")
@discord.app_commands.guild_only()
@discord.app_commands.default_permissions(manage_messages=True)
@discord.app_commands.checks.has_permissions(manage_messages=True)
@discord.app_commands.checks.cooldown(1, 5, key=_context_cooldown_key)
async def warn_context(
    interaction: discord.Interaction, member: discord.Member
) -> None:
    """Warn a member from the right-click menu (asks for a reason)."""
    cog = _mod_cog(interaction)
    if await _reject_target(interaction, cog, member):
        return
    await interaction.response.send_modal(_ReasonModal(cog, member, "warn"))


@discord.app_commands.context_menu(name="Timeout")
@discord.app_commands.guild_only()
@discord.app_commands.default_permissions(moderate_members=True)
@discord.app_commands.checks.has_permissions(moderate_members=True)
@discord.app_commands.checks.bot_has_permissions(moderate_members=True)
@discord.app_commands.checks.cooldown(1, 5, key=_context_cooldown_key)
async def timeout_context(
    interaction: discord.Interaction, member: discord.Member
) -> None:
    """Timeout a member from the right-click menu (asks for duration and reason)."""
    cog = _mod_cog(interaction)
    if await _reject_target(interaction, cog, member):
        return
    await interaction.response.send_modal(_TimeoutModal(cog, member))


@discord.app_commands.context_menu(name="View Cases")
@discord.app_commands.guild_only()
@discord.app_commands.default_permissions(manage_messages=True)
@discord.app_commands.checks.has_permissions(manage_messages=True)
@discord.app_commands.checks.cooldown(1, 5, key=_context_cooldown_key)
async def view_cases_context(
    interaction: discord.Interaction, member: discord.Member
) -> None:
    """Show a member's warning cases from the right-click menu."""
    cog = _mod_cog(interaction)
    ctx = cast(Context, _InteractionContext(interaction))
    await _invoke(cog.warnings, cog, ctx, member)


@discord.app_commands.context_menu(name="Delete")
@discord.app_commands.guild_only()
@discord.app_commands.default_permissions(manage_messages=True)
@discord.app_commands.checks.has_permissions(manage_messages=True)
@discord.app_commands.checks.bot_has_permissions(manage_messages=True)
@discord.app_commands.checks.cooldown(1, 5, key=_context_cooldown_key)
async def delete_context(
    interaction: discord.Interaction, message: discord.Message
) -> None:
    """Delete a single message from the right-click menu."""
    bot = cast(Lucent, interaction.client)
    await interaction.response.defer()
    try:
        await message.delete()
    except discord.HTTPException as exc:
        await interaction.followup.send(
            view=red_view(description=f"{bot.no} Could not delete that message: {exc}"),
        )
        return
    await interaction.followup.send(
        view=green_view(description=f"{bot.yes} Message deleted.")
    )


@discord.app_commands.context_menu(name="Warn Author")
@discord.app_commands.guild_only()
@discord.app_commands.default_permissions(manage_messages=True)
@discord.app_commands.checks.has_permissions(manage_messages=True)
@discord.app_commands.checks.cooldown(1, 5, key=_context_cooldown_key)
async def warn_author_context(
    interaction: discord.Interaction, message: discord.Message
) -> None:
    """Warn the author of a message from the right-click menu."""
    cog = _mod_cog(interaction)
    member = message.author
    if not isinstance(member, discord.Member):
        bot = cast(Lucent, interaction.client)
        await interaction.response.send_message(
            view=red_view(description=f"{bot.no} The author is not a server member."),
        )
        return
    if await _reject_target(interaction, cog, member):
        return
    await interaction.response.send_modal(_ReasonModal(cog, member, "warn"))


_CONTEXT_MENUS = (
    ban_context,
    kick_context,
    warn_context,
    timeout_context,
    view_cases_context,
    delete_context,
    warn_author_context,
)


async def setup(bot: Lucent) -> None:
    await bot.add_cog(Mod(bot))
    for command in _CONTEXT_MENUS:
        command_type = command.type
        existing = bot.tree.get_command(command.name, type=command_type)
        if existing is not None:
            bot.tree.remove_command(command.name, type=command_type)
        bot.tree.add_command(command)
