"""Anti-alt and automod command surfaces.

Contains the ``@Lucent antialt`` and ``@Lucent automod`` prefix command groups used
to configure safety thresholds, actions, and allowed roles or channels.
"""

from __future__ import annotations

from typing import Any

import discord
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
)
from services import get_protection
from services.protection import (
    ALL_MODULES,
    ANTIALT_LEVELS,
    CONTENT_MODULES,
    DEFAULT_ANTIALT,
    FREE_MODULES,
    MODULE_DESCRIPTIONS,
    PLUS_MODULES,
    PRO_ACTIONS,
    PRO_MODULES,
    ProtectionService,
    default_module_config,
    enabled_modules,
    module_defaults,
)
from utils.config import UPGRADE_URL
from utils.container import (
    container_view,
    green_view,
    make_container,
    normal_view,
    orange_view,
    red_view,
)
from utils.custom_checks import premium

LEVELS = ANTIALT_LEVELS


class LevelSelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(
                label=f"Level {lvl}  —  {name}",
                description=desc,
                value=str(lvl),
                emoji=emoji,
            )
            for lvl, (emoji, name, desc) in LEVELS.items()
        ]
        super().__init__(placeholder="Select a protection level…", options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        self.view.level = int(self.values[0])  # type: ignore
        await interaction.response.defer()


class SetupModal(discord.ui.Modal, title="Anti-Alt Setup"):
    min_age = discord.ui.TextInput(
        label="Minimum account age (days)",
        placeholder=f"e.g. {DEFAULT_ANTIALT['min_age']}  — accounts newer than this are flagged",
        default=str(DEFAULT_ANTIALT["min_age"]),
        min_length=1,
        max_length=4,
    )

    def __init__(self, view: "SetupWizardView"):
        super().__init__()
        self._view = view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            try:
                days = int(self.min_age.value)
                if days <= 0:
                    raise ValueError
            except ValueError:
                await interaction.response.send_message(
                    view=red_view(
                        description=f"{self._view.ctx.bot.no} Account age must be a positive integer."
                    ),
                    ephemeral=True,
                )
                return

            self._view.min_age = days
            await interaction.response.defer()
        except Exception:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    view=red_view(
                        description=f"{self._view.ctx.bot.no} An unexpected error occurred while setting the minimum account age."
                    ),
                    ephemeral=True,
                )


class RoleChoiceView(discord.ui.LayoutView):
    """Step 3: let the admin pick an existing role or create one."""

    def __init__(self, ctx: Context, container: discord.ui.Container):
        super().__init__(timeout=60)
        self.ctx = ctx
        self.role: discord.Role | None = None
        self.create_new = False
        self.cancelled = False

        self.auto_create_btn = discord.ui.Button(
            label="➕ Create 'Restricted' role", style=discord.ButtonStyle.primary
        )
        self.auto_create_btn.callback = self._auto_create

        self.cancel_btn = discord.ui.Button(
            label="Cancel", style=discord.ButtonStyle.danger
        )
        self.cancel_btn.callback = self._cancel

        self.confirm_btn = discord.ui.Button(
            label="✅ Confirm selected role", style=discord.ButtonStyle.success
        )
        self.confirm_btn.callback = self._confirm

        self.add_item(container)
        self.add_item(discord.ui.ActionRow(RoleSelect()))
        self.add_item(
            discord.ui.ActionRow(
                self.auto_create_btn, self.cancel_btn, self.confirm_btn
            )
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message(
                view=red_view(description=f"{self.ctx.bot.no} Not your menu."),
                ephemeral=True,
            )
            return False
        return True

    async def _auto_create(self, interaction: discord.Interaction):
        self.create_new = True
        self.stop()
        await interaction.response.defer()

    async def _cancel(self, interaction: discord.Interaction):
        self.cancelled = True
        self.stop()
        await interaction.response.defer()

    async def _confirm(self, interaction: discord.Interaction):
        if not self.role:
            return await interaction.response.send_message(
                view=red_view(
                    description=f"{self.ctx.bot.no} Please select a role first."
                ),
                ephemeral=True,
            )
        self.stop()
        await interaction.response.defer()


class RoleSelect(discord.ui.RoleSelect):
    def __init__(self):
        super().__init__(placeholder="Select an existing restricted role…")

    async def callback(self, interaction: discord.Interaction) -> None:
        self.view.role = self.values[0]  # type: ignore
        await interaction.response.defer()


class SetupWizardView(discord.ui.LayoutView):
    """Step 1+2: level + min age."""

    def __init__(self, ctx: Context, container: discord.ui.Container):
        super().__init__(timeout=120)
        self.ctx = ctx
        self.level = 0
        self.min_age = 7

        self.set_age_btn = discord.ui.Button(
            label="Set min account age →", style=discord.ButtonStyle.primary
        )
        self.set_age_btn.callback = self._set_age

        self.proceed_btn = discord.ui.Button(
            label="✅ Continue", style=discord.ButtonStyle.success
        )
        self.proceed_btn.callback = self._proceed

        self.cancel_btn = discord.ui.Button(
            label="Cancel", style=discord.ButtonStyle.danger
        )
        self.cancel_btn.callback = self._cancel

        self.add_item(container)
        self.add_item(discord.ui.ActionRow(LevelSelect()))
        self.add_item(
            discord.ui.ActionRow(self.set_age_btn, self.proceed_btn, self.cancel_btn)
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message(
                view=red_view(description=f"{self.ctx.bot.no} Not your menu."),
                ephemeral=True,
            )
            return False
        return True

    async def _set_age(self, interaction: discord.Interaction):
        if self.level == 0:
            return await interaction.response.send_message(
                view=red_view(
                    description=f"{self.ctx.bot.no} Pick a protection level first."
                ),
                ephemeral=True,
            )
        await interaction.response.send_modal(SetupModal(self))

    async def _proceed(self, interaction: discord.Interaction):
        if self.level == 0:
            return await interaction.response.send_message(
                view=red_view(
                    description=f"{self.ctx.bot.no} Pick a protection level first."
                ),
                ephemeral=True,
            )
        self.stop()
        await interaction.response.defer()

    async def _cancel(self, interaction: discord.Interaction):
        self.level = -1
        self.stop()
        await interaction.response.defer()


def _build_antialt_status_container(
    guild: discord.Guild,
    data: dict | None,
    bot_yes: str,
    bot_no: str,
) -> discord.ui.Container:
    enabled = data["enabled"] if data else False
    icon = bot_yes if enabled else bot_no

    fields: list[tuple[str, str]] = []
    if data:
        lvl_num = data.get("level", 0) or 0
        lvl_info = LEVELS.get(lvl_num, (None, "Not set", ""))
        role_id = data.get("restricted_role")
        role_str = f"<@&{role_id}>" if role_id else "`Not set`"
        fields.append(
            (
                "Protection Level",
                f"{lvl_info[0] or '❓'} Level {lvl_num} — {lvl_info[1]}",
            )
        )
        fields.append(("Min Account Age", f"`{data.get('min_age') or 7}` days"))
        fields.append(("Restricted Role", role_str))
    else:
        fields.append(("Not configured", "Run `@Lucent antialt enable` to set up."))

    fields.append(
        (
            "Levels",
            "\n".join(
                f"{emoji} **Level {n}** — {name}: {desc}"
                for n, (emoji, name, desc) in LEVELS.items()
            ),
        )
    )
    return make_container(
        title="<:raidreport:1268857575919714376>  Anti-Alt Configuration",
        description=(
            f"**Status:** {icon} {'Enabled' if enabled else 'Disabled'}\n"
            f"**Server:** {guild.name}"
        ),
        fields=fields,
        thumbnail_url=guild.icon.url if guild.icon else None,
        timestamp=True,
    )


class AntiAlts(Cog, emoji=1268851128548724756):
    """Configure the Anti-Alt / Anti-Raid system."""

    def __init__(self, bot: Lucent):
        self.bot = bot
        self.protection: ProtectionService = get_protection(bot)

    def _clear_cache(self, guild_id: int) -> None:
        self.protection.invalidate(guild_id)

    async def _get_data(self, guild_id: int) -> dict | None:
        if not await self.protection.is_configured(guild_id, "antialt"):
            return None
        return await self.protection.antialt(guild_id)

    async def _refresh_data(self, guild_id: int) -> dict | None:
        """Clear cache then re-fetch."""
        self.protection.invalidate(guild_id)
        return await self._get_data(guild_id)

    @commands.hybrid_group(fallback="overview", with_app_command=False)
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @commands.bot_has_permissions(manage_guild=True)
    async def antialt(self, ctx: Context):
        """Anti-Alt configuration hub."""

        if not ctx.guild:
            return

        data = await self._get_data(ctx.guild.id)
        await ctx.send(
            view=container_view(
                _build_antialt_status_container(
                    ctx.guild, data, self.bot.yes, self.bot.no
                )
            )
        )

    @antialt.command(name="enable")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @commands.bot_has_permissions(manage_guild=True)
    async def antialt_enable(self, ctx: Context):
        """Interactively enable and configure the Anti-Alt system."""

        if not ctx.guild or not self.bot.db:
            return

        data = await self._get_data(ctx.guild.id)
        enabled = data["enabled"] if data else False

        if enabled:
            return await ctx.send(
                view=orange_view(
                    description=f"{self.bot.no} Anti-Alt is already enabled. Use `@Lucent antialt disable` first."
                )
            )

        wizard_container = make_container(
            title="Anti-Alt Setup (1/2)",
            description=(
                "**Select a protection level** and optionally set the minimum account age.\n\n"
                + "\n".join(
                    f"{emoji} **Level {n} — {name}:** {desc}"
                    for n, (emoji, name, desc) in LEVELS.items()
                )
            ),
        )
        wizard = SetupWizardView(ctx, wizard_container)
        msg = await ctx.send(view=wizard)
        await wizard.wait()

        if wizard.level not in LEVELS:
            return await msg.edit(
                view=red_view(description=f"{self.bot.no} Setup cancelled.")
            )

        role_container = make_container(
            title="Anti-Alt Setup (2/2)",
            description=(
                f"**Level:** {LEVELS[wizard.level][0]} Level {wizard.level} — {LEVELS[wizard.level][1]}\n"
                f"**Min Age:** {wizard.min_age} days\n\n"
                "Now select the **restricted role** (used for Level 1 restrict action), "
                "or let the bot create one automatically."
            ),
        )
        role_view = RoleChoiceView(ctx, role_container)
        await msg.edit(view=role_view)
        await role_view.wait()

        if role_view.cancelled or (
            not role_view.create_new and role_view.role is None
        ):
            return await msg.edit(
                view=red_view(description=f"{self.bot.no} Setup cancelled.")
            )

        restricted_role: discord.Role | None = role_view.role
        if restricted_role is not None:
            me = ctx.guild.me
            if restricted_role.is_default() or restricted_role.managed:
                return await msg.edit(
                    view=red_view(
                        description=f"{self.bot.no} {restricted_role.mention} cannot be used as the restricted role."
                    )
                )
            if (
                ctx.author.id != ctx.guild.owner_id
                and isinstance(ctx.author, discord.Member)
                and restricted_role >= ctx.author.top_role
            ):
                return await msg.edit(
                    view=red_view(
                        description=f"{self.bot.no} {restricted_role.mention} is at or above your highest role."
                    )
                )
            if me is not None and restricted_role >= me.top_role:
                return await msg.edit(
                    view=red_view(
                        description=f"{self.bot.no} {restricted_role.mention} is at or above my highest role."
                    )
                )

        if role_view.create_new:
            me = ctx.guild.me
            if (
                me is None
                or not me.guild_permissions.manage_roles
                or not me.guild_permissions.manage_channels
            ):
                return await msg.edit(
                    view=red_view(
                        description=f"{self.bot.no} I need **Manage Roles** and **Manage Channels** permissions to create and configure the Restricted role."
                    )
                )
            await msg.edit(
                view=orange_view(description="Creating the Restricted role…"),
            )
            try:
                restricted_role = await ctx.guild.create_role(
                    name="Restricted",
                    color=discord.Color.from_str("#818386"),
                    reason="Lucent Anti-Alt setup",
                )
                for channel in ctx.guild.channels:
                    try:
                        await channel.set_permissions(
                            restricted_role,
                            send_messages=False,
                            add_reactions=False,
                            speak=False,
                            reason="Lucent Anti-Alt: Restricted role setup",
                        )
                    except discord.HTTPException:
                        pass
            except discord.HTTPException:
                return await msg.edit(
                    view=red_view(
                        description=f"{self.bot.no} Failed to create the Restricted role. Please create one manually and run setup again."
                    ),
                )

        await self.protection.set_antialt(
            ctx.guild.id,
            {
                "enabled": True,
                "min_age": wizard.min_age,
                "restricted_role": restricted_role.id if restricted_role else None,
                "level": wizard.level,
            },
        )
        self._clear_cache(ctx.guild.id)

        await msg.edit(
            view=green_view(
                title=f"{self.bot.yes}  Anti-Alt Enabled",
                description="Your configuration:",
                fields=[
                    (
                        "Level",
                        f"{LEVELS[wizard.level][0]} Level {wizard.level} — {LEVELS[wizard.level][1]}",
                    ),
                    ("Min Age", f"`{wizard.min_age}` days"),
                    (
                        "Role",
                        restricted_role.mention if restricted_role else "`None`",
                    ),
                ],
                timestamp=True,
            ),
        )

    @antialt.command(name="disable")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def antialt_disable(self, ctx: Context):
        """Disable the Anti-Alt system."""

        if not ctx.guild or not self.bot.db:
            return

        data = await self._get_data(ctx.guild.id)
        if not data or not data["enabled"]:
            return await ctx.send(
                view=orange_view(
                    description=f"{self.bot.no} Anti-Alt is already disabled."
                )
            )

        await self.protection.update(
            ctx.guild.id, "antialt", lambda cfg: cfg.__setitem__("enabled", False)
        )
        self._clear_cache(ctx.guild.id)
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Anti-Alt has been **disabled**."
            )
        )

    @antialt.command(name="minage")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def antialt_minage(self, ctx: Context, days: int):
        """Change the minimum account age threshold (in days)."""

        if not ctx.guild or not self.bot.db:
            return

        data = await self._get_data(ctx.guild.id)
        if not data or not data["enabled"]:
            return await ctx.send(
                view=red_view(description=f"{self.bot.no} Anti-Alt is not enabled.")
            )

        if not 1 <= days <= 36500:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Days must be between 1 and 36500."
                )
            )

        await self.protection.update(
            ctx.guild.id, "antialt", lambda cfg: cfg.__setitem__("min_age", days)
        )
        self._clear_cache(ctx.guild.id)
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Minimum account age updated to **{days}** day(s)."
            )
        )

    @antialt.command(name="level")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def antialt_level(self, ctx: Context, level: int):
        """Change the protection level (1, 2, or 3)."""

        if not ctx.guild or not self.bot.db:
            return

        data = await self._get_data(ctx.guild.id)
        if not data or not data["enabled"]:
            return await ctx.send(
                view=red_view(description=f"{self.bot.no} Anti-Alt is not enabled.")
            )

        if level not in LEVELS:
            return await ctx.send(
                view=red_view(description=f"{self.bot.no} Level must be 1, 2, or 3.")
            )

        await self.protection.update(
            ctx.guild.id, "antialt", lambda cfg: cfg.__setitem__("level", level)
        )
        self._clear_cache(ctx.guild.id)
        emoji, name, desc = LEVELS[level]
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Protection level updated to **{emoji} Level {level} — {name}**."
            )
        )

    @antialt.command(name="role")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def antialt_role(self, ctx: Context, role: discord.Role):
        """Change the restricted role."""

        if not ctx.guild or not self.bot.db:
            return

        if role.is_default() or role.managed:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} {role.mention} cannot be used as a restricted role."
                )
            )
        if (
            ctx.author != ctx.guild.owner
            and isinstance(ctx.author, discord.Member)
            and role >= ctx.author.top_role
        ):
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} {role.mention} is at or above your top role."
                )
            )
        if role >= ctx.guild.me.top_role:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} {role.mention} is at or above my top role."
                )
            )

        data = await self._get_data(ctx.guild.id)
        if not data or not data["enabled"]:
            return await ctx.send(
                view=red_view(description=f"{self.bot.no} Anti-Alt is not enabled.")
            )

        await self.protection.update(
            ctx.guild.id,
            "antialt",
            lambda cfg: cfg.__setitem__("restricted_role", role.id),
        )
        self._clear_cache(ctx.guild.id)
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Restricted role updated to {role.mention}."
            )
        )

    @antialt.command(name="status")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def antialt_status(self, ctx: Context):
        """Show the current Anti-Alt configuration."""

        if not ctx.guild:
            return

        data = await self._get_data(ctx.guild.id)
        await ctx.send(
            view=container_view(
                _build_antialt_status_container(
                    ctx.guild, data, self.bot.yes, self.bot.no
                )
            )
        )


class ModuleToggleSelect(discord.ui.Select):
    def __init__(
        self,
        cfg: dict,
        mode: str,
        available: list[str],
        *,
        can_read_message_content: bool = True,
    ):
        options = [
            discord.SelectOption(
                label=m.replace("_", " ").title(),
                description=(
                    "Unavailable: requires Message Content"
                    if m in CONTENT_MODULES and not can_read_message_content
                    else MODULE_DESCRIPTIONS.get(m, "")
                )[:100],
                value=m,
                default=_mod_active(cfg, m),
            )
            for m in available
        ]
        super().__init__(
            placeholder=f"Select modules to {mode}…",
            min_values=1,
            max_values=len(options),
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        self.view.selected_modules = self.values  # type: ignore
        await interaction.response.defer()


class ModuleToggleView(discord.ui.LayoutView):
    def __init__(
        self,
        ctx: Context,
        cfg: dict,
        mode: str,
        available: list[str],
        *,
        can_read_message_content: bool = True,
        on_confirm,
        container: discord.ui.Container,
    ):
        super().__init__(timeout=60)
        self.ctx = ctx
        self.mode = mode
        self.cfg = cfg
        self.on_confirm = on_confirm
        self.selected_modules: list[str] = [
            module for module in available if _mod_active(cfg, module)
        ]
        self.cancelled = False
        self.selector = ModuleToggleSelect(
            cfg,
            mode,
            available,
            can_read_message_content=can_read_message_content,
        )
        self.confirm_btn = discord.ui.Button(
            label="Confirm", style=discord.ButtonStyle.success
        )
        self.confirm_btn.callback = self._confirm
        self.cancel_btn = discord.ui.Button(
            label="Cancel", style=discord.ButtonStyle.danger
        )
        self.cancel_btn.callback = self._cancel

        self.add_item(container)
        self.add_item(discord.ui.ActionRow(self.selector))
        self.add_item(discord.ui.ActionRow(self.confirm_btn, self.cancel_btn))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message(
                view=red_view(description=f"{self.ctx.bot.no} Not your menu."),
                ephemeral=True,
            )
            return False
        return True

    async def _confirm(self, interaction: discord.Interaction):
        self.selected_modules = list(self.selector.values or self.selected_modules)
        if not self.selected_modules:
            return await interaction.response.send_message(
                view=red_view(
                    description=f"{self.ctx.bot.no} Select at least one module first."
                ),
                ephemeral=True,
            )
        await interaction.response.defer()
        await self.on_confirm(interaction, self.selected_modules, self.cfg, self.mode)
        self.stop()

    async def _cancel(self, interaction: discord.Interaction):
        self.cancelled = True
        self.selected_modules = []
        self.stop()
        await interaction.response.edit_message(
            view=red_view(
                description=f"{self.ctx.bot.no} Cancelled - no changes made."
            ),
        )


class ThresholdActionSelect(discord.ui.Select):
    def __init__(self, is_pro: bool):
        options = [
            discord.SelectOption(
                label="Timeout",
                value="timeout",
                description="Temporarily time out the user",
            ),
            discord.SelectOption(
                label="Kick", value="kick", description="Kick the user"
            ),
            discord.SelectOption(
                label="Ban", value="ban", description="Permanently ban the user"
            ),
        ]
        if is_pro:
            options += [
                discord.SelectOption(
                    label="Temp Ban",
                    value="tempban",
                    description="Ban for N days then unban  [Pro]",
                ),
                discord.SelectOption(
                    label="Add Role",
                    value="role_add",
                    description="Assign a role to the user  [Pro]",
                ),
                discord.SelectOption(
                    label="Remove Role",
                    value="role_remove",
                    description="Remove a role from the user  [Pro]",
                ),
            ]
        super().__init__(placeholder="Select an action…", options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        self.view.action = self.values[0]  # type: ignore
        await interaction.response.defer()


class ThresholdModal(discord.ui.Modal, title="Add Warn Threshold"):
    warn_count = discord.ui.TextInput(
        label="Warn count that triggers this action",
        placeholder="e.g. 3",
        min_length=1,
        max_length=4,
    )
    duration = discord.ui.TextInput(
        label="Duration in seconds (timeout only)",
        placeholder="e.g. 3600  —  leave blank otherwise",
        required=False,
        max_length=10,
    )
    unban_days = discord.ui.TextInput(
        label="Unban after N days (tempban only)",
        placeholder="e.g. 7",
        required=False,
        max_length=4,
    )
    role_id = discord.ui.TextInput(
        label="Role ID (role_add / role_remove only)",
        placeholder="e.g. 123456789012345678",
        required=False,
        max_length=22,
    )

    def __init__(self, view: "ThresholdBuilderView"):
        super().__init__()
        self._view = view

    async def on_submit(self, i: discord.Interaction) -> None:
        try:
            warns = int(self.warn_count.value.strip())
            if not 1 <= warns <= 1000:
                raise ValueError
        except ValueError:
            await i.response.send_message(
                view=red_view(
                    description=f"{self._view.ctx.bot.no} Warn count must be an integer between 1 and 1000."
                ),
                ephemeral=True,
            )
            return

        action = self._view.action or "kick"
        entry: dict = {"warns": warns, "action": action}
        if action == "timeout" and self.duration.value.strip():
            try:
                dur = int(self.duration.value.strip())
                if not 1 <= dur <= 2419200:
                    raise ValueError
                entry["duration"] = dur
            except ValueError:
                await i.response.send_message(
                    view=red_view(
                        description=f"{self._view.ctx.bot.no} Timeout duration must be 1–2419200 seconds (max 28 days)."
                    ),
                    ephemeral=True,
                )
                return
        elif action == "tempban" and self.unban_days.value.strip():
            try:
                days = int(self.unban_days.value.strip())
                if not 1 <= days <= 3650:
                    raise ValueError
                entry["unban_days"] = days
            except ValueError:
                await i.response.send_message(
                    view=red_view(
                        description=f"{self._view.ctx.bot.no} Unban days must be an integer between 1 and 3650."
                    ),
                    ephemeral=True,
                )
                return
        elif action in ("role_add", "role_remove"):
            raw_role = self.role_id.value.strip()
            if not raw_role.isdigit():
                await i.response.send_message(
                    view=red_view(
                        description=f"{self._view.ctx.bot.no} Provide a valid Role ID for `{action}`."
                    ),
                    ephemeral=True,
                )
                return
            rid = int(raw_role)
            guild = i.guild or self._view.ctx.guild
            role = guild.get_role(rid) if guild else None
            if role is None or role.is_default() or role.managed:
                await i.response.send_message(
                    view=red_view(
                        description=f"{self._view.ctx.bot.no} Role must exist in this server and not be @everyone or managed."
                    ),
                    ephemeral=True,
                )
                return
            bot_top = guild.me.top_role.position if guild and guild.me else -1
            if role.position >= bot_top:
                await i.response.send_message(
                    view=red_view(
                        description=f"{self._view.ctx.bot.no} That role is at or above my highest role."
                    ),
                    ephemeral=True,
                )
                return
            if (
                guild
                and isinstance(i.user, discord.Member)
                and i.user.id != guild.owner_id
                and role.position >= i.user.top_role.position
            ):
                await i.response.send_message(
                    view=red_view(
                        description=f"{self._view.ctx.bot.no} That role is at or above your highest role."
                    ),
                    ephemeral=True,
                )
                return
            entry["role_id"] = str(rid)

        self._view.thresholds = [
            t for t in self._view.thresholds if t["warns"] != warns
        ]
        self._view.thresholds.append(entry)
        self._view.action = None
        await i.response.send_message(
            view=green_view(
                description=f"{self._view.ctx.bot.yes} Added: **{warns} warns → {entry['action'].replace('_', ' ').title()}**"
            ),
            ephemeral=True,
        )


class ThresholdBuilderView(discord.ui.LayoutView):
    def __init__(
        self,
        ctx: Context,
        existing: list[dict],
        is_pro: bool,
        container: discord.ui.Container,
    ):
        super().__init__(timeout=120)
        self.ctx = ctx
        self.thresholds: list[dict] = list(existing)
        self.action: str | None = None
        self.saved: bool = False

        self.add_btn = discord.ui.Button(
            label="➕ Add threshold", style=discord.ButtonStyle.primary
        )
        self.add_btn.callback = self._add

        self.clear_btn = discord.ui.Button(
            label="🗑 Clear all", style=discord.ButtonStyle.danger
        )
        self.clear_btn.callback = self._clear

        self.save_btn = discord.ui.Button(
            label="✅ Save", style=discord.ButtonStyle.success
        )
        self.save_btn.callback = self._save

        self.add_item(container)
        self.add_item(discord.ui.ActionRow(ThresholdActionSelect(is_pro)))
        self.add_item(discord.ui.ActionRow(self.add_btn, self.clear_btn, self.save_btn))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message(
                view=red_view(description=f"{self.ctx.bot.no} Not your menu."),
                ephemeral=True,
            )
            return False
        return True

    async def _add(self, interaction: discord.Interaction):
        if not self.action:
            return await interaction.response.send_message(
                view=red_view(description=f"{self.ctx.bot.no} Select an action first."),
                ephemeral=True,
            )
        await interaction.response.send_modal(ThresholdModal(self))

    async def _clear(self, interaction: discord.Interaction):
        self.thresholds.clear()
        await interaction.response.send_message(
            view=green_view(description=f"{self.ctx.bot.yes} All thresholds cleared."),
            ephemeral=True,
        )

    async def _save(self, interaction: discord.Interaction):
        self.saved = True
        self.stop()
        await interaction.response.defer()


def _mod_active(cfg: dict, module: str) -> bool:
    val = cfg.get(module, {})
    if isinstance(val, bool):
        return val
    if isinstance(val, dict):
        return bool(val.get("enabled", False))
    return False


def _default_module_config(modules: tuple[str, ...] | list[str]) -> dict:
    return default_module_config(modules)


def _threshold_summary(thresholds: list[dict]) -> str:
    if not thresholds:
        return "None configured."

    lines = []

    for t in sorted(thresholds, key=lambda x: x["warns"]):
        action = t["action"].replace("_", " ").title()
        extras = []

        if "duration" in t:
            extras.append(f"{t['duration']}s")

        if "unban_days" in t:
            extras.append(f"unban {t['unban_days']}d")
        extra = f" ({', '.join(extras)})" if extras else ""
        lines.append(f"**{t['warns']} warns** → {action}{extra}")

    return "\n".join(lines)


async def _guild_tier(bot: Lucent, guild_id: int) -> Tier:
    """Tiers come from the bot's entitlement service, never a local cache."""

    service = getattr(bot, "entitlements", None)
    if service is None:
        return Tier.FREE
    return await service.tier_for(guild_id)


def _modules_for_tier(tier: Tier, can_read_content: bool) -> tuple[str, ...]:
    """Modules a guild can actually configure, after tier and intent gates."""
    return tuple(
        module
        for module in ALL_MODULES
        if not (module in CONTENT_MODULES and not can_read_content)
        and tier >= ProtectionService.required_tier(module)
    )


def _build_automod_status_container(
    guild: discord.Guild,
    enabled: bool,
    module_config: dict,
    tier: Tier,
    bot_yes: str,
    bot_no: str,
    can_read_message_content: bool = True,
    extra_fields: list[tuple[str, str]] | None = None,
) -> discord.ui.Container:
    tier_label = plan(tier).name
    module_cap = limit_for_tier(Limit.AUTOMOD_MODULES, tier)
    active_count = len(enabled_modules(module_config))
    limit_line = (
        f"\n**Active Modules:** {active_count} / {module_cap}"
        if module_cap is not None
        else ""
    )

    def module_line(module: str, locked: bool = False) -> str:
        if module in CONTENT_MODULES and not can_read_message_content:
            marker = "⚠️"
        elif locked:
            marker = "🔒"
        else:
            marker = bot_yes if _mod_active(module_config, module) else bot_no
        label = module.replace("_", " ").title()
        if module in CONTENT_MODULES and not can_read_message_content:
            label += " (unavailable)"
        return f"{marker} `{label}`"

    free_lines = [module_line(module) for module in FREE_MODULES]
    plus_lines = [
        module_line(module, locked=tier < minimum_tier(Feature.AUTOMOD_MODULES))
        for module in PLUS_MODULES
    ]
    pro_lines = [
        module_line(module, locked=tier < minimum_tier(Feature.PROTECTION_LOCKDOWN))
        for module in PRO_MODULES
    ]

    fields: list[tuple[str, str]] = [
        ("Free Modules", "\n".join(free_lines)),
        ("Plus Modules", "\n".join(plus_lines)),
        ("Pro Modules", "\n".join(pro_lines)),
    ]

    thresholds: list[dict] = sorted(
        module_config.get("thresholds", []), key=lambda t: t["warns"]
    )
    threshold_cap = limit_for_tier(Limit.AUTOMOD_THRESHOLDS, tier)
    shown = thresholds[:threshold_cap] if threshold_cap is not None else thresholds
    t_text = _threshold_summary(shown)

    if threshold_cap is not None and len(thresholds) > threshold_cap:
        t_text += f"\n🔒 Additional thresholds require **{plan(Tier.PLUS).name}**"

    fields.append(("Warn Thresholds", t_text))

    overrides: dict = module_config.get("overrides", {})
    if tier >= minimum_tier(Feature.AUTOMOD_ADVANCED_SETTINGS) and overrides:
        lines = [
            f"<#{cid}>: {len(mods)} override(s)"
            for cid, mods in list(overrides.items())[:5]
        ]
        fields.append(("Channel Overrides", "\n".join(lines)))

    elif tier < minimum_tier(Feature.AUTOMOD_ADVANCED_SETTINGS):
        fields.append(("Channel Overrides", f"🔒 Requires **{plan(Tier.PLUS).name}**"))

    decay = module_config.get("warn_decay_days")

    if tier >= minimum_tier(Feature.AUTOMOD_DECAY):
        fields.append(
            (
                "Warn Decay",
                f"Warns older than `{decay}` days don't count" if decay else "Disabled",
            )
        )
    else:
        fields.append(("Warn Decay", f"🔒 Requires **{plan(Tier.PRO).name}**"))

    if extra_fields:
        fields.extend(extra_fields)

    return make_container(
        title="<:wrench:1268855253768339476>  AutoMod Configuration",
        description=(
            f"**Status:** {f'{bot_yes} Enabled' if enabled else f'{bot_no} Disabled'}\n"
            f"**Plan:** {tier_label}\n"
            f"**Server:** {guild.name}"
            f"{limit_line}"
        ),
        fields=fields,
        thumbnail_url=guild.icon.url if guild.icon else None,
        timestamp=True,
    )


class AutoModeration(Cog, emoji=1268880500248936491):
    """Configure the AutoMod system for your server."""

    def __init__(self, bot: Lucent):
        self.bot = bot
        self.protection: ProtectionService = get_protection(bot)

    def _clear_cache(self, guild_id: int) -> None:
        self.protection.invalidate(guild_id)

    async def _get_row(self, guild_id: int) -> dict:
        if not await self.protection.is_configured(guild_id, "automod"):
            return {}
        config = await self.protection.automod(guild_id)
        return {"enabled": config["enabled"], "config": config}

    async def _upsert_config(
        self, guild_id: int, cfg: dict, *, enabled: bool | None = None
    ) -> None:
        def mutate(config: dict[str, Any]) -> None:
            config.update(cfg)
            if enabled is not None:
                config["enabled"] = enabled

        await self.protection.update(guild_id, "automod", mutate)
        self._clear_cache(guild_id)

    @commands.hybrid_group(fallback="overview", with_app_command=False)
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def automod(self, ctx: Context):
        """AutoMod configuration hub."""

        if not ctx.guild:
            return

        row = await self._get_row(ctx.guild.id)
        enabled = row.get("enabled", False)
        module_config = row.get("config") or {}
        tier = await _guild_tier(self.bot, ctx.guild.id)

        container = _build_automod_status_container(
            ctx.guild,
            enabled,
            module_config,
            tier,
            self.bot.yes,
            self.bot.no,
            can_read_message_content=True,
            extra_fields=[
                (
                    "Commands",
                    (
                        "`@Lucent automod` — full configuration summary\n"
                        "`@Lucent automod enable` / `disable` — toggle system\n"
                        "`@Lucent automod enable <module>` — enable a module  **[Plus: unlimited / Free: 1]**\n"
                        "`@Lucent automod disable <module>` — disable a module\n"
                        "`@Lucent automod modules` — bulk module manager  **[Plus]**\n"
                        "`@Lucent automod thresholds` — warn thresholds  **[Plus: unlimited / Free: 1]**\n"
                        "`@Lucent automod override #ch module on/off` — per-channel override  **[Plus]**\n"
                        "`@Lucent automod settings module key value` — tweak settings  **[Plus]**\n"
                        "`@Lucent automod decay <days>` — warn decay  **[Pro]**"
                    ),
                ),
                (
                    "Availability",
                    (
                        "Metadata-based protection works on every plan. Content scanners "
                        "(banned words, caps, invites, emoji, zalgo, scam links, line and "
                        "character repeats) are available according to your server's plan. "
                        f"[Compare plans]({UPGRADE_URL})."
                    ),
                ),
            ],
        )
        await ctx.send(view=container_view(container))

    @automod.command(name="enable")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def automod_enable(self, ctx: Context, module: str | None = None):
        """Enable the AutoMod system, or a specific module."""

        if not ctx.guild or not self.bot.db:
            return

        if module is None:
            row = await self._get_row(ctx.guild.id)
            config_data: dict = dict(row.get("config") or {})

            tier = await _guild_tier(self.bot, ctx.guild.id)
            configurable = _modules_for_tier(tier, True)
            module_cap = limit_for_tier(Limit.AUTOMOD_MODULES, tier)
            if module_cap is not None:
                active = enabled_modules(config_data)
                chosen: str | None = None
                if not active and configurable:
                    chosen = configurable[0]
                    entry = config_data.get(chosen, {})
                    default_entry = _default_module_config((chosen,))[chosen]
                    config_data[chosen] = (
                        {**default_entry, **entry}
                        if isinstance(entry, dict)
                        else default_entry
                    )
                await self._upsert_config(ctx.guild.id, config_data, enabled=True)
                note = (
                    f" Enabled `{chosen.replace('_', ' ').title()}` "
                    f"({plan(tier).name} limit: {module_cap} active module)."
                    if chosen
                    else ""
                )
                return await ctx.send(
                    view=green_view(
                        description=f"{self.bot.yes} AutoMod **enabled**.{note}"
                    )
                )

            for mod, default_entry in _default_module_config(configurable).items():
                entry = config_data.get(mod, {})
                if isinstance(entry, dict):
                    config_data[mod] = {**default_entry, **entry}
                else:
                    config_data[mod] = default_entry

            await self._upsert_config(ctx.guild.id, config_data, enabled=True)
            return await ctx.send(
                view=green_view(description=f"{self.bot.yes} AutoMod **enabled**.")
            )

        module = module.lower()
        if module not in ALL_MODULES:
            return await ctx.send(
                view=red_view(
                    description=(
                        f"{self.bot.no} `{module}` is not a valid module.\n"
                        f"**Free:** {', '.join(f'`{m}`' for m in FREE_MODULES)}\n"
                        f"**Plus:** {', '.join(f'`{m}`' for m in PLUS_MODULES)}\n"
                        f"**Pro:** {', '.join(f'`{m}`' for m in PRO_MODULES)}"
                    )
                )
            )

        tier = await _guild_tier(self.bot, ctx.guild.id)
        required = self.protection.required_tier(module)
        if tier < required:
            return await ctx.send(
                view=orange_view(
                    description=(
                        f"{self.bot.no} `{module.replace('_', ' ').title()}` requires "
                        f"**{plan(required).name}** or higher. "
                        f"[Compare plans]({UPGRADE_URL})."
                    )
                )
            )

        row = await self._get_row(ctx.guild.id)
        cfg: dict = dict(row.get("config") or {})
        module_cap = limit_for_tier(Limit.AUTOMOD_MODULES, tier)
        if module_cap is not None and not _mod_active(cfg, module):
            active = enabled_modules(cfg)
            if len(active) >= module_cap:
                return await ctx.send(
                    view=orange_view(
                        description=(
                            f"{self.bot.no} {quota_message(Limit.AUTOMOD_MODULES, tier, used=len(active))}\n"
                            "Disable an active module first with `@Lucent automod disable <module>`, "
                            f"or [compare plans]({UPGRADE_URL})."
                        )
                    )
                )

        entry = cfg.get(module, {})
        cfg[module] = {**(entry if isinstance(entry, dict) else {}), "enabled": True}

        await self._upsert_config(ctx.guild.id, cfg)
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} `{module.replace('_', ' ').title()}` **enabled**."
            )
        )

    @automod.command(name="disable")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def automod_disable(self, ctx: Context, module: str | None = None):
        """Disable the AutoMod system, or a specific module."""

        if not ctx.guild or not self.bot.db:
            return

        if module is None:
            await self._upsert_config(ctx.guild.id, {}, enabled=False)
            return await ctx.send(
                view=green_view(description=f"{self.bot.yes} AutoMod **disabled**.")
            )

        module = module.lower()
        if module not in ALL_MODULES:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} `{module}` is not a valid module."
                )
            )

        row = await self._get_row(ctx.guild.id)
        cfg: dict = dict(row.get("config") or {})
        entry = cfg.get(module, {})
        cfg[module] = {**(entry if isinstance(entry, dict) else {}), "enabled": False}
        await self._upsert_config(ctx.guild.id, cfg)
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} `{module.replace('_', ' ').title()}` **disabled**."
            )
        )

    @automod.command(name="modules")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @premium(Feature.AUTOMOD_MODULES)
    async def automod_modules(self, ctx: Context, mode: str = "enable"):
        """Bulk interactive module manager.  [Plus]"""

        if not ctx.guild:
            return

        mode = mode.lower()
        if mode not in ("enable", "disable"):
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Mode must be `enable` or `disable`."
                )
            )

        tier = await _guild_tier(self.bot, ctx.guild.id)
        available = list(_modules_for_tier(tier, True))
        if not available:
            return await ctx.send(
                view=orange_view(
                    description=f"{self.bot.no} No configurable modules are available for this tier."
                )
            )
        row = await self._get_row(ctx.guild.id)
        cfg: dict = dict(row.get("config") or {})

        async def _save_modules(
            interaction: discord.Interaction,
            selected_modules: list[str],
            current_cfg: dict,
            current_mode: str,
        ) -> None:
            for mod in selected_modules:
                entry = current_cfg.get(mod, {})
                current_cfg[mod] = {
                    **(entry if isinstance(entry, dict) else {}),
                    "enabled": current_mode == "enable",
                }

            await self._upsert_config(ctx.guild.id, current_cfg)  # type: ignore
            changed = ", ".join(
                f"`{m.replace('_', ' ').title()}`" for m in selected_modules
            )
            await interaction.edit_original_response(
                view=green_view(
                    description=f"{self.bot.yes} {current_mode.title()}d: {changed}"
                ),
            )

        view = ModuleToggleView(
            ctx,
            cfg,
            mode,
            available,
            can_read_message_content=True,
            on_confirm=_save_modules,
            container=make_container(
                title="Module Manager",
                description=f"Select modules to **{mode}**, then click **Confirm**.",
            ),
        )
        await ctx.send(view=view)

    @automod.command(name="thresholds", aliases=["threshold"])
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def automod_thresholds(self, ctx: Context):
        """
        Manage warn → action thresholds.
        Free: 1 threshold · Plus: unlimited · Pro: adds Temp Ban, Add/Remove Role
        """

        if not ctx.guild:
            return

        tier = await _guild_tier(self.bot, ctx.guild.id)
        row = await self._get_row(ctx.guild.id)
        cfg: dict = dict(row.get("config") or {})
        existing = cfg.get("thresholds", [])
        is_pro = tier >= minimum_tier(Feature.MODERATION_TEMPBAN)
        is_plus = limit_for_tier(Limit.AUTOMOD_THRESHOLDS, tier) is None

        upsell = ""
        if not is_plus:
            upsell = (
                f"\n\n⭐ **{plan(Tier.PLUS).name}** unlocks unlimited stacked thresholds.\n"
                f"💎 **{plan(Tier.PRO).name}** unlocks Temp Ban, Add/Remove Role actions."
            )
        elif not is_pro:
            upsell = f"\n\n💎 **{plan(Tier.PRO).name}** unlocks Temp Ban, Add Role, Remove Role actions."

        builder_container = make_container(
            title="Warn Threshold Builder",
            description=(
                "**Current thresholds:**\n" + _threshold_summary(existing) + "\n\n"
                "1. Pick an **action** from the dropdown\n"
                "2. Click **➕ Add threshold** and fill in the warn count\n"
                "3. Repeat to stack multiple thresholds\n"
                "4. Click **✅ Save** when done" + upsell
            ),
        )
        view = ThresholdBuilderView(ctx, existing, is_pro, builder_container)
        msg = await ctx.send(view=view)
        await view.wait()

        if not view.saved:
            return await msg.edit(
                view=orange_view(
                    description=f"{self.bot.no} Threshold builder timed out — no changes saved."
                )
            )

        new_thresholds = view.thresholds

        threshold_cap = limit_for_tier(Limit.AUTOMOD_THRESHOLDS, tier)
        if threshold_cap is not None and len(new_thresholds) > threshold_cap:
            new_thresholds = sorted(new_thresholds, key=lambda t: t["warns"])[
                :threshold_cap
            ]
            await ctx.send(
                view=orange_view(
                    description=(
                        f"{self.bot.no} {quota_message(Limit.AUTOMOD_THRESHOLDS, tier)}\n"
                        "Only the lowest thresholds were saved. "
                        f"[Compare plans]({UPGRADE_URL})."
                    )
                )
            )

        if not is_pro:
            for t in new_thresholds:
                original_action = t.get("action")
                if original_action in PRO_ACTIONS:
                    t["action"] = "kick"
                    await ctx.send(
                        view=orange_view(
                            description=(
                                f"{self.bot.no} `{original_action}` requires "
                                f"**{plan(Tier.PRO).name}** — replaced with `kick`. "
                                f"[Compare plans]({UPGRADE_URL}) to use Temp Ban, "
                                "Add Role, or Remove Role."
                            )
                        )
                    )

        cfg["thresholds"] = new_thresholds
        await self._upsert_config(ctx.guild.id, cfg)
        await msg.edit(
            view=green_view(
                title=f"{self.bot.yes} Thresholds Saved",
                description=_threshold_summary(new_thresholds)
                or "All thresholds cleared.",
            ),
        )

    @automod.command(name="override")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @premium(Feature.AUTOMOD_ADVANCED_SETTINGS)
    async def automod_override(
        self,
        ctx: Context,
        channel: discord.TextChannel,
        module: str,
        state: str,
    ):
        """
        Override a module for one channel.  [Plus]
        Example: `@Lucent automod override #resources message_spam off`
        """

        if not ctx.guild:
            return

        if channel.guild.id != ctx.guild.id:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Channel must be in this server."
                )
            )

        module = module.lower()
        state = state.lower()

        if module not in ALL_MODULES:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} `{module}` is not a valid module."
                )
            )
        if state not in ("on", "off", "enable", "disable"):
            return await ctx.send(
                view=red_view(description=f"{self.bot.no} State must be `on` or `off`.")
            )

        enabled = state in ("on", "enable")
        row = await self._get_row(ctx.guild.id)
        cfg: dict = dict(row.get("config") or {})
        overrides = cfg.get("overrides", {})
        ch_cfg = overrides.get(str(channel.id), {})
        ch_cfg[module] = {"enabled": enabled}
        overrides[str(channel.id)] = ch_cfg
        cfg["overrides"] = overrides

        await self._upsert_config(ctx.guild.id, cfg)
        await ctx.send(
            view=green_view(
                description=(
                    f"{self.bot.yes} `{module.replace('_', ' ').title()}` "
                    f"{'enabled' if enabled else 'disabled'} in {channel.mention}."
                )
            )
        )

    @automod.command(name="settings")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @premium(Feature.AUTOMOD_ADVANCED_SETTINGS)
    async def automod_settings(
        self, ctx: Context, module: str, setting: str, *, value: str
    ):
        """
        Tweak a setting for a specific module.  [Plus]

        Examples:
        `@Lucent automod settings message_spam window_seconds 8`
        `@Lucent automod settings mass_mentions threshold 5`
        `@Lucent automod settings join_rate threshold 8`  [Pro]
        `@Lucent automod settings join_rate window_seconds 20`  [Pro]
        `@Lucent automod settings join_rate lockdown_minutes 10`  [Pro]
        `@Lucent automod settings default_avatar action kick`

        Content-reading modules such as `all_caps`, `emoji_spam` and `invites`
        are active when Message Content Intent is enabled.
        """

        if not ctx.guild:
            return

        module = module.lower()
        if module not in ALL_MODULES:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} `{module}` is not a valid module."
                )
            )
        # A module's own tier can be higher than the command's Plus gate
        # (join_rate is Pro), and PRO_SETTINGS adds setting-specific gates.
        required = self.protection.required_tier(module, setting)
        if required > minimum_tier(Feature.AUTOMOD_ADVANCED_SETTINGS):
            tier = await _guild_tier(self.bot, ctx.guild.id)
            if tier < required:
                return await ctx.send(
                    view=orange_view(
                        description=(
                            f"{self.bot.no} `{module} {setting}` requires the "
                            f"**{plan(required).name}** plan. "
                            f"[Compare plans]({UPGRADE_URL})"
                        )
                    )
                )

        supported_settings = set(module_defaults(module))
        if setting not in supported_settings:
            names = ", ".join(f"`{k}`" for k in sorted(supported_settings)) or "none"
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Unsupported setting `{setting}` for `{module}`. Allowed: {names}."
                )
            )
        row = await self._get_row(ctx.guild.id)
        cfg: dict = dict(row.get("config") or {})
        entry: dict = cfg.get(module, {})

        if not isinstance(entry, dict):
            entry = {"enabled": bool(entry)}

        if module == "banned_words" and setting == "words":
            words = [part.strip()[:100] for part in value.split(",") if part.strip()]
            if not words or len(words) > 100:
                return await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} Provide 1–100 comma-separated words."
                    )
                )
            entry["words"] = sorted(set(entry.get("words", []) + words))[:100]
        elif setting == "whitelist":
            clean_value = value.strip()[:100]
            if not clean_value:
                return await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} Whitelist value cannot be empty."
                    )
                )
            wl: list = list(entry.get("whitelist", []))
            if clean_value not in wl:
                if len(wl) >= 100:
                    return await ctx.send(
                        view=red_view(
                            description=f"{self.bot.no} Whitelist cannot exceed 100 entries."
                        )
                    )
                wl.append(clean_value)
            entry["whitelist"] = wl
        else:
            if value.lower() in ("true", "on", "yes"):
                entry[setting] = True
            elif value.lower() in ("false", "off", "no"):
                entry[setting] = False
            else:
                try:
                    entry[setting] = int(value)
                except ValueError:
                    try:
                        entry[setting] = float(value)
                    except ValueError:
                        entry[setting] = value

        cfg[module] = entry
        await self._upsert_config(ctx.guild.id, cfg)
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} `{module.replace('_', ' ').title()}` → `{setting}` = `{value}`."
            )
        )

    @automod.command(name="decay")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @premium(Feature.AUTOMOD_DECAY)
    async def automod_decay(self, ctx: Context, days: int):
        """
        Warns older than N days stop counting toward thresholds.  [Pro]
        Set to 0 to disable decay.
        """

        if not ctx.guild:
            return
        if not 0 <= days <= 3650:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Days must be between 0 and 3650."
                )
            )

        row = await self._get_row(ctx.guild.id)
        cfg: dict = dict(row.get("config") or {})

        if days == 0:
            cfg.pop("warn_decay_days", None)
            await self._upsert_config(ctx.guild.id, cfg)
            return await ctx.send(
                view=green_view(description=f"{self.bot.yes} Warn decay **disabled**.")
            )

        cfg["warn_decay_days"] = days
        await self._upsert_config(ctx.guild.id, cfg)
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Warns older than **{days}** days will no longer count toward thresholds."
            )
        )

    @automod.command(name="status")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def automod_status(self, ctx: Context):
        """Show the full AutoMod configuration for this server."""

        if not ctx.guild:
            return

        row = await self._get_row(ctx.guild.id)
        enabled = row.get("enabled", False)
        module_config = row.get("config") or {}
        tier = await _guild_tier(self.bot, ctx.guild.id)
        await ctx.send(
            view=container_view(
                _build_automod_status_container(
                    ctx.guild,
                    enabled,
                    module_config,
                    tier,
                    self.bot.yes,
                    self.bot.no,
                    can_read_message_content=True,
                )
            )
        )


async def setup(bot: Lucent) -> None:
    await bot.add_cog(AntiAlts(bot))
    await bot.add_cog(AutoModeration(bot))
