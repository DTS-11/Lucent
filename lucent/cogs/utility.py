"""General-purpose utility and informational commands.

Keeps standalone server, user, and bot utility commands (``/status``,
``@Lucent timezone``, ``@Lucent premium``, ``@Lucent invite``) separate from
the interactive ``/help`` browser.
"""

from __future__ import annotations

import asyncio
import datetime
import time
import urllib.parse
from io import BytesIO
from typing import Any, Optional, Union
from zoneinfo import ZoneInfo, available_timezones

import aiohttp
import discord
from colorthief import ColorThief
from discord import app_commands, ui
from discord.ext import commands
from discord.ext.commands import Context
from PIL import Image

from core.bot import Lucent
from core.cog import Cog
from core.entitlements import Limit, Tier, limit_for_tier, plan
from utils.config import (
    ADMIN_INVITE,
    REG_INVITE,
    REPO_LINK,
    SUPPORT_SERVER,
    UPGRADE_URL,
)
from utils.container import (
    GOLD_COLOR,
    container_view,
    green_view,
    make_container,
    normal_view,
    orange_view,
    red_view,
)

_TZ_NAMES: list[str] | None = None
_MAX_AVATAR_BYTES = 2 * 1024 * 1024
_MAX_AVATAR_DIMENSION = 4096
_MAX_AVATAR_PIXELS = 16_777_216
_ALLOWED_AVATAR_FORMATS = frozenset({"PNG", "JPEG", "WEBP", "GIF"})


def _extract_dominant_color(data: bytes) -> tuple[int, int, int] | None:
    """Validate, downscale, and extract dominant RGB color off the event loop."""
    if not data or len(data) > _MAX_AVATAR_BYTES:
        return None
    previous_max_pixels = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = _MAX_AVATAR_PIXELS
    try:
        with Image.open(BytesIO(data)) as img:
            if img.format not in _ALLOWED_AVATAR_FORMATS:
                return None
            width, height = img.size
            if (
                width <= 0
                or height <= 0
                or width > _MAX_AVATAR_DIMENSION
                or height > _MAX_AVATAR_DIMENSION
                or width * height > _MAX_AVATAR_PIXELS
            ):
                return None
            resized = img.convert("RGBA")
            resized.thumbnail((128, 128))
            buf = BytesIO()
            resized.save(buf, format="PNG")
            buf.seek(0)
        return ColorThief(buf).get_color(quality=1)
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    finally:
        Image.MAX_IMAGE_PIXELS = previous_max_pixels

_LIMIT_LABELS: dict[Limit, str] = {
    Limit.WORKFLOWS_ACTIVE: "active workflows",
    Limit.WORKFLOWS_ACTIONS: "actions/workflow",
    Limit.TAGS_MAX: "tags",
    Limit.ROLEMENUS_MAX: "role menus",
    Limit.AUTOMOD_MODULES: "automod modules",
    Limit.AUTOMOD_THRESHOLDS: "warn thresholds",
}
_PLAN_HIGHLIGHTS: dict[Tier, str] = {
    Tier.FREE: "Core moderation, tickets and basic workflows.",
    Tier.PLUS: "Automation, advanced configuration and unlimited warn thresholds.",
    Tier.PRO: "Full toolkit: advanced workflows, protection and analytics.",
}
_PREMIUM_HELP = "Show this server's tier, billing status and usage."


def _timezone_names() -> list[str]:
    global _TZ_NAMES
    if _TZ_NAMES is None:
        _TZ_NAMES = sorted(available_timezones())
    return _TZ_NAMES


def format_date(dt: Union[datetime.datetime, None]) -> str:
    if dt is None:
        return "N/A"
    return f"<t:{int(dt.timestamp())}>"


def _plan_price(tier: Tier) -> str:
    """Return the retail price for a tier from the central plan metadata."""
    price = plan(tier).price_usd
    return "$0" if price == 0 else f"${price}/month"


def _limit_text(limit: Limit, tier: Tier) -> str:
    value = limit_for_tier(limit, tier)
    return "Unlimited" if value is None else str(value)


def _limits_overview(tier: Tier) -> str:
    parts: list[str] = []
    for limit, label in _LIMIT_LABELS.items():
        value = limit_for_tier(limit, tier)
        if value == 1 and label.endswith("s"):
            label = label[:-1]
        parts.append(f"{_limit_text(limit, tier)} {label}")
    return " \u00b7 ".join(parts)


def _plan_comparison() -> str:
    return "\n".join(
        f"**{plan(tier).name}** ({_plan_price(tier)}) \u2014 {plan(tier).tagline}\n"
        f"`{_limits_overview(tier)}`"
        for tier in Tier
    )


def _row_value(row: Any, key: str) -> Any:
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return None


def _row_int(row: Any, key: str) -> int:
    """Read a nonnegative count from a mapping-like database row."""
    try:
        return max(0, int(_row_value(row, key) or 0))
    except (TypeError, ValueError):
        return 0


def _row_datetime(value: Any) -> datetime.datetime | None:
    if not isinstance(value, datetime.datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=datetime.timezone.utc)
    return value


def _relative_timestamp(value: Any) -> str | None:
    parsed = _row_datetime(value)
    return f"<t:{int(parsed.timestamp())}:R>" if parsed is not None else None


class Utility(Cog, emoji=1268855253768339476):
    """Bot status, timezone, billing, invites, and general utility commands."""

    def __init__(self, bot: Lucent) -> None:
        self.bot: Lucent = bot

    def _uptime(self) -> str:
        now = datetime.datetime.now(datetime.timezone.utc)
        delta = now - self.bot.uptime
        hours, remainder = divmod(int(delta.total_seconds()), 3600)
        minutes, seconds = divmod(remainder, 60)
        days, hours = divmod(hours, 24)
        if days:
            return f"{days}d {hours}h {minutes}m {seconds}s"
        return f"{hours}h {minutes}m {seconds}s"

    async def _tier(self, guild_id: int) -> Tier:
        service = getattr(self.bot, "entitlements", None)
        if service is not None:
            return await service.tier_for(guild_id)
        return Tier.FREE

    @commands.hybrid_command(
        name="status", aliases=["stats"], help="Show bot health and uptime."
    )
    async def status(self, ctx: Context) -> None:
        """Show bot health, uptime and server counts."""
        start = time.perf_counter()
        message = await ctx.send(view=normal_view(description="Gathering status..."))
        bot_ping = (time.perf_counter() - start) * 1000.0

        guilds = len(self.bot.guilds)
        members = sum(g.member_count or 0 for g in self.bot.guilds)
        view = normal_view(
            title="Bot Status",
            fields=[
                ("Uptime", f"`{self._uptime()}`"),
                (
                    "Latency",
                    f"API: `{round(self.bot.latency * 1000)} ms`\nBot: `{bot_ping:.0f} ms`",
                ),
                ("Guilds", f"`{guilds}`"),
                ("Members", f"`{members:,}`"),
                ("Commands", f"`{len(list(self.bot.walk_commands()))}`"),
                ("Workflows", "`@Lucent workflow list`"),
            ],
            timestamp=True,
        )
        await message.edit(view=view)

    @commands.hybrid_command(
        name="timezone",
        aliases=["tz", "time"],
        help="Show the current time in a timezone, or set your own IANA timezone.",
        with_app_command=False,
    )
    async def timezone(
        self,
        ctx: Context,
        timezone: str | None = None,
        member: discord.Member | discord.User | None = None,
    ) -> None:
        """Show a member's timezone, or set your own for scheduled workflows."""
        if timezone is not None:
            try:
                ZoneInfo(timezone)
            except (ValueError, KeyError):
                await ctx.send(
                    view=red_view(
                        description=(
                            f"{self.bot.no} `{timezone}` is not a valid IANA timezone. "
                            "See https://en.wikipedia.org/wiki/List_of_tz_database_time_zones"
                        )
                    )
                )
                return
            if self.bot.db is not None:
                await self.bot.db.execute(
                    "INSERT INTO user_preferences (user_id, timezone) VALUES ($1, $2) "
                    "ON CONFLICT (user_id) DO UPDATE SET timezone=$2, updated_at=NOW()",
                    ctx.author.id,
                    timezone,
                )
            await ctx.send(
                view=green_view(
                    description=f"{self.bot.yes} Timezone set to `{timezone}`."
                )
            )
            return

        member = member or ctx.author
        tz_name = None
        if self.bot.db is not None:
            tz_name = await self.bot.db.fetchval(
                "SELECT timezone FROM user_preferences WHERE user_id=$1", member.id
            )
        if not tz_name:
            await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} No timezone set for {member.mention}. "
                    "Use `@Lucent timezone Europe/London`."
                )
            )
            return
        try:
            now = datetime.datetime.now(ZoneInfo(tz_name))
        except (ValueError, KeyError):
            await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} `{tz_name}` is not a valid timezone."
                )
            )
            return
        await ctx.send(
            view=normal_view(
                description=(
                    f"\N{TIMER CLOCK} {member.mention}'s timezone is `{tz_name}`.\n"
                    f"Current time: `{now.strftime('%d-%m-%Y %H:%M:%S %Z')}`"
                )
            )
        )

    async def timezone_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        names = _timezone_names()
        current = current.casefold()
        matches = [n for n in names if current in n.casefold()][:25]
        return [app_commands.Choice(name=n, value=n) for n in matches]

    @commands.hybrid_command(
        name="premium",
        help=_PREMIUM_HELP,
        with_app_command=False,
    )
    async def premium(self, ctx: Context) -> None:
        """Show the server's tier, billing status, usage and plan comparison."""
        if ctx.guild is None:
            await ctx.send(
                view=orange_view(
                    description=f"{self.bot.no} Plans and billing are server-only."
                )
            )
            return

        tier = await self._tier(ctx.guild.id)
        details = plan(tier)
        next_tier = tier.next
        paid = tier >= Tier.PLUS
        row = None
        usage = None
        if self.bot.db is not None:
            row = await self.bot.db.fetchrow(
                "SELECT tier, status, current_period_end, cancel_at_period_end "
                "FROM subscriptions WHERE guild_id=$1",
                ctx.guild.id,
            )
            try:
                usage = await self.bot.db.fetchrow(
                    "SELECT "
                    "(SELECT COUNT(*) FROM workflows "
                    " WHERE guild_id=$1 AND enabled=TRUE) AS workflows_active, "
                    "(SELECT COALESCE(MAX(jsonb_array_length(actions)), 0) "
                    " FROM workflows WHERE guild_id=$1 AND enabled=TRUE) AS max_actions, "
                    "(SELECT COUNT(*) FROM tags WHERE guild_id=$1) AS tags, "
                    "(SELECT COUNT(*) FROM role_menus WHERE guild_id=$1) AS role_menus, "
                    "(SELECT COALESCE(jsonb_array_length(automod->'thresholds'), 0) "
                    " FROM automation_config WHERE guild_id=$1) AS thresholds",
                    ctx.guild.id,
                )
            except Exception:
                # Usage counts are informational; entitlements come from the service.
                usage = None

        status = str(_row_value(row, "status") or "none")
        raw_cancel = _row_value(row, "cancel_at_period_end")
        cancelling = raw_cancel is True or str(raw_cancel).casefold() in {
            "true",
            "t",
            "1",
            "yes",
        }
        period = _row_datetime(_row_value(row, "current_period_end"))
        period_text = _relative_timestamp(period)
        ended = period is not None and period <= datetime.datetime.now(
            datetime.timezone.utc
        )
        billing = [f"**Status:** `{status}`"]
        if status.casefold() in {"cancelled", "canceled"} or cancelling:
            if paid and period_text is not None and not ended:
                billing.append(
                    "**Cancellation:** scheduled. "
                    f"{details.name} access stays active until the end of the "
                    f"current period ({period_text})."
                )
            elif ended and period_text is not None:
                billing.append(
                    f"**Cancellation:** took effect at period end ({period_text}); "
                    "Free plan applies."
                )
            else:
                billing.append("**Cancellation:** scheduled; no period end is on file.")
        elif ended and period_text is not None:
            billing.append(f"**Period:** ended {period_text}; Free plan applies.")
        elif period_text is not None:
            billing.append(f"**Renews:** {period_text}")
        else:
            billing.append("**Renewal:** no billing period on file.")
        if row is None:
            billing.append("No subscription record \u2014 the Free plan applies.")

        usage_rows: list[tuple[str, int, Limit]] = [
            (
                "Active workflows",
                _row_int(usage, "workflows_active"),
                Limit.WORKFLOWS_ACTIVE,
            ),
            (
                "Actions per workflow (highest configured)",
                _row_int(usage, "max_actions"),
                Limit.WORKFLOWS_ACTIONS,
            ),
            ("Tags", _row_int(usage, "tags"), Limit.TAGS_MAX),
            ("Role menus", _row_int(usage, "role_menus"), Limit.ROLEMENUS_MAX),
            (
                "Warn thresholds",
                _row_int(usage, "thresholds"),
                Limit.AUTOMOD_THRESHOLDS,
            ),
        ]

        comparison = _plan_comparison()
        if next_tier is None and UPGRADE_URL:
            comparison += f"\n[Compare plans]({UPGRADE_URL})"

        container = make_container(
            title="Plans & Entitlement",
            description=(
                f"**Current tier:** {details.name} ({_plan_price(tier)})\n"
                f"{details.tagline} {_PLAN_HIGHLIGHTS[tier]}"
            ),
            color=GOLD_COLOR if paid else None,
            fields=[
                ("Billing", "\n".join(billing)),
                (
                    "Usage & limits",
                    "\n".join(
                        f"**{label}:** `{used}` / {_limit_text(limit, tier)}"
                        for label, used, limit in usage_rows
                    ),
                ),
                ("Plan comparison", comparison),
            ],
            thumbnail_url=self.bot.user.display_avatar.url if self.bot.user else None,
            footer="Cancelled paid plans keep their entitlement until current_period_end.",
            timestamp=True,
        )

        if next_tier is not None and UPGRADE_URL:
            row_ui = ui.ActionRow(
                ui.Button(
                    label=f"Upgrade to {plan(next_tier).name}",
                    emoji="\N{SPARKLES}",
                    url=UPGRADE_URL,
                )
            )
            await ctx.send(view=container_view(container, row_ui, timeout=None))
        else:
            await ctx.send(view=container_view(container, timeout=None))

    @commands.hybrid_command(
        name="invite", help="Add Lucent to a server.", with_app_command=False
    )
    async def invite(self, ctx: Context) -> None:
        """Single onboarding panel for invites, support and source."""
        buttons: list[ui.Button] = []
        if REG_INVITE:
            buttons.append(
                ui.Button(label="Invite", emoji="\N{LINK SYMBOL}", url=REG_INVITE)
            )
        if ADMIN_INVITE:
            buttons.append(
                ui.Button(label="Invite (Admin)", emoji="\N{GEAR}", url=ADMIN_INVITE)
            )
        if SUPPORT_SERVER:
            buttons.append(
                ui.Button(
                    label="Support Server",
                    emoji="\N{SPEECH BALLOON}",
                    url=SUPPORT_SERVER,
                )
            )

        description = (
            "Add Lucent to your server and automate your moderation workflows."
        )
        if REG_INVITE:
            description += f"\n\n**[Invite]({REG_INVITE})**"
        if ADMIN_INVITE:
            description += f"\n**[Invite with admin permissions]({ADMIN_INVITE})**"
        if SUPPORT_SERVER:
            description += f"\n**[Support Server]({SUPPORT_SERVER})**"
        description += f"\n**[Source]({REPO_LINK})**"

        container = make_container(title="About Lucent", description=description)
        items: list[ui.Item] = [container]
        if buttons:
            items.append(ui.ActionRow(*buttons))
        await ctx.send(view=container_view(*items, timeout=None))

    @commands.hybrid_command(
        name="userinfo", help="Show information about a user.", with_app_command=False
    )
    @commands.guild_only()
    async def userinfo(
        self, ctx: Context, member: Optional[Union[discord.Member, discord.User]] = None
    ):
        """Shows info about a user or yourself"""
        member = member or ctx.author
        avatar_url = str(member.display_avatar.with_size(128).url)
        color_int = self.bot.color
        session = getattr(self.bot, "session", None)
        if session is not None:
            try:
                parsed = urllib.parse.urlparse(avatar_url)
                if parsed.scheme == "https" and parsed.hostname in {
                    "cdn.discordapp.com",
                    "media.discordapp.net",
                }:
                    async with session.get(
                        avatar_url, timeout=aiohttp.ClientTimeout(total=5)
                    ) as response:
                        content_type = (
                            response.headers.get("Content-Type", "")
                            .split(";")[0]
                            .strip()
                            .lower()
                        )
                        if response.status == 200 and content_type in {
                            "image/png",
                            "image/jpeg",
                            "image/webp",
                            "image/gif",
                        }:
                            chunks = bytearray()
                            async for chunk in response.content.iter_chunked(65536):
                                chunks.extend(chunk)
                                if len(chunks) > _MAX_AVATAR_BYTES:
                                    raise ValueError("Avatar image exceeds size limit")
                            dominant_color = await asyncio.to_thread(
                                _extract_dominant_color, bytes(chunks)
                            )
                            if dominant_color is not None:
                                color_int = (
                                    (dominant_color[0] << 16)
                                    | (dominant_color[1] << 8)
                                    | dominant_color[2]
                                )
            except Exception:
                pass

        user_badges_flags = {
            "hypesquad_bravery": "<:bravery:876078067548835850>",
            "hypesquad_balance": "<:balance:876078067297173534>",
            "hypesquad_brilliance": "<:brilliance:876078066848366662>",
            "hypesquad": "<:hypesquad:1268857976655974413>",
            "partner": "<:partner:1268852831851642880>",
            "verified_bot_developer": "<:developer:1268856867585658981>",
            "active_developer": "<:activedev:1268867341886947462>",
            "bug_hunter_lvl_1": "<:bug_hunter_lvl1:876079074693480508> ",
            "bug_hunter_lvl_2": "<:bug_hunter_lvl2:876079074647371796>",
            "early_supporter": "<:earlysupporter:1268857611285958667>",
            "staff": "<:squaredstaff:1268863165542961172>",
            "discord_certified_moderator": "<:certified_mod_badge:1268876753883889706>",
        }
        misc_flags_descriptions = {
            "team_user": "Application Team User",
            "system": "System User",
            "verified_bot": "Verified Bot",
            "bot_http_interactions": "HTTP Interactions Bot",
        }

        set_flags = {flag for flag, value in member.public_flags if value}
        subset_flags = set_flags & user_badges_flags.keys()
        badges = [user_badges_flags[flag] for flag in subset_flags]

        description = f"""
<:newmember:1268853457855709255> **Username:** {member.display_name} `[{member}]`
<:id:1268872547915792487> **ID:** {member.id}
<:timer:1268872526549745736> **Created:** {format_date(member.created_at)}
{f"<:image:1268878284775755841> **[User Icon]({member.avatar.url})**" if member.avatar else ""}
        """.strip()

        fields: list[tuple[str, str]] = []
        if isinstance(member, discord.Member):
            uroles = [role.mention for role in member.roles if not role.is_default()]
            uroles.reverse()

            if len(uroles) > 15:
                uroles = [f"{', '.join(uroles[:10])} (+{len(member.roles) - 11})"]

            user_roles = (
                (" **({} Total)**").format(len(member.roles) - 1)
                if uroles != []
                else ("No roles")
            )

            fields.append(("Joined", format_date(member.joined_at)))
            fields.append(("Roles", ", ".join(uroles) + user_roles))
            fields.append(
                (
                    "Member Bot",
                    f"{self.bot.yes} Yes" if member.bot else f"{self.bot.no} No",
                )
            )

            if ctx.guild is not None:
                if ctx.guild.owner_id == member.id:
                    badges.append("<:owner:1268852819448823839>")

                elif (
                    isinstance(member, discord.Member)
                    and member.premium_since is not None
                ):
                    fields.append(("Boosted", format_date(member.premium_since)))
                    badges.append("<:booster:1268853959863570463>")

            if badges:
                fields.append(("Badges", " ".join(badges)))

        await ctx.send(
            view=normal_view(
                title="User Information",
                description=description,
                color=color_int,
                fields=fields,
                thumbnail_url=avatar_url,
                footer=f"Requested by {ctx.author}",
                timestamp=True,
            )
        )

    @commands.hybrid_command(
        name="serverinfo",
        help="Show information about this server.",
        with_app_command=False,
    )
    @commands.guild_only()
    async def serverinfo(self, ctx: Context):
        """Shows various info about the server."""

        def formatted_date(date):
            if date is None:
                return "N/A"
            return f"{date:%m-%d-%Y | %H:%M} UTC"

        if ctx.guild is not None:
            features = [f.lower().title().replace("_", " ") for f in ctx.guild.features]
            all_features = f"{self.bot.yes} " + f"\n{self.bot.yes} ".join(features)

            boost_level = (
                f"Level {ctx.guild.premium_tier}"
                if ctx.guild.premium_tier
                else "No Level"
            )
            boosts = f"<:booster:1268853959863570463> {ctx.guild.premium_subscription_count} Boosts ({boost_level})"

            description = ""
            if ctx.guild.owner is not None:
                description = f"""
<:owner:1268852819448823839> **Owner:** {ctx.guild.owner.mention} `[{ctx.guild.owner}]`
<:description:1268877993862893618> **Description:** {ctx.guild.description if ctx.guild.description else "N/A"}
<:id:1268872547915792487> **ID:** {ctx.guild.id}
{f"<:image:1268878284775755841> **[Guild Icon]({ctx.guild.icon.url})**" if ctx.guild.icon else ""}
                """.strip()

            fields = [
                (
                    "Members",
                    f"<:member:1268853618887622717> Total: {ctx.guild.member_count}\n"
                    f"<:members:1268853443968106547> Humans: {len([m for m in ctx.guild.members if not m.bot])}\n"
                    f"<:bot:1268861825068564520> Bots: {sum(member.bot for member in ctx.guild.members)}",
                ),
                (
                    "Channels",
                    f"<:textchannel:1268867364183605248> Text: {len(ctx.guild.text_channels)}\n"
                    f"<:voicechannel:1268867352972234834> Voice: {len(ctx.guild.voice_channels)}\n"
                    f"<:file:1268857634790838272> Categories: {len(ctx.guild.categories)}",
                ),
                ("<:member:1268853618887622717> Role Count", str(len(ctx.guild.roles))),
                (
                    "<:emoji:1268867324195246133> Emoji Count",
                    str(len(ctx.guild.emojis)),
                ),
                (
                    "<:verified:985139472813412362> Verification level",
                    str(ctx.guild.verification_level).capitalize(),
                ),
                (
                    "<:sparkle:1268870549879259210> Server Features",
                    f"{boosts}\n" + all_features
                    if boosts and features
                    else f"{self.bot.no} None",
                ),
            ]

            await ctx.send(
                view=normal_view(
                    title=ctx.guild.name,
                    description=description or None,
                    fields=fields,
                    thumbnail_url=(
                        ctx.guild.icon.url
                        if ctx.guild.icon
                        else "https://logos-world.net/wp-content/uploads/2020/12/Discord-Logo.png"
                    ),
                    footer=f"Created at: {formatted_date(ctx.guild.created_at)}",
                )
            )


async def setup(bot: Lucent) -> None:
    """Register the utility cog on startup."""
    await bot.add_cog(Utility(bot))
