"""Safety event hooks.

Detection logic lives here; persistence, thresholds and scheduled work are
delegated to services. Every alert is dispatched as the custom ``safety_alert``
event with a structured payload for the workflow runner.
"""

from __future__ import annotations

import datetime
import inspect
import logging
import re
import time
import unicodedata
from collections import defaultdict
from difflib import SequenceMatcher
from typing import Any

import discord
import emojis

from core.bot import Lucent
from core.cog import Cog
from core.entitlements import Limit, Tier, limit_for_tier
from services import get_logs, get_moderation, get_protection, get_scheduler
from services.protection import (
    ALL_MODULES,
    CONTENT_MODULES,
    DEFAULT_ANTIALT,
    DEFAULT_THRESHOLD_SETTINGS,
    PRO_ACTIONS,
    ProtectionService,
    module_defaults,
)
from utils.bad_words import BANNED_WORDS
from utils.container import make_container, orange_container, red_container, red_view

logger = logging.getLogger("bot.safety")
_MAX_INVITE_CHECKS_PER_MESSAGE = 5
_INVITE_CACHE_TTL_SECONDS = 300.0
_BUCKET_PRUNE_THRESHOLD = 2000


def _datetime_to_unix(t: datetime.datetime) -> int:
    if t.tzinfo is None:
        t = t.replace(tzinfo=datetime.timezone.utc)
    return int(t.timestamp())


SCAM_PATTERNS = re.compile(
    r"(discord[\-\.]gift|nitro[\-\.]free|free[\-\.]nitro|"
    r"discord[\-\.]com[\-\.]gift|steamcommunity\.ru|"
    r"discordapp\.io|discord[\-\.]giveaway)",
    re.IGNORECASE,
)
INVITE_REGEX = re.compile(
    r"(?:https?://)?(?:www\.)?(?:discord\.(?:gg|io|me)|discord(?:app)?\.com/invite)/([A-Za-z0-9-]+)",
    re.IGNORECASE,
)
CUSTOM_EMOJI_REGEX = re.compile(r"<a?:[^:]+:\d+>")


def _matches_banned_word(text: str, word: str) -> bool:
    needle = word.strip().lower()
    if not needle:
        return False
    if needle.isascii() and re.fullmatch(r"[a-z0-9_ ]+", needle):
        return bool(re.search(rf"(?<![a-z0-9_]){re.escape(needle)}(?![a-z0-9_])", text))
    return needle in text


def _has_zalgo(text: str, min_run: int = 4) -> bool:
    run = 0
    for ch in text:
        if unicodedata.category(ch) == "Mn":
            run += 1
            if run >= min_run:
                return True
        else:
            run = 0
    return False


def _has_mod_perms(m: discord.Message) -> bool:
    if not isinstance(m.author, discord.Member):
        return False
    p = m.author.guild_permissions
    return bool(
        p.kick_members
        or p.ban_members
        or p.manage_guild
        or p.administrator
        or m.author == m.guild.owner  # type: ignore
    )


def _account_age_days(member: discord.Member) -> float:
    return (
        datetime.datetime.now(datetime.timezone.utc) - member.created_at
    ).total_seconds() / 86400


def _setting(module: str, settings: dict[str, Any], key: str) -> Any:
    """Read a detector setting, falling back to the service-level default."""

    value = settings.get(key)
    return value if value is not None else module_defaults(module).get(key)


async def _resolve_log_channel(
    bot: Lucent, logs: Any, guild_id: int, module: str
) -> discord.TextChannel | None:
    """Resolve the guild log channel when ``module`` (or ``all``) is enabled."""
    is_enabled = getattr(logs, "is_enabled", None)
    if callable(is_enabled):
        enabled_res = is_enabled(guild_id, module)
        if inspect.isawaitable(enabled_res) and not await enabled_res:
            return None
    else:
        get_modules = getattr(logs, "get_modules", None)
        if callable(get_modules):
            modules_res = get_modules(guild_id)
            if inspect.isawaitable(modules_res):
                modules = {item.lower() for item in await modules_res}
                if "all" not in modules and module.lower() not in modules:
                    return None

    channel_id = await logs.get_channel_id(guild_id)
    if not channel_id:
        return None
    guild = bot.get_guild(guild_id)
    if not guild:
        return None
    try:
        channel = guild.get_channel(channel_id) or await guild.fetch_channel(channel_id)
    except (discord.Forbidden, discord.HTTPException, discord.NotFound):
        return None
    return channel if isinstance(channel, discord.TextChannel) else None


class AntiAltsConfig(Cog):
    """Anti-Alt enforcement listener."""

    def __init__(self, bot: Lucent):
        self.bot = bot
        self.protection: ProtectionService = get_protection(bot)
        self.logs = get_logs(bot)
        self.moderation = get_moderation(bot)
        self.scheduler = get_scheduler(bot)
        self.scheduler.start()

    async def cog_unload(self) -> None:
        """Cancel the in-memory loop; pending rows remain for reconciliation."""

        self.scheduler.stop()

    def clear_config_cache(self, guild_id: int | None = None) -> None:
        self.protection.invalidate(guild_id)
        self.logs.invalidate(guild_id)

    async def _get_logs_channel(self, guild_id: int) -> discord.TextChannel | None:
        return await _resolve_log_channel(self.bot, self.logs, guild_id, "antialt")

    async def _is_enabled(self, guild_id: int) -> bool:
        return await self.protection.antialt_enabled(guild_id)

    async def _get_config(self, guild_id: int) -> dict[str, Any]:
        return await self.protection.antialt(guild_id)

    async def _alert(self, guild: discord.Guild, payload: dict[str, Any]) -> None:
        self.bot.dispatch("safety_alert", guild, payload)

    @Cog.listener(name="on_member_join")
    async def antialt_member_join(self, member: discord.Member) -> None:
        if member.bot or not await self._is_enabled(member.guild.id):
            return

        config = await self._get_config(member.guild.id)
        level = int(config.get("level") or DEFAULT_ANTIALT["level"])

        # Check Level 2 rejoin escalation first in a single ordered handler
        # so a first-time join can never race into both a kick and a ban.
        if level == 2:
            recent_kick = await self.moderation.recent_antialt_kick(
                member.guild.id, member.id, hours=24
            )
            if recent_kick:
                me = member.guild.me
                if me is not None and me.guild_permissions.ban_members:
                    try:
                        await member.ban(
                            reason="Lucent Anti-Alt: Rejoined after Level 2 kick",
                            delete_message_days=0,
                        )
                    except discord.HTTPException:
                        return
                    await self.moderation.record_antialt(
                        member.guild.id,
                        member.id,
                        getattr(self.bot.user, "id", 0),
                        reason="Rejoined within 24 hours of an Anti-Alt kick",
                        metadata={
                            "action": "ban",
                            "level": 2,
                            "rejoin_ban": True,
                            "previous_case_id": str(recent_kick["case_id"]),
                        },
                    )
                    self.bot.dispatch(
                        "moderation_event",
                        member.guild,
                        {
                            "action_type": "antialt",
                            "source": "antialt",
                            "user_id": member.id,
                            "action": "ban",
                        },
                    )
                    await self._alert(
                        member.guild,
                        {
                            "source": "antialt",
                            "module": "rejoin_ban",
                            "user_id": member.id,
                            "action": "ban",
                            "level": 2,
                        },
                    )
                    logs_channel = await self._get_logs_channel(member.guild.id)
                    if logs_channel:
                        c = red_container(
                            title="<:ban:1268874381648465920>  Rejoin Ban — Anti-Alt",
                            description=(
                                f"{member.mention} was previously **kicked** by Anti-Alt and attempted to rejoin.\n"
                                f"They have been **permanently banned**."
                            ),
                            header=f"-# {member}",
                            footer=f"User ID: {member.id}",
                            timestamp=True,
                        )
                        await self.bot.send_log(logs_channel, container=c)
                return

        age_days = _account_age_days(member)
        min_age = int(config.get("min_age") or DEFAULT_ANTIALT["min_age"])
        if age_days >= min_age:
            return

        role_id = config.get("restricted_role")
        logs_channel = await self._get_logs_channel(member.guild.id)
        restricted_role = member.guild.get_role(int(role_id)) if role_id else None

        account_created_unix = _datetime_to_unix(member.created_at)
        base_desc = (
            f"{member.mention} — {discord.utils.escape_markdown(str(member))}\n\n"
            f"**Account Created:** <t:{account_created_unix}:F> "
            f"(<t:{account_created_unix}:R>)\n"
            f"**Account Age:** `{age_days:.1f}` days  (minimum: `{min_age}` days)\n"
            f"**Protection Level:** `{level}`"
        )

        action_label = "Unknown"
        outcome = "failed"
        me = member.guild.me
        try:
            if level == 1:
                if restricted_role:
                    await member.add_roles(
                        restricted_role, reason="Lucent Anti-Alt: Account too new"
                    )
                    action_label = f"RESTRICTED (role: {restricted_role.name})"
                    outcome = "restrict"
                else:
                    until = discord.utils.utcnow() + datetime.timedelta(hours=24)
                    await member.timeout(
                        until,
                        reason="Lucent Anti-Alt: Account too new — no restricted role set",
                    )
                    action_label = "TIMED OUT 24h (no restricted role configured)"
                    outcome = "timeout"
            elif level == 2:
                if me is not None and me.guild_permissions.kick_members:
                    await member.kick(reason="Lucent Anti-Alt: Account too new")
                    action_label = "KICKED"
                    outcome = "kick"
            elif level >= 3:
                if me is not None and me.guild_permissions.ban_members:
                    await member.ban(
                        reason="Lucent Anti-Alt: Account too new", delete_message_days=0
                    )
                    action_label = "BANNED"
                    outcome = "ban"
        except discord.HTTPException as exc:
            action_label = f"FAILED ({exc})"

        if outcome != "failed":
            await self.moderation.record_antialt(
                member.guild.id,
                member.id,
                getattr(self.bot.user, "id", 0),
                reason=f"Account age {age_days:.1f}d is below the {min_age}d minimum",
                metadata={
                    "action": outcome,
                    "level": level,
                    "account_age_days": round(age_days, 2),
                    "min_age_days": min_age,
                },
            )
            self.bot.dispatch(
                "moderation_event",
                member.guild,
                {
                    "action_type": "antialt",
                    "source": "antialt",
                    "user_id": member.id,
                    "action": outcome,
                },
            )

        await self._alert(
            member.guild,
            {
                "source": "antialt",
                "module": "account_age",
                "user_id": member.id,
                "action": outcome,
                "level": level,
                "account_age_days": round(age_days, 2),
            },
        )
        if logs_channel:
            c = orange_container(
                title="<:raidreport:1268857575919714376>  Alt Account Detected",
                description=base_desc,
                header=f"-# {member}",
                fields=[("Action Taken", f"`{action_label}`")],
                footer=f"User ID: {member.id}",
                timestamp=True,
            )
            await self.bot.send_log(logs_channel, container=c)


class AutoModConfig(Cog):
    """AutoMod event listener and enforcement engine."""

    def __init__(self, bot: Lucent):
        self.bot = bot
        self._spam_buckets: dict[int, dict[int, list[float]]] = defaultdict(
            lambda: defaultdict(list)
        )
        self._join_buckets: dict[int, list[float]] = defaultdict(list)
        self._raid_locked: dict[int, float] = {}
        self._invite_cache: dict[str, tuple[int | None, float]] = {}
        self._staff_cache: dict[int, tuple[float, list[tuple[int, str, str]]]] = {}
        self.protection: ProtectionService = get_protection(bot)
        self.logs = get_logs(bot)
        self.moderation = get_moderation(bot)
        self.scheduler = get_scheduler(bot)
        self._mentions = bot.allowed_mentions
        self.scheduler.start()

    def clear_config_cache(self, guild_id: int | None = None) -> None:
        self.protection.invalidate(guild_id)
        self.logs.invalidate(guild_id)
        if guild_id is None:
            self._spam_buckets.clear()
            self._join_buckets.clear()
            self._raid_locked.clear()
            self._invite_cache.clear()
            self._staff_cache.clear()
        else:
            self._spam_buckets.pop(guild_id, None)
            self._join_buckets.pop(guild_id, None)
            self._raid_locked.pop(guild_id, None)
            self._staff_cache.pop(guild_id, None)

    @Cog.listener()
    async def on_member_update(
        self, before: discord.Member, after: discord.Member
    ) -> None:
        if before.display_name != after.display_name or before.roles != after.roles:
            self._staff_cache.pop(after.guild.id, None)

    @Cog.listener()
    async def on_guild_role_update(
        self, before: discord.Role, after: discord.Role
    ) -> None:
        if before.permissions != after.permissions:
            self._staff_cache.pop(after.guild.id, None)

    def _staff_names(self, guild: discord.Guild) -> list[tuple[int, str, str]]:
        now = time.monotonic()
        cached = self._staff_cache.get(guild.id)
        if cached is not None and cached[0] > now:
            return cached[1]
        seen: set[int] = set()
        staff: list[tuple[int, str, str]] = []
        owner_id = guild.owner_id
        for other in guild.members:
            if other.id in seen:
                continue
            if other.id != owner_id and not any(
                r.permissions.kick_members
                or r.permissions.ban_members
                or r.permissions.administrator
                or r.permissions.manage_guild
                for r in other.roles
            ):
                continue
            seen.add(other.id)
            staff.append((other.id, other.display_name.lower(), str(other)))
        self._staff_cache[guild.id] = (now + 30.0, staff)
        return staff

    async def cog_unload(self) -> None:
        self.scheduler.stop()

    async def _alert(self, guild: discord.Guild, payload: dict[str, Any]) -> None:
        self.bot.dispatch("safety_alert", guild, payload)

    # Compatibility wrappers: other cogs still call these by name.
    async def _get_logs_channel(self, guild_id: int) -> discord.TextChannel | None:
        return await _resolve_log_channel(self.bot, self.logs, guild_id, "automod")

    async def _is_enabled(self, guild_id: int) -> bool:
        return await self.protection.automod_enabled(guild_id)

    async def _get_config(self, guild_id: int) -> dict[str, Any]:
        return await self.protection.automod(guild_id)

    async def _get_thresholds(self, guild_id: int) -> list[dict[str, Any]]:
        return await self.protection.thresholds(guild_id)

    @staticmethod
    def _mod_enabled(cfg: dict[str, Any], module: str) -> bool:
        value = cfg.get(module, {})
        if isinstance(value, bool):
            return value
        if isinstance(value, dict):
            return bool(value.get("enabled", False))
        return False

    async def _module_allowed(self, guild_id: int, module: str) -> bool:
        """Ignore stale configuration for modules above the guild's plan."""

        return await self.protection.tier_for(
            guild_id
        ) >= self.protection.required_tier(module)

    @staticmethod
    def _mod_cfg(cfg: dict[str, Any], module: str) -> dict[str, Any]:
        value = cfg.get(module, {})
        return value if isinstance(value, dict) else {}

    async def _log(
        self,
        guild_id: int,
        *,
        title: str,
        description: str,
        color: discord.Color | int = 0xFAA61A,
        member: discord.Member | discord.User | None = None,
        fields: list[tuple[str, str, bool]] | None = None,
        warn_count: int | None = None,
    ) -> None:
        ch = await self._get_logs_channel(guild_id)
        if not ch:
            return

        log_fields: list[tuple[str, str]] = []
        header: str | None = None
        if member:
            header = f"-# {member}"
            if isinstance(member, discord.Member):
                age = _account_age_days(member)
                joined = (
                    (
                        datetime.datetime.now(datetime.timezone.utc) - member.joined_at
                    ).total_seconds()
                    / 86400
                    if member.joined_at
                    else 0
                )
                log_fields.append(
                    (
                        "Account",
                        f"Age: **{age:.0f}d**\nJoined: **{joined:.0f}d** ago\nID: `{member.id}`",
                    )
                )
        if warn_count is not None:
            log_fields.append(("Total Warns", f"`{warn_count}`"))
        for name, value, _inline in fields or []:
            log_fields.append((name, value))

        c = make_container(
            title=f"<:danger:1268855303768903733>  {title}",
            description=description,
            color=color,
            header=header,
            fields=log_fields or None,
            timestamp=True,
        )
        await self.bot.send_log(ch, container=c)

    async def check_warn_threshold(
        self, user_id: int, guild_id: int, *, warn_count: int | None = None
    ) -> None:
        """Execute the highest crossed warn threshold and record a case."""

        thresholds = await self._get_thresholds(guild_id)
        if not thresholds:
            return
        tier = await self.protection.tier_for(guild_id)
        threshold_cap = limit_for_tier(Limit.AUTOMOD_THRESHOLDS, tier)
        if threshold_cap is not None:
            thresholds = thresholds[:threshold_cap]
        decay_days = (
            await self.protection.warn_decay_days(guild_id) if tier >= Tier.PRO else 0
        )
        if warn_count is None:
            warn_count = await self.moderation.warn_count(
                guild_id,
                user_id,
                decay_days=decay_days,
            )

        action_cfg: dict[str, Any] | None = None
        for threshold in thresholds:
            action_name = str(threshold.get("action", "none"))
            if tier < Tier.PRO and action_name in PRO_ACTIONS:
                continue
            if warn_count >= int(threshold.get("warns", 0)):
                action_cfg = threshold
        if action_cfg is None:
            return

        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return
        member = guild.get_member(user_id)
        if member is None:
            return

        action = action_cfg.get("action", "none")
        warns_needed = int(action_cfg.get("warns", 0))
        duration_secs = int(
            action_cfg.get("duration") or DEFAULT_THRESHOLD_SETTINGS["duration"]
        )
        reason = f"AutoMod: {warns_needed} warn threshold — automatic {action}"
        action_type = "automod"
        duration: int | None = None
        executed = False
        metadata: dict[str, Any] = {
            "module": "warn_threshold",
            "threshold": warns_needed,
            "warn_count": warn_count,
        }

        me = guild.me
        if me is None:
            return
        try:
            if action == "timeout":
                if me.guild_permissions.moderate_members:
                    capped_secs = min(max(1, duration_secs), 28 * 86400)
                    until = discord.utils.utcnow() + datetime.timedelta(
                        seconds=capped_secs
                    )
                    await member.timeout(until, reason=reason)
                    action_type, duration, executed = "timeout", capped_secs, True
            elif action == "kick":
                if me.guild_permissions.kick_members:
                    await member.kick(reason=reason)
                    action_type, executed = "kick", True
            elif action == "ban":
                if me.guild_permissions.ban_members:
                    await member.ban(reason=reason, delete_message_days=0)
                    action_type, executed = "ban", True
            elif action == "tempban":
                unban_days = max(
                    1,
                    int(
                        action_cfg.get("unban_days")
                        or DEFAULT_THRESHOLD_SETTINGS["unban_days"]
                    ),
                )
                if me.guild_permissions.ban_members:
                    await member.ban(reason=reason, delete_message_days=0)
                    action_type, duration, executed = (
                        "autoban",
                        unban_days * 86400,
                        True,
                    )
                    await self.scheduler.schedule_unban(
                        guild_id,
                        user_id,
                        discord.utils.utcnow() + datetime.timedelta(days=unban_days),
                        reason="AutoMod: Temp-ban expired",
                        source="automod",
                    )
            elif action in ("role_add", "role_remove"):
                if me.guild_permissions.manage_roles:
                    role = guild.get_role(int(action_cfg.get("role_id") or 0))
                    if (
                        role is not None
                        and not role.is_default()
                        and not role.managed
                        and role < me.top_role
                    ):
                        if action == "role_add":
                            await member.add_roles(role, reason=reason)
                        else:
                            await member.remove_roles(role, reason=reason)
                        metadata["role_id"] = role.id
                        executed = True
        except discord.HTTPException:
            pass

        if not executed:
            return

        await self.moderation.record_automod(
            guild_id,
            user_id,
            getattr(self.bot.user, "id", 0),
            action_type=action_type,
            reason=reason,
            duration_seconds=duration,
            metadata=metadata,
        )
        await self._alert(
            guild,
            {
                "source": "automod",
                "module": "warn_threshold",
                "user_id": user_id,
                "action": action,
                "threshold": warns_needed,
            },
        )

        try:
            await member.send(
                view=red_view(
                    title=f"Action taken in {guild.name}",
                    description=(
                        f"You have reached **{warns_needed} warn(s)** and received an automatic "
                        f"**{action.replace('_', ' ').title()}**.\n\n"
                        f"**Reason:** {reason}"
                    ),
                    timestamp=True,
                )
            )
        except discord.HTTPException:
            pass

        human_action = action.replace("_", " ").title()
        await self._log(
            guild_id,
            title="Warn Threshold — Action Taken",
            description=(
                f"{member.mention} triggered the **{warns_needed}-warn threshold** "
                f"and received an automatic **{human_action}**."
            ),
            color=0xED4245,
            member=member,
            fields=[
                ("Action", human_action, True),
                ("Threshold", str(warns_needed), True),
                ("Total Warns", str(warn_count), True),
            ],
        )

    async def _evaluate_message(
        self, msg: discord.Message, *, content_only: bool = False
    ) -> None:
        if msg.author.bot or not msg.guild or _has_mod_perms(msg):
            return
        if not await self._is_enabled(msg.guild.id):
            return

        handlers: dict[str, Any] = {
            "banned_words": self._banned_words,
            "scam_links": self._scam_links,
            "all_caps": self._all_caps,
            "message_spam": self._message_spam,
            "invites": self._invites,
            "mass_mentions": self._mass_mentions,
            "emoji_spam": self._emoji_spam,
            "zalgo_text": self._zalgo_text,
            "newline_spam": self._newline_spam,
            "repeated_chars": self._repeated_chars,
        }
        for module, settings in await self.protection.detect_rules(
            msg.guild.id,
            msg.channel.id,
            can_read_message_content=bool(
                getattr(self.bot, "can_read_message_content", True)
            ),
        ):
            if content_only and module not in CONTENT_MODULES:
                continue
            handler = handlers.get(module)
            if handler is None:
                continue
            if module in CONTENT_MODULES and not getattr(msg, "content", ""):
                continue
            if not await self._module_allowed(msg.guild.id, module):
                continue
            try:
                triggered = await handler(msg, settings)
            except Exception:
                logger.exception(
                    "AutoMod module %s failed in guild %s", module, msg.guild.id
                )
                continue
            if triggered:
                await self._issue_automod_warn(msg, module)
                return

    @Cog.listener()
    async def on_message(self, msg: discord.Message) -> None:
        await self._evaluate_message(msg, content_only=False)

    @Cog.listener()
    async def on_message_edit(
        self, before: discord.Message, after: discord.Message
    ) -> None:
        if getattr(before, "content", None) == getattr(after, "content", None):
            return
        await self._evaluate_message(after, content_only=True)

    async def _issue_automod_warn(self, msg: discord.Message, module: str) -> None:
        """Create an automod case, log it and re-check warn thresholds."""

        if not msg.guild:
            return
        reason = f"AutoMod: {module.replace('_', ' ').title()}"
        await self.moderation.record_automod(
            msg.guild.id,
            msg.author.id,
            getattr(self.bot.user, "id", 0),
            reason=reason,
            metadata={"module": module, "channel_id": msg.channel.id},
        )
        tier = await self.protection.tier_for(msg.guild.id)
        decay_days = (
            await self.protection.warn_decay_days(msg.guild.id) if tier >= Tier.PRO else 0
        )
        warn_count = await self.moderation.warn_count(
            msg.guild.id,
            msg.author.id,
            decay_days=decay_days,
        )
        text = getattr(msg, "content", "") or ""
        preview = text[:300] + "…" if len(text) > 300 else text
        preview = discord.utils.escape_markdown(preview)
        alert_message = text
        await self._log(
            msg.guild.id,
            title="AutoMod Triggered",
            description=f"**Message:**\n{preview}",
            color=0xFAA61A,
            member=msg.author,  # type: ignore[arg-type]
            fields=[
                ("Module", f"`{module.replace('_', ' ').title()}`", True),
                ("Channel", msg.channel.mention, True),  # type: ignore[attr-defined]
                ("Warn Count", f"`{warn_count}`", True),
            ],
            warn_count=warn_count,
        )
        await self._alert(
            msg.guild,
            {
                "source": "automod",
                "module": module,
                "user_id": msg.author.id,
                "action": "warn",
                "channel_id": msg.channel.id,
                "message": alert_message,
            },
        )
        await self.check_warn_threshold(
            msg.author.id, msg.guild.id, warn_count=warn_count
        )

    async def _send(self, ch: Any, text: str) -> None:
        try:
            await ch.send(
                view=red_view(description=text),
                delete_after=5,
                allowed_mentions=self._mentions,
            )
        except discord.HTTPException:
            pass

    async def _delete(self, msg: discord.Message) -> None:
        try:
            await msg.delete()
        except discord.HTTPException:
            pass

    async def _banned_words(self, msg: discord.Message, cfg: dict[str, Any]) -> bool:
        content = msg.content.lower()
        custom_words = _setting("banned_words", cfg, "words") or []
        for word in (*BANNED_WORDS, *custom_words):
            if not isinstance(word, str) or not word.strip():
                continue
            if _matches_banned_word(content, word):
                await self._delete(msg)
                await self._send(
                    msg.channel, f"{msg.author.mention} Watch your language."
                )
                return True
        return False

    async def _scam_links(self, msg: discord.Message, cfg: dict[str, Any]) -> bool:
        if SCAM_PATTERNS.search(msg.content):
            await self._delete(msg)
            await self._send(
                msg.channel,
                f"{msg.author.mention} Scam/phishing links are not allowed.",
            )
            return True
        return False

    async def _all_caps(self, msg: discord.Message, cfg: dict[str, Any]) -> bool:
        threshold = int(_setting("all_caps", cfg, "threshold"))
        min_length = int(_setting("all_caps", cfg, "min_length"))
        content = msg.content
        if len(content) < min_length:
            return False
        alpha = sum(1 for c in content if c.isalpha())
        if not alpha:
            return False
        if (sum(1 for c in content if c.isupper()) / alpha) * 100 >= threshold:
            await self._delete(msg)
            await self._send(
                msg.channel, f"{msg.author.mention} Please don't use excessive caps."
            )
            return True
        return False

    async def _message_spam(self, msg: discord.Message, cfg: dict[str, Any]) -> bool:
        threshold = int(_setting("message_spam", cfg, "threshold"))
        window = int(_setting("message_spam", cfg, "window_seconds"))
        bucket = self._spam_buckets[msg.guild.id][msg.author.id]  # type: ignore[index]
        now = time.monotonic()
        bucket[:] = [t for t in bucket if now - t < window]
        bucket.append(now)
        if sum(len(u) for u in self._spam_buckets.values()) > _BUCKET_PRUNE_THRESHOLD:
            cutoff = now - max(window, 60)
            for gid in list(self._spam_buckets):
                users = self._spam_buckets[gid]
                for uid in list(users):
                    if not users[uid] or users[uid][-1] < cutoff:
                        users.pop(uid, None)
                if not users:
                    self._spam_buckets.pop(gid, None)
        if len(bucket) >= threshold:
            bucket.clear()

            def _check(m: discord.Message) -> bool:
                return m.author.id == msg.author.id

            try:
                if isinstance(
                    msg.channel,
                    (
                        discord.TextChannel,
                        discord.Thread,
                        discord.VoiceChannel,
                        discord.StageChannel,
                    ),
                ):
                    await msg.channel.purge(limit=threshold + 2, check=_check)
                    await self._send(
                        msg.channel, f"{msg.author.mention} Stop spamming."
                    )
            except discord.HTTPException:
                pass
            return True
        return False

    @staticmethod
    def _normalize_invite_code(raw: str) -> str:
        value = raw.strip().lower()
        match = INVITE_REGEX.search(value)
        if match:
            return match.group(1).lower()
        return value.strip("/")

    async def _invites(self, msg: discord.Message, cfg: dict[str, Any]) -> bool:
        raw_whitelist = cfg.get("whitelist") or []
        whitelist = {
            self._normalize_invite_code(w)
            for w in raw_whitelist
            if isinstance(w, str) and w.strip()
        }
        matches = INVITE_REGEX.findall(msg.content)
        if not matches or not msg.guild:
            return False
        now = time.monotonic()
        if len(self._invite_cache) > _BUCKET_PRUNE_THRESHOLD:
            self._invite_cache = {
                k: v for k, v in self._invite_cache.items() if v[1] > now
            }
        checked = 0
        for code in dict.fromkeys(c.lower() for c in matches):
            if code in whitelist:
                continue
            cached = self._invite_cache.get(code)
            if cached is not None and cached[1] > now:
                invite_guild_id = cached[0]
            else:
                if checked >= _MAX_INVITE_CHECKS_PER_MESSAGE:
                    await self._delete(msg)
                    await self._send(
                        msg.channel,
                        f"{msg.author.mention} External invite links are not allowed.",
                    )
                    return True
                checked += 1
                try:
                    invite = await self.bot.fetch_invite(code)
                except (discord.NotFound, discord.HTTPException):
                    self._invite_cache[code] = (None, now + 60.0)
                    continue
                invite_guild_id = invite.guild.id if invite.guild else None
                self._invite_cache[code] = (
                    invite_guild_id,
                    now + _INVITE_CACHE_TTL_SECONDS,
                )
            if invite_guild_id is not None and invite_guild_id != msg.guild.id:
                await self._delete(msg)
                await self._send(
                    msg.channel,
                    f"{msg.author.mention} External invite links are not allowed.",
                )
                return True
        return False

    async def _mass_mentions(self, msg: discord.Message, cfg: dict[str, Any]) -> bool:
        threshold = int(_setting("mass_mentions", cfg, "threshold"))
        if len(msg.mentions) + len(msg.role_mentions) >= threshold:
            await self._delete(msg)
            await self._send(msg.channel, f"{msg.author.mention} Don't spam mentions.")
            return True
        return False

    async def _emoji_spam(self, msg: discord.Message, cfg: dict[str, Any]) -> bool:
        threshold = int(_setting("emoji_spam", cfg, "threshold"))
        emoji_count = emojis.count(msg.content) + len(
            CUSTOM_EMOJI_REGEX.findall(msg.content)
        )
        if emoji_count > threshold:
            await self._delete(msg)
            await self._send(msg.channel, f"{msg.author.mention} Don't spam emojis.")
            return True
        return False

    async def _zalgo_text(self, msg: discord.Message, cfg: dict[str, Any]) -> bool:
        if _has_zalgo(msg.content):
            await self._delete(msg)
            await self._send(
                msg.channel,
                f"{msg.author.mention} Zalgo/corrupted text is not allowed.",
            )
            return True
        return False

    async def _newline_spam(self, msg: discord.Message, cfg: dict[str, Any]) -> bool:
        threshold = int(_setting("newline_spam", cfg, "threshold"))
        if msg.content.count("\n") >= threshold:
            await self._delete(msg)
            await self._send(
                msg.channel,
                f"{msg.author.mention} Excessive line breaks are not allowed.",
            )
            return True
        return False

    async def _repeated_chars(self, msg: discord.Message, cfg: dict[str, Any]) -> bool:
        threshold = int(_setting("repeated_chars", cfg, "threshold"))
        pattern = re.compile(r"(.)\1{" + str(threshold - 1) + r",}", re.UNICODE)
        if pattern.search(msg.content):
            await self._delete(msg)
            await self._send(
                msg.channel,
                f"{msg.author.mention} Please don't repeat characters excessively.",
            )
            return True
        return False

    @Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if member.bot or not await self._is_enabled(member.guild.id):
            return
        cfg = await self._get_config(member.guild.id)
        for check_name, check in (
            ("username_filter", self._check_username_filter),
            ("default_avatar", self._check_default_avatar),
            ("join_rate", self._track_join_rate),
        ):
            try:
                await check(member, cfg)
            except Exception:
                logger.exception(
                    "AutoMod join check %s failed in guild %s",
                    check_name,
                    member.guild.id,
                )

    async def _check_username_filter(
        self, member: discord.Member, cfg: dict[str, Any]
    ) -> None:
        if not self._mod_enabled(cfg, "username_filter"):
            return
        if not await self._module_allowed(member.guild.id, "username_filter"):
            return
        settings = cfg.get("username_filter") or {}
        name = (member.display_name or member.name).lower()

        words = (*BANNED_WORDS, *(settings.get("words") or []))
        for word in words:
            if not isinstance(word, str) or not word.strip():
                continue
            if _matches_banned_word(name, word):
                reason = "AutoMod: Banned word in username"
                try:
                    await member.kick(reason=reason)
                except discord.HTTPException:
                    return
                await self._record_join_action(
                    member, "kick", reason, "username_filter", {"matched_word": word}
                )
                await self._log(
                    member.guild.id,
                    title="Username Filter — Kicked",
                    description=f"{member.mention} was kicked for having a banned word in their username.",
                    member=member,
                    color=0xED4245,
                    fields=[
                        ("Username", discord.utils.escape_markdown(str(member)), False)
                    ],
                )
                return

        if not _setting("username_filter", settings, "impersonation_check"):
            return
        similarity_limit = float(_setting("username_filter", settings, "similarity"))
        candidate = member.display_name.lower()
        for other_id, other_lower, other_label in self._staff_names(member.guild):
            if other_id == member.id:
                continue
            matcher = SequenceMatcher(None, candidate, other_lower)
            if matcher.quick_ratio() < similarity_limit:
                continue
            similarity = matcher.ratio()
            if similarity >= similarity_limit:
                reason = "AutoMod: Possible staff impersonation"
                try:
                    await member.kick(reason=reason)
                except discord.HTTPException:
                    return
                await self._record_join_action(
                    member,
                    "kick",
                    reason,
                    "username_filter",
                    {"similarity": round(similarity, 3)},
                )
                await self._log(
                    member.guild.id,
                    title="Impersonation Detected — Kicked",
                    description=(
                        f"{member.mention} has a suspiciously similar name to "
                        f"staff member **{discord.utils.escape_markdown(other_label)}** "
                        f"(similarity `{similarity:.0%}`)."
                    ),
                    member=member,
                    color=0xED4245,
                )
                return

    async def _check_default_avatar(
        self, member: discord.Member, cfg: dict[str, Any]
    ) -> None:
        if not self._mod_enabled(cfg, "default_avatar"):
            return
        if not await self._module_allowed(member.guild.id, "default_avatar"):
            return
        if member.avatar is not None:
            return

        settings = self._mod_cfg(cfg, "default_avatar")
        action = str(_setting("default_avatar", settings, "action"))
        reason = "AutoMod: Default avatar"
        action_type = "automod"
        try:
            if action == "kick":
                await member.kick(reason=reason)
                action_type = "kick"
            elif action == "ban":
                await member.ban(reason=reason, delete_message_days=0)
                action_type = "ban"
            else:
                antialt = await self.protection.antialt(member.guild.id)
                role_id = antialt.get("restricted_role")
                role = None
                if role_id is not None:
                    try:
                        role = member.guild.get_role(int(role_id))
                    except (TypeError, ValueError):
                        role = None
                if role is not None:
                    await member.add_roles(role, reason=reason)
                else:
                    await member.timeout(
                        discord.utils.utcnow() + datetime.timedelta(hours=24),
                        reason=f"{reason}: no restricted role is configured",
                    )
                    action_type = "timeout"
        except discord.HTTPException:
            return

        await self._record_join_action(
            member, action_type, reason, "default_avatar", {"action": action}
        )
        await self._log(
            member.guild.id,
            title="Default Avatar Detected",
            description=f"{member.mention} joined with no avatar. Action: **{action.title()}**.",
            member=member,
            color=0xFFD700,
        )

    async def _record_join_action(
        self,
        member: discord.Member,
        action_type: str,
        reason: str,
        module: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Record a join filter punishment and emit its workflow alert."""

        payload = {"module": module, **(metadata or {})}
        await self.moderation.record_automod(
            member.guild.id,
            member.id,
            getattr(self.bot.user, "id", 0),
            action_type=action_type,
            reason=reason,
            metadata=payload,
        )
        await self._alert(
            member.guild,
            {
                "source": "automod",
                "module": module,
                "user_id": member.id,
                "action": action_type,
                **(metadata or {}),
            },
        )

    async def _track_join_rate(
        self, member: discord.Member, cfg: dict[str, Any]
    ) -> None:
        if not self._mod_enabled(cfg, "join_rate"):
            return
        guild_id = member.guild.id
        if not await self._module_allowed(guild_id, "join_rate"):
            return
        locked_until = self._raid_locked.get(guild_id, 0.0)
        if locked_until > time.monotonic():
            return
        self._raid_locked.pop(guild_id, None)

        settings = self._mod_cfg(cfg, "join_rate")
        threshold = int(_setting("join_rate", settings, "threshold"))
        window = int(_setting("join_rate", settings, "window_seconds"))
        lockdown_minutes = int(_setting("join_rate", settings, "lockdown_minutes"))

        bucket = self._join_buckets[guild_id]
        now = time.monotonic()
        bucket[:] = [t for t in bucket if now - t < window]
        bucket.append(now)
        if len(bucket) < threshold:
            return

        bucket.clear()
        guild = member.guild
        original_level: discord.VerificationLevel | None = None
        try:
            original_level = guild.verification_level
            if original_level is discord.VerificationLevel.highest:
                return
            await guild.edit(
                verification_level=discord.VerificationLevel.highest,
                reason="AutoMod: Raid detected",
            )
        except discord.HTTPException:
            return

        self._raid_locked[guild_id] = time.monotonic() + lockdown_minutes * 60

        restore_at = discord.utils.utcnow() + datetime.timedelta(
            minutes=lockdown_minutes
        )
        await self.scheduler.schedule_verification_restore(
            guild_id,
            original_level,
            restore_at,
            reason="AutoMod: Raid lockdown expired",
        )

        ch = await self._get_logs_channel(guild_id)
        if ch:
            c = red_container(
                title="🚨  Raid Detected — Lockdown Active",
                description=(
                    f"**{threshold}+ members** joined within `{window}s`.\n\n"
                    f"Verification level raised to **Highest**.\n"
                    f"Lockdown lifts in `{lockdown_minutes}` minute(s)."
                ),
                footer=guild.name,
                timestamp=True,
            )
            await self.bot.send_log(ch, container=c)

        await self._alert(
            guild,
            {
                "source": "automod",
                "module": "join_rate",
                "user_id": member.id,
                "action": "lockdown",
                "threshold": threshold,
                "lockdown_minutes": lockdown_minutes,
            },
        )


async def setup(bot: Lucent) -> None:
    await bot.add_cog(AntiAltsConfig(bot))
    await bot.add_cog(AutoModConfig(bot))
