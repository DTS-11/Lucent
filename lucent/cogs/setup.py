"""Interactive configuration hub for Lucent.

``/setup`` is the single Discord-native entry point for enabling modules and
building simple Trigger → Condition → Action workflows. Advanced configuration
remains available through the mention commands surfaced by ``/help`` and
``/view_setup``.
"""

from __future__ import annotations

import inspect
import json
import logging
from typing import Any, cast

import discord
from discord import ButtonStyle, Interaction, SelectOption, app_commands, ui
from discord.ext import commands
from discord.ext.commands import Context

from core.bot import Lucent
from core.cog import Cog
from core.entitlements import (
    Feature,
    Limit,
    Tier,
    limit_for_tier,
    minimum_tier,
    plan,
    quota_message,
    upgrade_tier,
)
from services import get_logs, get_protection, get_tickets
from services.logs import LOG_MODULES
from services.protection import (
    ALL_MODULES,
    CONTENT_MODULES,
    METADATA_MODULES,
    module_defaults,
)
from utils.config import UPGRADE_URL
from utils.embed import green_embed, orange_embed, red_embed
from utils.ui import TicketView
from workflows import (
    CURRENT_SCHEMA_VERSION,
    WorkflowRepository,
    WorkflowValidationError,
    enforce_tier_limits,
    validate_guild_references,
    validate_supported_workflow,
    validate_workflow,
)

TRIGGERS: dict[str, str] = {
    "member_join": "A member joins",
    "member_leave": "A member leaves",
    "schedule": "A daily schedule runs (09:00 UTC)",
    "safety_alert": "A safety alert fires",
    "moderation_event": "A moderation action happens",
    "ticket_created": "A ticket is created",
}
CONDITIONS: dict[str, str] = {
    "none": "No condition — always run",
    "account_age_lt": "Account is younger than N days",
    "cooldown_sec": "At most once per N seconds",
    "is_bot": "User is a bot (true/false)",
    "safety_source": "Safety source (antialt/automod/any)",
    "safety_module": "Safety module name",
    "moderation_action": "Moderation action name",
}
ACTIONS: dict[str, str] = {
    "send_message": "Send a channel message",
    "send_dm": "DM the user",
    "timeout_member": "Timeout a member (minutes)",
    "log_channel": "Log a message",
    "open_ticket": "Open a ticket",
    "add_role": "Add a role (by ID)",
    "remove_role": "Remove a role (by ID)",
}

TRIGGERS.update(
    {
        "message_create": "Message created",
        "message_edit": "Message edited",
        "message_delete": "Message deleted",
    }
)
TRIGGERS.update({"role_update": "Member role added or removed"})
CONDITIONS.update(
    {
        "contains_text": "Message contains a keyword",
        "contains_link": "Message contains a link",
        "has_role": "Member has a role (ID)",
        "channel_in": "Message is in a channel (ID)",
    }
)
ACTIONS.update(
    {
        "delete_message": "Delete triggering message (Plus)",
        "notify_staff": "Notify staff",
        "wait": "Wait seconds (Plus)",
    }
)
logger = logging.getLogger("bot.setup")

PROTECTION_OPTIONS = [
    SelectOption(label=module.replace("_", " ").title(), value=module)
    for module in ALL_MODULES
]

_COUNT_QUERIES = {
    Limit.TAGS_MAX: "SELECT COUNT(*) FROM tags WHERE guild_id=$1",
    Limit.ROLEMENUS_MAX: "SELECT COUNT(*) FROM role_menus WHERE guild_id=$1",
}
_PLAN_LIMITS = (
    (Limit.WORKFLOWS_ACTIVE, "workflows"),
    (Limit.WORKFLOWS_ACTIONS, "actions"),
    (Limit.TAGS_MAX, "tags"),
    (Limit.ROLEMENUS_MAX, "role menus"),
    (Limit.AUTOMOD_THRESHOLDS, "warn thresholds"),
)


def _cap(limit: Limit, tier: Tier) -> str:
    """Display the plan cap for *limit*, using plan metadata only."""

    value = limit_for_tier(limit, tier)
    return "unlimited" if value is None else str(value)


def _usage(limit: Limit, tier: Tier, used: int | None = None) -> str:
    """Format a live count against the plan cap for *limit*."""

    cap = _cap(limit, tier)
    return cap if used is None else f"{used} / {cap}"


def _upgrade_hint(tier: Tier) -> str:
    """Return one inline upgrade link when a higher plan adds a quota."""

    next_tier = upgrade_tier(Limit.WORKFLOWS_ACTIVE, tier)
    if next_tier is None:
        return ""
    return f" [Upgrade to {plan(next_tier).name}]({UPGRADE_URL})"


def _plan_line(tier: Tier) -> str:
    """One concise line naming the plan and what it unlocks."""

    current = plan(tier)
    limits = " · ".join(f"{_cap(limit, tier)} {label}" for limit, label in _PLAN_LIMITS)
    return (
        f"**Plan:** {current.name} — {current.tagline} · {limits}{_upgrade_hint(tier)}"
    )


def _usage_lines(tier: Tier, counts: dict[Limit, int]) -> str:
    """Build the shared usage-vs-limit block for configuration embeds."""

    return "\n".join(
        (
            f"Active workflows: {_usage(Limit.WORKFLOWS_ACTIVE, tier, counts.get(Limit.WORKFLOWS_ACTIVE, 0))}",
            f"Actions per workflow: {_cap(Limit.WORKFLOWS_ACTIONS, tier)}",
            f"Tags: {_usage(Limit.TAGS_MAX, tier, counts.get(Limit.TAGS_MAX, 0))}",
            f"Role menus: {_usage(Limit.ROLEMENUS_MAX, tier, counts.get(Limit.ROLEMENUS_MAX, 0))}",
            f"Warn thresholds: {_usage(Limit.AUTOMOD_THRESHOLDS, tier, counts.get(Limit.AUTOMOD_THRESHOLDS, 0))}",
        )
    )


def _content_notice(bot: Any) -> str:
    """Explain unavailable content checks without implying all safety is off."""

    if getattr(bot, "can_read_message_content", False):
        return ""
    modules = ", ".join(name.replace("_", " ") for name in sorted(METADATA_MODULES))
    return (
        "Content-based checks are future/unavailable while the Message Content "
        f"intent is off; metadata-based protection still works ({modules})."
    )


class _ReasonModal(ui.Modal):
    def __init__(self, title: str, label: str, default: str = "") -> None:
        super().__init__(title=title[:45])
        self.value = ui.TextInput(
            label=label[:45], default=default[:100], max_length=100
        )
        self.add_item(self.value)

    async def on_submit(self, interaction: Interaction) -> None:
        await interaction.response.defer(ephemeral=True)


class AntiAltModal(ui.Modal, title="Anti-Alt settings"):
    minimum_age = ui.TextInput(
        label="Minimum account age in days", default="7", max_length=5
    )
    level = ui.TextInput(
        label="Response level (1 restrict, 2 kick, 3 ban)", default="1", max_length=1
    )
    restricted_role = ui.TextInput(
        label="Restricted role ID (optional)", required=False, max_length=20
    )

    def __init__(self, cog: Setup, guild_id: int) -> None:
        super().__init__()
        self.cog, self.guild_id = cog, guild_id

    async def on_submit(self, interaction: Interaction) -> None:
        try:
            age, level = int(self.minimum_age.value), int(self.level.value)
            role_id = (
                int(self.restricted_role.value) if self.restricted_role.value else None
            )
        except ValueError:
            await interaction.response.send_message(
                "Enter whole numbers for age, level, and role ID.", ephemeral=True
            )
            return
        guild = interaction.guild
        if (
            not 1 <= age <= 36500
            or level not in (1, 2, 3)
            or (role_id and (guild is None or guild.get_role(role_id) is None))
        ):
            await interaction.response.send_message(
                "Use an age from 1–36500 days, level 1–3, and a role from this server.",
                ephemeral=True,
            )
            return
        config = await self.cog.protection.antialt(self.guild_id)
        config.update(enabled=True, min_age=age, level=level, restricted_role=role_id)
        await self.cog.protection.set_antialt(self.guild_id, config)
        await interaction.response.send_message(
            "Anti-Alt settings saved and enabled.", ephemeral=True
        )


class ModuleSettingsModal(ui.Modal, title="Protection module settings"):
    settings_json = ui.TextInput(
        label="Settings JSON object",
        placeholder='For example: {"threshold": 8, "window_seconds": 10}',
        style=discord.TextStyle.paragraph,
        max_length=900,
    )

    def __init__(self, cog: Setup, guild_id: int, module: str) -> None:
        super().__init__()
        self.cog, self.guild_id, self.module = cog, guild_id, module
        defaults = json.dumps(module_defaults(module), separators=(",", ":"))
        self.settings_json.placeholder = defaults[:100]

    async def on_submit(self, interaction: Interaction) -> None:
        try:
            values = json.loads(self.settings_json.value or "{}")
        except json.JSONDecodeError:
            await interaction.response.send_message(
                "Enter valid JSON settings.", ephemeral=True
            )
            return
        if not isinstance(values, dict) or "enabled" in values:
            await interaction.response.send_message(
                "Settings must be a JSON object; use the module toggle to enable it.",
                ephemeral=True,
            )
            return
        unsupported = set(values) - set(module_defaults(self.module))
        if unsupported:
            names = ", ".join(sorted(unsupported))
            await interaction.response.send_message(
                f"Unsupported settings for `{self.module}`: {names}.", ephemeral=True
            )
            return
        tier = await self.cog.tier(self.guild_id)
        required = max(
            self.cog.protection.required_tier(self.module),
            minimum_tier(Feature.AUTOMOD_ADVANCED_SETTINGS),
        )
        if tier < required:
            await interaction.response.send_message(
                f"Changing module thresholds requires {plan(required).name}. {UPGRADE_URL}",
                ephemeral=True,
            )
            return
        config = await self.cog.protection.automod(self.guild_id)
        config[self.module] = {**(config.get(self.module) or {}), **values}
        await self.cog.protection.set_automod(self.guild_id, config)
        await interaction.response.send_message(
            f"Saved settings for `{self.module}`.", ephemeral=True
        )


class ModerationDefaultsModal(ui.Modal, title="Moderation defaults"):
    warn_decay = ui.TextInput(
        label="Warning decay in days (0 = disabled)", max_length=5
    )

    def __init__(self, cog: Setup, guild_id: int) -> None:
        super().__init__()
        self.cog, self.guild_id = cog, guild_id

    async def on_submit(self, interaction: Interaction) -> None:
        try:
            days = int(self.warn_decay.value)
        except ValueError:
            await interaction.response.send_message(
                "Enter a whole number of days.", ephemeral=True
            )
            return
        if not 0 <= days <= 3650:
            await interaction.response.send_message(
                "Use a value from 0 to 3650 days.", ephemeral=True
            )
            return
        tier = await self.cog.tier(self.guild_id)
        if days and tier < Tier.PRO:
            await interaction.response.send_message(
                f"Warning decay requires Pro. {UPGRADE_URL}", ephemeral=True
            )
            return
        config = await self.cog.protection.automod(self.guild_id)
        config["warn_decay_days"] = days
        await self.cog.protection.set_automod(self.guild_id, config)
        await interaction.response.send_message(
            f"Warning decay set to {days} days.", ephemeral=True
        )


class WarningThresholdModal(ui.Modal, title="Add warning threshold"):
    warns = ui.TextInput(label="Warn count", placeholder="3", max_length=4)
    action = ui.TextInput(
        label="Action (timeout, kick, ban, tempban, role_add, role_remove)",
        default="timeout",
        max_length=20,
    )
    duration = ui.TextInput(
        label="Duration seconds (optional)", required=False, max_length=10
    )
    unban_days = ui.TextInput(
        label="Tempban unban days (optional)", required=False, max_length=4
    )

    def __init__(self, cog: Setup, guild_id: int) -> None:
        super().__init__()
        self.cog, self.guild_id = cog, guild_id

    async def on_submit(self, interaction: Interaction) -> None:
        try:
            warns = int(self.warns.value)
            duration = int(self.duration.value) if self.duration.value else None
            unban_days = int(self.unban_days.value) if self.unban_days.value else None
        except ValueError:
            await interaction.response.send_message(
                "Warn count and durations must be whole numbers.", ephemeral=True
            )
            return
        action = self.action.value.casefold()
        allowed = {"timeout", "kick", "ban", "tempban", "role_add", "role_remove"}
        if (
            warns < 1
            or action not in allowed
            or (duration is not None and duration < 1)
            or (unban_days is not None and unban_days < 1)
        ):
            await interaction.response.send_message(
                "Check the warn count, action, and positive duration values.",
                ephemeral=True,
            )
            return
        tier = await self.cog.tier(self.guild_id)
        existing = await self.cog.protection.thresholds(self.guild_id)
        cap = limit_for_tier(Limit.AUTOMOD_THRESHOLDS, tier)
        if (
            cap is not None
            and len([item for item in existing if int(item.get("warns", 0)) != warns])
            >= cap
        ):
            await interaction.response.send_message(
                quota_message(Limit.AUTOMOD_THRESHOLDS, tier, used=len(existing))
                + f"\n{UPGRADE_URL}",
                ephemeral=True,
            )
            return
        if action in {"tempban", "role_add", "role_remove"} and tier < Tier.PRO:
            await interaction.response.send_message(
                f"That action requires Pro. {UPGRADE_URL}", ephemeral=True
            )
            return
        entry: dict[str, Any] = {"warns": warns, "action": action}
        if duration is not None:
            entry["duration"] = duration
        if unban_days is not None:
            entry["unban_days"] = unban_days
        config = await self.cog.protection.automod(self.guild_id)
        config["thresholds"] = [
            item for item in existing if int(item.get("warns", 0)) != warns
        ] + [entry]
        await self.cog.protection.set_automod(self.guild_id, config)
        await interaction.response.send_message(
            f"Saved threshold: {warns} warns → {action}.", ephemeral=True
        )


class TicketPanelModal(ui.Modal, title="Create ticket panel"):
    panel_name = ui.TextInput(label="Panel name", default="Support", max_length=50)
    channel_id = ui.TextInput(
        label="Text channel ID", placeholder="Paste the channel ID", max_length=20
    )
    staff_role_id = ui.TextInput(
        label="Staff role ID (optional)", required=False, max_length=20
    )

    def __init__(self, cog: Setup) -> None:
        super().__init__()
        self.cog = cog

    async def on_submit(self, interaction: Interaction) -> None:
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "Use this in a server.", ephemeral=True
            )
            return
        try:
            channel_id = int(self.channel_id.value)
            role_id = (
                int(self.staff_role_id.value) if self.staff_role_id.value else None
            )
        except ValueError:
            await interaction.response.send_message(
                "Channel and role IDs must be numbers.", ephemeral=True
            )
            return
        channel = guild.get_channel(channel_id)
        role = guild.get_role(role_id) if role_id else None
        if not isinstance(channel, discord.TextChannel) or (role_id and role is None):
            await interaction.response.send_message(
                "Choose a valid text channel and staff role ID.", ephemeral=True
            )
            return
        if (
            not isinstance(interaction.user, discord.Member)
            or not interaction.user.guild_permissions.manage_threads
        ):
            await interaction.response.send_message(
                "You need Manage Threads to create a ticket panel.", ephemeral=True
            )
            return
        if not channel.permissions_for(guild.me).send_messages:
            await interaction.response.send_message(
                "I need permission to send messages in that channel.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        embed = discord.Embed(
            title="Support Tickets",
            description="Click below to open a private support ticket.",
            color=0x456DD4,
        )
        view = TicketView(self.cog.bot)
        message = await channel.send(embed=embed, view=view)
        panel = await self.cog.tickets.create_panel(
            guild.id,
            channel.id,
            message.id,
            self.panel_name.value.strip() or "Support",
            support_role_id=role.id if role else None,
        )
        if panel is None:
            await message.delete()
            return await interaction.followup.send(
                "Ticket storage is unavailable.", ephemeral=True
            )
        self.cog.bot.add_view(view, message_id=message.id)
        await interaction.followup.send(
            f"Ticket panel **{panel['name']}** created in {channel.mention}.",
            ephemeral=True,
        )


class SetupView(discord.ui.View):
    """Base view restricting controls to the user who opened the setup."""

    def __init__(self, user_id: int, timeout: float = 300) -> None:
        super().__init__(timeout=timeout)
        self.user_id = user_id

    async def interaction_check(self, interaction: Interaction) -> bool:
        if interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message(
            "This setup menu belongs to the person who opened it.", ephemeral=True
        )
        return False

    async def on_error(
        self, interaction: Interaction, error: Exception, item: ui.Item[Any]
    ) -> None:
        logger.error(
            "Setup component failed",
            exc_info=(type(error), error, error.__traceback__),
        )
        message = "Lucent could not save that setting. Please try again."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)


class WorkflowBuilder:
    """In-memory state for a simple workflow built through /setup."""

    def __init__(self, guild_id: int) -> None:
        self.guild_id = guild_id
        self.name = "My workflow"
        self.trigger = "member_join"
        self.trigger_value = "123456789012345678,added"
        self.condition = "none"
        self.condition_value = ""
        self.action = "send_message"
        self.action_value = "Hello from Lucent!"

    @staticmethod
    def _integer(value: str, label: str, default: int) -> int:
        try:
            return int(value or str(default))
        except (TypeError, ValueError) as exc:
            raise WorkflowValidationError(f"`{label}` must be a whole number.") from exc

    def definition(self) -> dict[str, Any]:
        trigger_config: dict[str, Any]
        if self.trigger == "schedule":
            trigger_config = {
                "frequency": "daily",
                "hour": 9,
                "minute": 0,
                "timezone": "UTC",
            }
        elif self.trigger == "safety_alert":
            trigger_config = {"source": "any"}
        elif self.trigger == "moderation_event":
            trigger_config = {"actions": [], "sources": []}
        elif self.trigger == "role_update":
            role_id, separator, event = self.trigger_value.partition(",")
            if not separator:
                raise WorkflowValidationError(
                    "Role update needs `role ID,added` or `role ID,removed`."
                )
            trigger_config = {
                "role_id": self._integer(role_id.strip(), "trigger role ID", 0),
                "event": event.strip().casefold(),
            }
        else:
            trigger_config = {}

        conditions: list[dict[str, Any]] = []
        if self.condition != "none":
            condition: dict[str, Any] = {"type": self.condition}
            if self.condition == "account_age_lt":
                condition["days"] = self._integer(
                    self.condition_value, "condition days", 7
                )
            elif self.condition == "cooldown_sec":
                condition["seconds"] = self._integer(
                    self.condition_value, "condition seconds", 60
                )
            elif self.condition == "is_bot":
                condition["value"] = self.condition_value.casefold() == "true"
            elif self.condition == "safety_source":
                condition["source"] = self.condition_value or "any"
            elif self.condition == "safety_module":
                condition["module"] = self.condition_value or "automod"
            elif self.condition == "moderation_action":
                condition["action"] = self.condition_value or "warn"
            elif self.condition == "contains_text":
                condition["text"] = self.condition_value or "keyword"
                condition["match"] = "contains"
            elif self.condition == "has_role":
                condition["role_id"] = self._integer(
                    self.condition_value, "condition role ID", 0
                )
            elif self.condition == "channel_in":
                condition["channel_ids"] = [
                    self._integer(self.condition_value, "condition channel ID", 0)
                ]
            conditions.append(condition)

        action: dict[str, Any] = {"type": self.action}
        if self.action in {"send_message", "send_dm", "log_channel"}:
            action["message"] = self.action_value or "Workflow action"
        elif self.action == "timeout_member":
            action["minutes"] = self._integer(self.action_value, "action minutes", 10)
        elif self.action == "open_ticket":
            action["panel_name"] = self.action_value or "Support"
        elif self.action in {"add_role", "remove_role"}:
            action["role_id"] = self._integer(self.action_value, "action role ID", 0)
        elif self.action in {"notify_staff", "send_message", "send_dm", "log_channel"}:
            action["message"] = self.action_value or "Workflow action"
        elif self.action == "wait":
            action["seconds"] = self._integer(self.action_value, "wait seconds", 1)

        return {
            "schema_version": CURRENT_SCHEMA_VERSION,
            "name": self.name,
            "trigger_type": self.trigger,
            "trigger_config": trigger_config,
            "conditions": conditions,
            "actions": [action],
        }


class SetupHubView(SetupView):
    """Top-level module and workflow setup hub."""

    def __init__(
        self,
        cog: Setup,
        guild_id: int,
        user_id: int,
        tier: Tier | None = None,
    ) -> None:
        super().__init__(user_id)
        self.cog = cog
        self.guild_id = guild_id
        self.tier = Tier.FREE if tier is None else tier
        self.workflow = WorkflowBuilder(guild_id)

    def embed(self) -> discord.Embed:
        em = green_embed(title="Lucent Setup", timestamp=True)
        em.description = (
            "Bring your server operations together in one place. "
            "Use `@Lucent help` for the full command guide."
        )
        notice = _content_notice(self.cog.bot)
        if notice:
            em.description += "\n" + notice
        em.add_field(name="Plan", value=_plan_line(self.tier), inline=False)
        em.add_field(
            name="<:raidreport:1268857575919714376>  Safety",
            value="Configure AutoMod, Anti-Alt, protection thresholds, and join-rate response.",
            inline=False,
        )
        em.add_field(
            name="<:discordcog:1497265278550016110>  Workflows",
            value="Create an automation with a trigger, optional conditions, and an action.",
            inline=False,
        )
        em.add_field(
            name="<:textchannel:1268867364183605248>  Channels",
            value="Choose where Lucent sends server audit logs.",
            inline=False,
        )
        em.add_field(
            name="<:tickets:1268867314292625469>  Tickets",
            value="Create a ticket panel and choose its channel and staff role.",
            inline=False,
        )
        em.add_field(
            name="<:certified_mod_badge:1268876753883889706>  Moderation & Server",
            value="Review warning defaults and the server settings Lucent reads.",
            inline=False,
        )
        return em

    @ui.button(label="Safety", emoji="\N{SHIELD}", style=ButtonStyle.primary)
    async def safety(self, interaction: Interaction, button: ui.Button) -> None:
        await interaction.response.defer()
        await interaction.edit_original_response(
            embed=await self.cog.safety_embed(self.guild_id),
            view=SetupSafetyView(self),
        )

    @ui.button(label="Workflows", emoji="\N{GEAR}", style=ButtonStyle.primary)
    async def workflows(self, interaction: Interaction, button: ui.Button) -> None:
        view = WorkflowTypeView(self)
        await interaction.response.edit_message(
            embed=self.cog.workflow_embed(self.workflow), view=view
        )

    @ui.button(label="Channels", emoji="\N{ENVELOPE}", style=ButtonStyle.secondary)
    async def channels(self, interaction: Interaction, button: ui.Button) -> None:
        await interaction.response.defer()
        config = await self.cog.logs.get(self.guild_id)
        await interaction.edit_original_response(
            embed=await self.cog.channels_embed(self.guild_id),
            view=SetupChannelsView(self, config.get("log_modules") or ["all"]),
        )

    @ui.button(label="Tickets", emoji="🎟️", style=ButtonStyle.primary)
    async def ticket_setup(self, interaction: Interaction, button: ui.Button) -> None:
        await interaction.response.defer()
        panels = await self.cog.tickets.list_panels(self.guild_id)
        await interaction.edit_original_response(
            embed=await self.cog.tickets_embed(self.guild_id),
            view=TicketSetupView(self, panels),
        )

    @ui.button(label="Moderation", emoji="🧰", style=ButtonStyle.secondary)
    async def moderation_setup(
        self, interaction: Interaction, button: ui.Button
    ) -> None:
        await interaction.response.defer()
        await interaction.edit_original_response(
            embed=await self.cog.moderation_embed(self.guild_id),
            view=SetupSummaryView(self),
        )

    @ui.button(label="Server", emoji="🏠", style=ButtonStyle.secondary)
    async def server_setup(self, interaction: Interaction, button: ui.Button) -> None:
        await interaction.response.edit_message(
            embed=self.cog.server_embed(interaction.guild), view=ServerSetupView(self)
        )


class ServerSetupView(SetupView):
    def __init__(self, parent: SetupHubView) -> None:
        super().__init__(parent.user_id)
        self.hub = parent
        self.add_item(_VerificationSelect(parent))

    @ui.button(label="Back", style=ButtonStyle.gray)
    async def back(self, interaction: Interaction, button: ui.Button) -> None:
        await interaction.response.edit_message(embed=self.hub.embed(), view=self.hub)


class _VerificationSelect(ui.Select):
    def __init__(self, hub: SetupHubView) -> None:
        self.hub = hub
        guild = hub.cog.bot.get_guild(hub.guild_id)
        current = getattr(getattr(guild, "verification_level", None), "name", "low")
        levels = ("none", "low", "medium", "high", "highest")
        super().__init__(
            placeholder="Set Discord verification level…",
            options=[
                SelectOption(label=value.title(), value=value, default=value == current)
                for value in levels
            ],
        )

    async def callback(self, interaction: Interaction) -> None:
        guild = interaction.guild
        if (
            guild is None
            or not isinstance(interaction.user, discord.Member)
            or not interaction.user.guild_permissions.manage_guild
        ):
            await interaction.response.send_message(
                "You need Manage Server to change this setting.", ephemeral=True
            )
            return
        bot_member = guild.me
        if bot_member is None or not bot_member.guild_permissions.manage_guild:
            await interaction.response.send_message(
                "Lucent needs Manage Server to change the verification level.",
                ephemeral=True,
            )
            return
        level = getattr(discord.VerificationLevel, self.values[0], None)
        if level is None:
            await interaction.response.send_message(
                "Choose a valid verification level.", ephemeral=True
            )
            return
        await interaction.response.defer()
        try:
            await guild.edit(
                verification_level=level, reason="Configured in Lucent setup"
            )
        except discord.HTTPException:
            return await interaction.followup.send(
                "Discord could not update the verification level.", ephemeral=True
            )
        await interaction.edit_original_response(
            embed=self.hub.cog.server_embed(guild), view=ServerSetupView(self.hub)
        )


class TicketSetupView(SetupView):
    def __init__(
        self, parent: SetupHubView, panels: list[dict[str, Any]] | None = None
    ) -> None:
        super().__init__(parent.user_id)
        self.parent = parent
        if panels:
            self.add_item(_TicketPanelSelect(parent, panels))

    @ui.button(label="Create panel", style=ButtonStyle.success)
    async def create_panel(self, interaction: Interaction, button: ui.Button) -> None:
        await interaction.response.send_modal(TicketPanelModal(self.parent.cog))

    @ui.button(label="Back", style=ButtonStyle.gray)
    async def back(self, interaction: Interaction, button: ui.Button) -> None:
        await interaction.response.edit_message(
            embed=self.parent.embed(), view=self.parent
        )


class _TicketPanelSelect(ui.Select):
    def __init__(self, hub: SetupHubView, panels: list[dict[str, Any]]) -> None:
        self.hub = hub
        self.panels = {int(panel["id"]): panel for panel in panels}
        super().__init__(
            placeholder="Enable or disable a ticket panel…",
            options=[
                SelectOption(
                    label=str(panel["name"])[:100],
                    value=str(panel["id"]),
                    description="Enabled" if panel["enabled"] else "Disabled",
                )
                for panel in panels[:25]
            ],
        )

    async def callback(self, interaction: Interaction) -> None:
        panel = self.panels[int(self.values[0])]
        await interaction.response.defer()
        await self.hub.cog.tickets.set_panel_enabled(
            self.hub.guild_id, int(panel["id"]), not bool(panel["enabled"])
        )
        panels = await self.hub.cog.tickets.list_panels(self.hub.guild_id)
        await interaction.edit_original_response(
            embed=await self.hub.cog.tickets_embed(self.hub.guild_id),
            view=TicketSetupView(self.hub, panels),
        )


class SetupSummaryView(SetupView):
    def __init__(self, parent: SetupHubView) -> None:
        super().__init__(parent.user_id)
        self.parent = parent

    @ui.button(label="Add warning threshold", style=ButtonStyle.primary)
    async def warning_threshold(
        self, interaction: Interaction, button: ui.Button
    ) -> None:
        await interaction.response.send_modal(
            WarningThresholdModal(self.parent.cog, self.parent.guild_id)
        )

    @ui.button(label="Moderation defaults", style=ButtonStyle.secondary)
    async def moderation_defaults(
        self, interaction: Interaction, button: ui.Button
    ) -> None:
        await interaction.response.send_modal(
            ModerationDefaultsModal(self.parent.cog, self.parent.guild_id)
        )

    @ui.button(label="Back", style=ButtonStyle.gray)
    async def back(self, interaction: Interaction, button: ui.Button) -> None:
        await interaction.response.edit_message(
            embed=self.parent.embed(), view=self.parent
        )


class SetupSafetyView(SetupView):
    def __init__(self, parent: SetupHubView) -> None:
        super().__init__(parent.user_id)
        self.parent = parent

    @ui.select(
        placeholder="Toggle a safety module…",
        options=[
            SelectOption(label=module, value=module) for module in ALL_MODULES[:25]
        ],
    )
    async def module(self, interaction: Interaction, select: ui.Select) -> None:
        module = select.values[0]
        if (
            module in CONTENT_MODULES
            and not self.parent.cog.bot.can_read_message_content
        ):
            await interaction.response.send_message(
                embed=red_embed(
                    description=(
                        f"{self.parent.cog.bot.no} `{module}` is a future content-based "
                        "module, unavailable while the Message Content intent is off. "
                        "Metadata-based protection still works."
                    )
                ),
                ephemeral=True,
            )
            return
        await interaction.response.defer()
        tier = await self.parent.cog.tier(self.parent.guild_id)
        required = self.parent.cog.protection.required_tier(module)
        if tier < required:
            await interaction.followup.send(
                embed=red_embed(
                    description=(
                        f"{self.parent.cog.bot.no} `{module}` requires the "
                        f"{plan(required).name} plan. [Upgrade]({UPGRADE_URL})"
                    )
                ),
                ephemeral=True,
            )
            return

        current = await self.parent.cog.protection.module_enabled(
            self.parent.guild_id, module
        )

        def mutate(config: dict[str, Any]) -> None:
            entry = dict(config.get(module) or {})
            entry["enabled"] = not current
            config[module] = entry
            config["enabled"] = True

        await self.parent.cog.protection.update(self.parent.guild_id, "automod", mutate)
        state = "enabled" if not current else "disabled"
        await interaction.edit_original_response(
            embed=orange_embed(
                description=f"{self.parent.cog.bot.yes} `{module}` {state}."
            ),
            view=self,
        )

    @ui.button(label="Toggle AutoMod", style=ButtonStyle.primary, row=1)
    async def toggle_automod(self, interaction: Interaction, button: ui.Button) -> None:
        await interaction.response.defer()
        config = await self.parent.cog.protection.automod(self.parent.guild_id)
        config["enabled"] = not bool(config.get("enabled"))
        await self.parent.cog.protection.set_automod(self.parent.guild_id, config)
        await interaction.edit_original_response(
            embed=orange_embed(
                description=f"AutoMod {'enabled' if config['enabled'] else 'disabled'}."
            ),
            view=self,
        )

    @ui.button(label="Anti-Alt settings", style=ButtonStyle.secondary, row=1)
    async def antialt_settings(
        self, interaction: Interaction, button: ui.Button
    ) -> None:
        await interaction.response.send_modal(
            AntiAltModal(self.parent.cog, self.parent.guild_id)
        )

    @ui.button(label="Configure module thresholds", style=ButtonStyle.secondary, row=2)
    async def module_settings(
        self, interaction: Interaction, button: ui.Button
    ) -> None:
        await interaction.response.edit_message(
            embed=green_embed(
                title="Protection thresholds",
                description="Choose a module, then edit its supported threshold values as JSON. Values are normalized and bounded by Lucent.",
            ),
            view=ProtectionSettingsView(self.parent),
        )

    @ui.button(label="Back", style=ButtonStyle.gray)
    async def back(self, interaction: Interaction, button: ui.Button) -> None:
        await interaction.response.edit_message(
            embed=self.parent.embed(), view=self.parent
        )


class WorkflowTypeView(SetupView):
    def __init__(self, parent: SetupHubView) -> None:
        super().__init__(parent.user_id)
        self.parent = parent

    @ui.select(
        placeholder="Trigger…",
        options=[
            SelectOption(label=label, value=value) for value, label in TRIGGERS.items()
        ],
    )
    async def trigger(self, interaction: Interaction, select: ui.Select) -> None:
        self.parent.workflow.trigger = select.values[0]
        if self.parent.workflow.trigger == "role_update":
            modal = _ReasonModal(
                "Role update trigger",
                "Role ID,added or Role ID,removed",
                self.parent.workflow.trigger_value,
            )
            await interaction.response.send_modal(modal)
            await modal.wait()
            self.parent.workflow.trigger_value = str(modal.value.value)
            if interaction.message is not None:
                await interaction.message.edit(
                    embed=self.parent.cog.workflow_embed(self.parent.workflow),
                    view=self,
                )
            return
        await interaction.response.edit_message(
            embed=self.parent.cog.workflow_embed(self.parent.workflow), view=self
        )

    @ui.select(
        placeholder="Condition…",
        options=[
            SelectOption(label=label, value=value)
            for value, label in CONDITIONS.items()
        ],
    )
    async def condition(self, interaction: Interaction, select: ui.Select) -> None:
        self.parent.workflow.condition = select.values[0]
        if self.parent.workflow.condition != "none":
            modal = _ReasonModal("Condition value", "Value for this condition")
            await interaction.response.send_modal(modal)
            await modal.wait()
            self.parent.workflow.condition_value = str(modal.value.value)
            # The component interaction was answered with a modal, so it has no
            # original response to edit. Refresh the builder message directly.
            if interaction.message is not None:
                await interaction.message.edit(
                    embed=self.parent.cog.workflow_embed(self.parent.workflow),
                    view=self,
                )
        else:
            await interaction.response.edit_message(
                embed=self.parent.cog.workflow_embed(self.parent.workflow), view=self
            )

    @ui.select(
        placeholder="Action…",
        options=[
            SelectOption(label=label, value=value) for value, label in ACTIONS.items()
        ],
    )
    async def action(self, interaction: Interaction, select: ui.Select) -> None:
        self.parent.workflow.action = select.values[0]
        modal = _ReasonModal(
            "Action value",
            "Message, minutes, or role ID",
            self.parent.workflow.action_value,
        )
        await interaction.response.send_modal(modal)
        await modal.wait()
        self.parent.workflow.action_value = str(modal.value.value)
        if interaction.message is not None:
            await interaction.message.edit(
                embed=self.parent.cog.workflow_embed(self.parent.workflow), view=self
            )

    @ui.button(label="Name", style=ButtonStyle.secondary)
    async def name(self, interaction: Interaction, button: ui.Button) -> None:
        modal = _ReasonModal("Workflow name", "Name", self.parent.workflow.name)
        await interaction.response.send_modal(modal)
        await modal.wait()
        self.parent.workflow.name = str(modal.value.value) or "My workflow"
        if interaction.message is not None:
            await interaction.message.edit(
                embed=self.parent.cog.workflow_embed(self.parent.workflow), view=self
            )

    @ui.button(label="Review", style=ButtonStyle.primary)
    async def review(self, interaction: Interaction, button: ui.Button) -> None:
        try:
            definition = self.parent.cog.prepare_workflow(
                self.parent.workflow.definition()
            )
            guild = self.parent.cog.bot.get_guild(self.parent.guild_id)
            if guild is None:
                raise WorkflowValidationError("Server is no longer available.")
            validate_guild_references(definition, guild)
        except WorkflowValidationError as exc:
            await interaction.response.send_message(
                embed=red_embed(description=f"{self.parent.cog.bot.no} {exc}"),
                ephemeral=True,
            )
            return
        preview = json.dumps(definition, indent=2)[:900]
        embed = green_embed(title="Review workflow", timestamp=True)
        embed.description = f"```json\n{preview}\n```"
        await interaction.response.edit_message(
            embed=embed, view=WorkflowReviewView(self.parent)
        )

    @ui.button(label="Back", style=ButtonStyle.gray)
    async def back(self, interaction: Interaction, button: ui.Button) -> None:
        await interaction.response.edit_message(
            embed=self.parent.embed(), view=self.parent
        )

    @ui.button(label="Manage workflows", style=ButtonStyle.secondary, row=3)
    async def manage(self, interaction: Interaction, button: ui.Button) -> None:
        await interaction.response.defer()
        rows = await self.parent.cog.repo.list_all(self.parent.guild_id)
        await interaction.edit_original_response(
            embed=workflow_list_embed(rows),
            view=WorkflowManageView(self.parent, rows),
        )


class ProtectionSettingsView(SetupView):
    def __init__(self, parent: SetupHubView) -> None:
        super().__init__(parent.user_id)
        self.parent = parent
        self.add_item(_ProtectionModuleSelect(parent))

    @ui.button(label="Back", style=ButtonStyle.gray)
    async def back(self, interaction: Interaction, button: ui.Button) -> None:
        await interaction.response.edit_message(
            embed=await self.parent.cog.safety_embed(self.parent.guild_id),
            view=SetupSafetyView(self.parent),
        )


class _ProtectionModuleSelect(ui.Select):
    def __init__(self, parent: SetupHubView) -> None:
        super().__init__(
            placeholder="Choose module thresholds…", options=PROTECTION_OPTIONS
        )
        self.hub = parent

    async def callback(self, interaction: Interaction) -> None:
        await interaction.response.send_modal(
            ModuleSettingsModal(self.hub.cog, self.hub.guild_id, self.values[0])
        )


def workflow_list_embed(rows: list[dict[str, Any]]) -> discord.Embed:
    embed = green_embed(title="Manage workflows", timestamp=True)
    embed.description = "Select a workflow below to enable or disable it."
    embed.add_field(
        name="Workflows",
        value="\n".join(
            f"`#{row['id']}` {'🟢' if row['enabled'] else '⚪'} **{row['name']}** · {row['trigger_type']}"
            for row in rows[:20]
        )
        or "No workflows configured.",
        inline=False,
    )
    return embed


class WorkflowManageView(SetupView):
    def __init__(self, parent: SetupHubView, rows: list[dict[str, Any]]) -> None:
        super().__init__(parent.user_id)
        self.parent = parent
        if rows:
            self.add_item(_WorkflowSelect(parent, rows))

    @ui.button(label="Back", style=ButtonStyle.gray)
    async def back(self, interaction: Interaction, button: ui.Button) -> None:
        await interaction.response.edit_message(
            embed=self.parent.cog.workflow_embed(self.parent.workflow),
            view=WorkflowTypeView(self.parent),
        )


class _WorkflowSelect(ui.Select):
    def __init__(self, parent: SetupHubView, rows: list[dict[str, Any]]) -> None:
        self.hub = parent
        self.rows = {int(row["id"]): row for row in rows}
        super().__init__(
            placeholder="Select workflow to toggle…",
            options=[
                SelectOption(
                    label=str(row["name"])[:100],
                    value=str(row["id"]),
                    description=f"{'Enabled' if row['enabled'] else 'Disabled'} · {row['trigger_type']}",
                )
                for row in rows[:25]
            ],
        )

    async def callback(self, interaction: Interaction) -> None:
        row = self.rows[int(self.values[0])]
        await interaction.response.defer()
        try:
            await self.hub.cog.repo.set_enabled_limited(
                self.hub.cog.bot, self.hub.guild_id, int(row["id"]), not row["enabled"]
            )
            await self.hub.cog.invalidate_workflows(self.hub.guild_id)
        except WorkflowValidationError as exc:
            return await interaction.followup.send(str(exc), ephemeral=True)
        rows = await self.hub.cog.repo.list_all(self.hub.guild_id)
        await interaction.edit_original_response(
            embed=workflow_list_embed(rows),
            view=WorkflowManageView(self.hub, rows),
        )


class WorkflowReviewView(SetupView):
    def __init__(self, parent: SetupHubView) -> None:
        super().__init__(parent.user_id)
        self.parent = parent

    @ui.button(label="Enable", style=ButtonStyle.success)
    async def enable(self, interaction: Interaction, button: ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            definition = self.parent.cog.prepare_workflow(
                self.parent.workflow.definition()
            )
            repo = self.parent.cog.repo
            if not repo.available:
                raise WorkflowValidationError("Workflow storage is unavailable.")
            created = await repo.create_limited(
                self.parent.cog.bot,
                self.parent.guild_id,
                definition,
                interaction.user.id,
            )
            if created is None:
                raise WorkflowValidationError("Could not create the workflow.")
            await self.parent.cog.invalidate_workflows(self.parent.guild_id)
        except WorkflowValidationError as exc:
            await interaction.followup.send(
                embed=red_embed(description=f"{self.parent.cog.bot.no} {exc}"),
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            embed=green_embed(
                description=f"{self.parent.cog.bot.yes} Workflow enabled."
            ),
            ephemeral=True,
        )

    @ui.button(label="Back", style=ButtonStyle.gray)
    async def back(self, interaction: Interaction, button: ui.Button) -> None:
        await interaction.response.edit_message(
            embed=self.parent.cog.workflow_embed(self.parent.workflow),
            view=WorkflowTypeView(self.parent),
        )


class _LogChannelSelect(ui.ChannelSelect):
    def __init__(self, parent: SetupHubView) -> None:
        super().__init__(
            placeholder="Choose a log channel…",
            channel_types=[discord.ChannelType.text],
        )
        self.hub = parent

    async def callback(self, interaction: Interaction) -> None:
        channel = self.values[0]
        await interaction.response.defer()
        config = await self.hub.cog.logs.get(self.hub.guild_id)
        await self.hub.cog.logs.set_channel(
            self.hub.guild_id, channel.id, modules=config.get("log_modules") or ["all"]
        )
        guild_logs = self.hub.cog.bot.get_cog("GuildLogs")
        clear = getattr(guild_logs, "clear_config_cache", None)
        if callable(clear):
            clear(self.hub.guild_id)
        await interaction.edit_original_response(
            embed=await self.hub.cog.channels_embed(self.hub.guild_id),
            view=self.view,
        )


class _LogModuleSelect(ui.Select):
    def __init__(self, parent: SetupHubView, selected: list[str]) -> None:
        options = [
            SelectOption(
                label="All available modules", value="all", default="all" in selected
            ),
            *[
                SelectOption(
                    label=module.title(), value=module, default=module in selected
                )
                for module in LOG_MODULES
                if module != "all"
            ],
        ]
        super().__init__(
            placeholder="Choose log events…",
            options=options,
            min_values=1,
            max_values=len(options),
        )
        self.hub = parent

    async def callback(self, interaction: Interaction) -> None:
        selected = ["all"] if "all" in self.values else list(self.values)
        await interaction.response.defer()
        advanced = {"integrations", "invites", "messages", "voice"}
        if advanced.intersection(selected) and await self.hub.cog.tier(
            self.hub.guild_id
        ) < minimum_tier(Feature.LOGGING_ADVANCED):
            return await interaction.followup.send(
                f"Advanced event logs require Plus. {UPGRADE_URL}", ephemeral=True
            )
        await self.hub.cog.logs.set_modules(self.hub.guild_id, selected)
        guild_logs = self.hub.cog.bot.get_cog("GuildLogs")
        clear = getattr(guild_logs, "clear_config_cache", None)
        if callable(clear):
            clear(self.hub.guild_id)
        await interaction.edit_original_response(
            embed=await self.hub.cog.channels_embed(self.hub.guild_id),
            view=SetupChannelsView(self.hub, selected),
        )


class SetupChannelsView(SetupView):
    def __init__(self, parent: SetupHubView, selected: list[str] | None = None) -> None:
        super().__init__(parent.user_id)
        self.parent = parent
        self.add_item(_LogChannelSelect(parent))
        self.add_item(_LogModuleSelect(parent, selected or ["all"]))

    @ui.button(label="Back", style=ButtonStyle.gray)
    async def back(self, interaction: Interaction, button: ui.Button) -> None:
        await interaction.response.edit_message(
            embed=self.parent.embed(), view=self.parent
        )


class SetupCategorySelect(ui.Select):
    def __init__(self, cog: Setup, guild_id: int) -> None:
        self.cog = cog
        self.guild_id = guild_id
        super().__init__(
            placeholder="Choose a configuration area…",
            options=[
                SelectOption(
                    label="Safety and AutoMod",
                    value="safety",
                    description="Anti-Alt and metadata-only safety modules",
                ),
                SelectOption(
                    label="Workflows",
                    value="workflows",
                    description="Automations and tier limits",
                ),
                SelectOption(
                    label="Logging",
                    value="logging",
                    description="Audit log channel and modules",
                ),
                SelectOption(
                    label="Tickets",
                    value="tickets",
                    description="Ticket panels and open threads",
                ),
                SelectOption(
                    label="Moderation",
                    value="moderation",
                    description="Warning defaults and thresholds",
                ),
                SelectOption(
                    label="Server",
                    value="server",
                    description="Server context and Lucent settings",
                ),
            ],
        )

    async def callback(self, interaction: Interaction) -> None:
        await interaction.response.defer()
        value = self.values[0]
        if value == "safety":
            embed = await self.cog.safety_embed(self.guild_id)
        elif value == "workflows":
            embed = await self.cog.workflow_status_embed(self.guild_id)
        elif value == "logging":
            embed = await self.cog.channels_embed(self.guild_id)
        elif value == "tickets":
            embed = await self.cog.tickets_embed(self.guild_id)
        elif value == "moderation":
            embed = await self.cog.moderation_embed(self.guild_id)
        else:
            embed = self.cog.server_embed(self.cog.bot.get_guild(self.guild_id))
        await interaction.edit_original_response(embed=embed, view=self.view)


class ViewSetupView(SetupView):
    def __init__(self, cog: Setup, guild_id: int, user_id: int) -> None:
        super().__init__(user_id)
        self.cog = cog
        self.guild_id = guild_id
        self.add_item(SetupCategorySelect(cog, guild_id))

    @ui.button(label="Refresh", style=ButtonStyle.secondary)
    async def refresh(self, interaction: Interaction, button: ui.Button) -> None:
        await interaction.response.defer()
        await interaction.edit_original_response(
            embed=await self.cog.overview_embed(self.guild_id), view=self
        )


class Setup(Cog, emoji=1497265275777716264):
    """Discord-native configuration surfaces."""

    def __init__(self, bot: Lucent) -> None:
        self.bot = bot
        self.protection = get_protection(bot)
        self.logs = get_logs(bot)
        self.tickets = get_tickets(bot)
        self.repo = WorkflowRepository(bot.db)

    async def tier(self, guild_id: int) -> Tier:
        service = getattr(self.bot, "entitlements", None)
        if service is not None:
            try:
                return await service.tier_for(guild_id)
            except Exception:
                return Tier.FREE
        return Tier.FREE

    async def _db_count(self, sql: str, guild_id: int) -> int:
        """Read a live guild count when storage is available."""

        fetchval = getattr(getattr(self.bot, "db", None), "fetchval", None)
        if not callable(fetchval):
            return 0
        try:
            res = fetchval(sql, guild_id)
            value = await res if inspect.isawaitable(res) else res
            return max(0, int(cast(Any, value) or 0))
        except Exception:
            return 0

    async def usage_counts(self, guild_id: int) -> dict[Limit, int]:
        """Collect live counts for every plan-limited resource."""

        try:
            workflows = await self.repo.count_active(guild_id)
        except Exception:
            workflows = 0
        counts = {Limit.WORKFLOWS_ACTIVE: workflows}
        for limit, sql in _COUNT_QUERIES.items():
            counts[limit] = await self._db_count(sql, guild_id)
        try:
            automod = await self.protection.automod(guild_id)
            thresholds = automod.get("thresholds") or []
            counts[Limit.AUTOMOD_THRESHOLDS] = (
                len(thresholds) if isinstance(thresholds, list) else 0
            )
        except Exception:
            counts[Limit.AUTOMOD_THRESHOLDS] = 0
        return counts

    def prepare_workflow(self, definition: dict[str, Any]) -> dict[str, Any]:
        """Validate a workflow and reject content-dependent features."""
        validated = validate_workflow(definition)
        validate_supported_workflow(
            validated, can_read_message_content=self.bot.can_read_message_content
        )
        return validated

    async def invalidate_workflows(self, guild_id: int) -> None:
        """Mirror the workflow cog's cache invalidation after a creation."""

        runner = self.bot.get_cog("WorkflowRunner")
        clear = getattr(runner, "clear_cache", None)
        if callable(clear):
            clear(guild_id)
        engine = getattr(runner, "engine", None)
        ensure = getattr(engine, "ensure_schedules", None)
        if callable(ensure):
            res = ensure(guild_id)
            if inspect.isawaitable(res):
                await res

    async def safety_embed(self, guild_id: int) -> discord.Embed:
        automod = await self.protection.automod(guild_id)
        antialt = await self.protection.antialt(guild_id)
        tier = await self.tier(guild_id)
        enabled = [
            name for name in ALL_MODULES if (automod.get(name) or {}).get("enabled")
        ]
        em = green_embed(title="Safety Configuration", timestamp=True)
        em.description = f"**Plan:** {plan(tier).name}{_upgrade_hint(tier)}"
        em.add_field(
            name="AutoMod",
            value=f"Status: `{'enabled' if automod.get('enabled') else 'disabled'}`\n"
            f"Modules: `{', '.join(enabled) or 'none'}`",
            inline=False,
        )
        em.add_field(
            name="Anti-Alt",
            value=f"Status: `{'enabled' if antialt.get('enabled') else 'disabled'}`\n"
            f"Level: `{antialt.get('level', 1)}` · minimum account age: `{antialt.get('min_age', 7)} days`",
            inline=False,
        )
        thresholds = automod.get("thresholds") or []
        em.add_field(
            name="Warn thresholds",
            value=_usage(
                Limit.AUTOMOD_THRESHOLDS,
                tier,
                len(thresholds) if isinstance(thresholds, list) else 0,
            ),
            inline=True,
        )
        notice = _content_notice(self.bot)
        if notice:
            em.add_field(name="Unavailable / future", value=notice, inline=False)
            em.add_field(
                name="Future content modules",
                value=f"Future: `{', '.join(sorted(CONTENT_MODULES))}`.",
                inline=False,
            )
        return em

    def workflow_embed(self, workflow: WorkflowBuilder) -> discord.Embed:
        em = green_embed(title="Workflow Builder", timestamp=True)
        em.description = "Build a simple workflow, then review and enable it."
        em.add_field(name="Name", value=workflow.name, inline=True)
        em.add_field(name="Trigger", value=TRIGGERS[workflow.trigger], inline=True)
        em.add_field(
            name="Condition", value=CONDITIONS[workflow.condition], inline=True
        )
        action = ACTIONS[workflow.action]
        if workflow.action_value:
            action += f"\n`{workflow.action_value}`"
        em.add_field(name="Action", value=action, inline=False)
        return em

    async def workflow_status_embed(self, guild_id: int) -> discord.Embed:
        tier = await self.tier(guild_id)
        rows = await self.repo.list_all(guild_id)
        counts = await self.usage_counts(guild_id)
        em = green_embed(title="Workflow Configuration", timestamp=True)
        em.description = f"**Plan:** {plan(tier).name}{_upgrade_hint(tier)}"
        em.add_field(name="Tier", value=plan(tier).name, inline=True)
        em.add_field(name="Workflows", value=str(len(rows)), inline=True)
        em.add_field(
            name="Active workflows",
            value=_usage(
                Limit.WORKFLOWS_ACTIVE,
                tier,
                counts.get(Limit.WORKFLOWS_ACTIVE, 0),
            ),
            inline=True,
        )
        em.add_field(
            name="Actions per workflow",
            value=_cap(Limit.WORKFLOWS_ACTIONS, tier),
            inline=True,
        )
        notice = _content_notice(self.bot)
        if notice:
            em.add_field(name="Content triggers", value=notice, inline=False)
        else:
            em.add_field(name="Message content", value="supported", inline=True)
        em.add_field(
            name="Advanced setup",
            value="Use `@Lucent workflow list` and related mention commands.",
            inline=False,
        )
        return em

    async def channels_embed(self, guild_id: int) -> discord.Embed:
        config = await self.logs.get(guild_id)
        channel_id = config.get("log_channel_id")
        channel = self.bot.get_channel(channel_id) if channel_id else None
        em = green_embed(title="Channel Configuration", timestamp=True)
        em.add_field(
            name="Log channel",
            value=getattr(channel, "mention", None)
            or (f"`{channel_id}`" if channel_id else "not set"),
        )
        em.add_field(
            name="Log modules",
            value=", ".join(config.get("log_modules") or []) or "none",
        )
        return em

    async def tickets_embed(self, guild_id: int) -> discord.Embed:
        panels = await self.tickets.list_panels(guild_id)
        em = green_embed(title="Ticket Configuration", timestamp=True)
        em.add_field(name="Panels", value=str(len(panels)), inline=True)
        em.add_field(
            name="Current panels",
            value="\n".join(
                f"`{row['name']}` · {'enabled' if row['enabled'] else 'disabled'} · staff role <@&{row['support_role_id']}>"
                if row.get("support_role_id")
                else f"`{row['name']}` · {'enabled' if row['enabled'] else 'disabled'}"
                for row in panels
            )[:1000]
            or "None configured",
            inline=False,
        )
        em.add_field(
            name="Manage panels",
            value="Use **Create panel** to select the channel and optional staff role. Existing panels can be listed/deleted with `@Lucent tpanels` and `@Lucent tdelete`.",
            inline=False,
        )
        return em

    async def moderation_embed(self, guild_id: int) -> discord.Embed:
        config = await self.protection.automod(guild_id)
        thresholds = config.get("thresholds") or []
        em = green_embed(title="Moderation Configuration", timestamp=True)
        em.add_field(
            name="AutoMod warning thresholds", value=str(len(thresholds)), inline=True
        )
        em.add_field(
            name="Warn decay",
            value=f"{config.get('warn_decay_days', 0)} days",
            inline=True,
        )
        em.add_field(
            name="Core moderation",
            value="Warnings and cases are enabled. Advanced threshold actions and warn decay are managed in the Automation section / mention commands.",
            inline=False,
        )
        em.add_field(
            name="Configure thresholds",
            value="`@Lucent automod thresholds` · `@Lucent automod decay <days>` (Pro)",
            inline=False,
        )
        return em

    @staticmethod
    def server_embed(guild: discord.Guild | None) -> discord.Embed:
        em = green_embed(title="Server Configuration", timestamp=True)
        if guild is None:
            em.description = "This section is available in a server."
            return em
        em.add_field(
            name="Verification level",
            value=str(guild.verification_level).title(),
            inline=True,
        )
        em.add_field(
            name="System channel",
            value=guild.system_channel.mention if guild.system_channel else "not set",
            inline=True,
        )
        em.add_field(name="Server", value=f"{guild.name} · `{guild.id}`", inline=False)
        em.add_field(
            name="Lucent defaults",
            value="Logging and protection settings are managed in their sections. Raid lockdown restores the prior verification level automatically.",
            inline=False,
        )
        return em

    async def overview_embed(self, guild_id: int) -> discord.Embed:
        em = green_embed(title="Lucent Configuration", timestamp=True)
        automod = await self.protection.automod(guild_id)
        antialt = await self.protection.antialt(guild_id)
        rows = await self.repo.list_all(guild_id)
        panels = await self.tickets.list_panels(guild_id)
        logs = await self.logs.get(guild_id)
        tier = await self.tier(guild_id)
        counts = await self.usage_counts(guild_id)
        enabled_modules = [
            module.replace("_", " ")
            for module in ALL_MODULES
            if (automod.get(module) or {}).get("enabled")
        ]
        log_channel_id = logs.get("log_channel_id")
        log_channel = (
            self.bot.get_channel(int(log_channel_id))
            if log_channel_id is not None
            else None
        )
        active_workflows = sum(bool(row.get("enabled")) for row in rows)
        em.description = "Pick a configuration area from the menu below."
        notice = _content_notice(self.bot)
        if notice:
            em.description += "\n" + notice
        em.add_field(name="Plan", value=_plan_line(tier), inline=False)
        em.add_field(
            name="Safety",
            value=f"AutoMod: `{'on' if automod.get('enabled') else 'off'}`\n"
            f"Modules: `{', '.join(enabled_modules) or 'none'}`\n"
            f"Anti-Alt: `{'on' if antialt.get('enabled') else 'off'}` · age `{antialt.get('min_age', 7)}d`\n"
            f"Join-rate: `{'on' if (automod.get('join_rate') or {}).get('enabled') else 'off'}`",
            inline=True,
        )
        em.add_field(
            name="Workflows",
            value=f"{active_workflows} active / {len(rows)} total",
            inline=True,
        )
        em.add_field(
            name="Ticket panels",
            value="\n".join(
                f"`{row['name']}` · {'enabled' if row['enabled'] else 'disabled'}"
                for row in panels[:5]
            )
            or "None configured",
            inline=True,
        )
        channel_value = getattr(log_channel, "mention", None) or (
            f"`{logs['log_channel_id']}`" if logs.get("log_channel_id") else "not set"
        )
        em.add_field(
            name="Logging",
            value=f"Channel: {channel_value}\nEvents: `{', '.join(logs.get('log_modules') or []) or 'none'}`",
            inline=True,
        )
        em.add_field(
            name="Moderation defaults",
            value=f"Warn thresholds: `{len(automod.get('thresholds') or [])}`\nWarn decay: `{automod.get('warn_decay_days', 0)} days`",
            inline=True,
        )
        em.add_field(
            name="Workflow limits",
            value=f"{_usage(Limit.WORKFLOWS_ACTIVE, tier, active_workflows)} active · {_cap(Limit.WORKFLOWS_ACTIONS, tier)} actions/workflow",
            inline=True,
        )
        em.add_field(
            name="Usage & limits", value=_usage_lines(tier, counts), inline=False
        )
        return em

    @app_commands.command(name="setup", description="Open the interactive setup hub")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def setup_command(self, interaction: discord.Interaction) -> None:
        """Open the interactive configuration hub."""
        assert interaction.guild is not None
        perms = getattr(interaction.user, "guild_permissions", None)
        if perms is None or not perms.manage_guild:
            await interaction.response.send_message(
                embed=red_embed(description="You need Manage Server to use /setup."),
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        tier = await self.tier(interaction.guild.id)
        view = SetupHubView(self, interaction.guild.id, interaction.user.id, tier)
        await interaction.followup.send(
            embed=view.embed(),
            view=view,
            ephemeral=True,
        )

    @app_commands.command(
        name="view_setup", description="Review this server's configuration"
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def view_setup(self, interaction: discord.Interaction) -> None:
        """Browse the current configuration for this server."""
        assert interaction.guild is not None
        perms = getattr(interaction.user, "guild_permissions", None)
        if perms is None or not perms.manage_guild:
            await interaction.response.send_message(
                embed=red_embed(
                    description="You need Manage Server to use /view_setup."
                ),
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        await interaction.followup.send(
            embed=await self.overview_embed(interaction.guild.id),
            view=ViewSetupView(self, interaction.guild.id, interaction.user.id),
            ephemeral=True,
        )

    @commands.command(name="setup", hidden=True)
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def setup_prefix(self, ctx: Context) -> None:
        """Open the same setup hub from a mention command."""
        assert ctx.guild is not None
        tier = await self.tier(ctx.guild.id)
        view = SetupHubView(self, ctx.guild.id, ctx.author.id, tier)
        await ctx.send(embed=view.embed(), view=view)

    @commands.command(name="view_setup", hidden=True)
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def view_setup_prefix(self, ctx: Context) -> None:
        """Review the current server configuration."""
        assert ctx.guild is not None
        await ctx.send(
            embed=await self.overview_embed(ctx.guild.id),
            view=ViewSetupView(self, ctx.guild.id, ctx.author.id),
        )


async def setup(bot: Lucent) -> None:
    await bot.add_cog(Setup(bot))
