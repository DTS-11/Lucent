"""Mention commands for creating and managing automation workflows.

This cog is a thin management surface: validation, persistence, tier limits and
execution all live in the ``workflows`` package. Definitions can be installed
from inline JSON, an attachment, a template, or an exported file. The setup
hub provides a simpler guided builder for common cases.
"""

from __future__ import annotations

import inspect
import io
import json
from typing import Any, Callable

import discord
from discord.ext import commands
from discord.ext.commands import Context

from core.bot import Lucent
from core.cog import Cog
from core.entitlements import Feature, Limit, Tier, limit_for_tier, minimum_tier, plan
from utils.config import UPGRADE_URL
from utils.container import green_view, normal_view, orange_view, red_view
from workflows import (
    CURRENT_SCHEMA_VERSION,
    WorkflowRepository,
    WorkflowValidationError,
    enforce_tier_limits,
    export_workflow,
    import_workflow,
    resolve_tier,
    validate_guild_references,
    validate_supported_workflow,
    validate_workflow,
)

Builder = Callable[[int | None, int | None, str], dict[str, Any]]


def _raid_shield(
    channel_id: int | None, role_id: int | None, timezone: str
) -> dict[str, Any]:
    actions: list[dict[str, Any]] = []
    if role_id:
        actions.append({"type": "add_role", "role_id": role_id})
    actions.append({"type": "timeout_member", "minutes": 60})
    return {
        "schema_version": CURRENT_SCHEMA_VERSION,
        "name": "New-Account Raid Shield",
        "description": "Restrict and time out accounts younger than seven days.",
        "trigger_type": "member_join",
        "trigger_config": {},
        "conditions": [{"type": "account_age_lt", "days": 7}],
        "actions": actions,
    }


def _welcome(
    channel_id: int | None, role_id: int | None, timezone: str
) -> dict[str, Any]:
    embed_action: dict[str, Any] = {
        "type": "send_embed",
        "title": "Welcome to {guild}!",
        "description": (
            "Welcome {user.mention} 🎉\n\n"
            "Introduce yourself, grab a role from the role menu, and check the rules."
        ),
        "color": "#57F287",
    }
    if channel_id:
        embed_action["channel_id"] = channel_id
    return {
        "schema_version": CURRENT_SCHEMA_VERSION,
        "name": "Welcome & Onboarding Flow",
        "description": "Post a welcome embed in a channel and DM the new member.",
        "trigger_type": "member_join",
        "trigger_config": {},
        "conditions": [],
        "actions": [
            embed_action,
            {
                "type": "send_dm",
                "message": "Welcome to {guild}, {user}! We're glad you're here.",
            },
        ],
    }


def _scheduled_reminder(
    channel_id: int | None, role_id: int | None, timezone: str
) -> dict[str, Any]:
    action: dict[str, Any] = {
        "type": "send_embed",
        "title": "Daily Reminder",
        "description": "It's 09:00 in **{timezone}** — here's your daily check-in reminder!",
        "color": "#FAA61A",
    }
    if channel_id:
        action["channel_id"] = channel_id
    return {
        "schema_version": CURRENT_SCHEMA_VERSION,
        "name": "Scheduled Reminder (timezone-aware)",
        "description": "Send a daily 09:00 reminder in your chosen IANA timezone.",
        "trigger_type": "schedule",
        "trigger_config": {
            "frequency": "daily",
            "hour": 9,
            "minute": 0,
            "timezone": timezone,
        },
        "conditions": [],
        "actions": [action],
    }


STARTER_TEMPLATES: dict[str, tuple[str, str, Builder]] = {
    "raid_shield": (
        "New-Account Raid Shield",
        "Flag joins younger than 7 days; assign a restricted role and time them out.",
        _raid_shield,
    ),
    "welcome_onboarding": (
        "Welcome & Onboarding Flow",
        "Post a welcome embed in a channel and DM the new member.",
        _welcome,
    ),
    "scheduled_reminder": (
        "Scheduled Reminder (timezone-aware)",
        "Send a daily 09:00 reminder in your chosen IANA timezone.",
        _scheduled_reminder,
    ),
}

UNAVAILABLE_TEMPLATES = {
    "auto_responder": "is not included in this build",
}

_TRIGGER_LABELS = {
    "member_join": "Member Join",
    "member_leave": "Member Leave",
    "message_create": "Message Created",
    "message_edit": "Message Edited",
    "message_delete": "Message Deleted",
    "reaction_add": "Reaction Added",
    "role_update": "Role Updated",
    "schedule": "Schedule",
    "safety_alert": "Safety Alert",
    "moderation_event": "Moderation Event",
    "ticket_created": "Ticket Created",
}


class Workflows(Cog, emoji=1504381117174644867):
    """Create, inspect and manage workflows through mention commands."""

    def __init__(self, bot: Lucent):
        self.bot = bot
        self.repo = WorkflowRepository(bot.db)

    @commands.group(name="workflow", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def workflow(self, ctx: Context) -> None:
        """Manage automation workflows."""
        if ctx.invoked_subcommand is None:
            await ctx.send(
                view=green_view(
                    description=(
                        "Use `@Lucent workflow <command>`. Options: `list`, `view`, "
                        "`toggle`, `delete`, `create`, `import`, `export`, "
                        "`templates`, `status`, `history`."
                    )
                )
            )

    @workflow.command(name="list")
    async def workflow_list(self, ctx: Context) -> None:
        """List all workflows and their current status."""

        if not self.repo.available or ctx.guild is None:
            return await self._no_db(ctx)
        tier = await self._tier(ctx.guild.id)
        rows, invalid_rows = await self.repo.list_all_with_errors(ctx.guild.id)
        active_cap = limit_for_tier(Limit.WORKFLOWS_ACTIVE, tier)
        active_cap_text = "unlimited" if active_cap is None else str(active_cap)
        active_count = sum(1 for row in rows if row["enabled"])
        header = (
            f"**Plan:** {plan(tier).name} — "
            f"{active_count}/{active_cap_text} active, "
            f"up to {limit_for_tier(Limit.WORKFLOWS_ACTIONS, tier)} actions each\n"
        )
        if invalid_rows:
            header += (
                f"⚠️ **{len(invalid_rows)}** invalid workflow(s) skipped at runtime "
                "(edit or delete them below).\n"
            )
        if not rows and not invalid_rows:
            return await ctx.send(
                view=normal_view(
                    title="Workflows",
                    description=header
                    + "\nNo workflows yet. Use `@Lucent workflow templates` to add one.",
                    timestamp=True,
                )
            )
        entries: list[tuple[str, str]] = []
        for row in rows:
            status = "🟢" if row["enabled"] else "🔴"
            entries.append(
                (
                    f"{status} `#{row['id']}` {row['name']}",
                    (
                        f"Trigger: `{_TRIGGER_LABELS.get(row['trigger_type'], row['trigger_type'])}`"
                        f" • Actions: `{len(row['actions'])}` • Revision: `{row['revision']}`"
                    ),
                )
            )
        for bad in invalid_rows:
            entries.append(
                (
                    f"⚠️ `#{bad['id']}` {bad['name']} (Invalid)",
                    f"Trigger: `{bad['trigger_type']}` • Error: {bad['error'][:180]}",
                )
            )
        page_size = 10
        if len(entries) <= page_size:
            await ctx.send(
                view=normal_view(
                    title="Workflows",
                    description=header,
                    fields=entries,
                    timestamp=True,
                )
            )
            return
        from utils.container import make_container
        from utils.ui import Paginator

        containers = [
            make_container(
                title="Workflows",
                description=header,
                fields=entries[i : i + page_size],
                timestamp=True,
            )
            for i in range(0, len(entries), page_size)
        ]
        await ctx.send(view=Paginator(ctx, containers))

    @workflow.command(name="view")
    async def workflow_view(self, ctx: Context, workflow_id: int) -> None:
        """Show one definition as portable JSON."""

        if not self.repo.available or ctx.guild is None:
            return await self._no_db(ctx)
        row = await self.repo.get(ctx.guild.id, workflow_id)
        if row is None:
            return await self._not_found(ctx, workflow_id)
        document = json.dumps(export_workflow(row), indent=2, ensure_ascii=False)
        await ctx.send(
            view=normal_view(
                title=f"Workflow #{workflow_id}",
                fields=[
                    ("Name", row["name"]),
                    ("Description", row["description"] or "—"),
                    ("Status", "🟢 Enabled" if row["enabled"] else "🔴 Disabled"),
                    ("Revision", f"v{row['schema_version']} / r{row['revision']}"),
                    ("Definition", f"```json\n{document[:3800]}\n```"),
                ],
                timestamp=True,
            )
        )

    @workflow.command(name="status")
    async def workflow_status(self, ctx: Context) -> None:
        """Show workflow support and limits for this server."""
        if ctx.guild is None:
            return
        tier = await self._tier(ctx.guild.id)
        rows, invalid_rows = await self.repo.list_all_with_errors(ctx.guild.id)
        active = sum(1 for row in rows if row["enabled"])
        active_cap = limit_for_tier(Limit.WORKFLOWS_ACTIVE, tier)
        action_cap = limit_for_tier(Limit.WORKFLOWS_ACTIONS, tier)
        fields: list[tuple[str, str]] = [
            ("Plan", plan(tier).name),
            (
                "Active workflows",
                f"{active} / {'unlimited' if active_cap is None else active_cap}",
            ),
            ("Actions per workflow", f"up to {action_cap}"),
            ("Message content", "supported"),
        ]
        if invalid_rows:
            fields.append(
                (
                    "Invalid definitions",
                    f"⚠️ `{len(invalid_rows)}` stored workflow(s) are invalid and skipped at runtime. Use `@Lucent workflow list` to review.",
                )
            )
        if tier.next is not None:
            fields.append(
                (
                    "Upgrade",
                    (
                        f"[{plan(tier.next).name} — ${plan(tier.next).price_usd}/month]"
                        f"({UPGRADE_URL}) unlocks higher workflow limits."
                    ),
                )
            )
        await ctx.send(
            view=green_view(
                title="Workflow Support",
                fields=fields,
                timestamp=True,
            )
        )

    @workflow.command(name="history")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def workflow_history(self, ctx: Context, limit: int = 10) -> None:
        """Show recent workflow executions (Pro)."""
        if ctx.guild is None or not self.repo.available:
            return await self._no_db(ctx)
        service = getattr(self.bot, "entitlements", None)
        tier = (
            await service.tier_for(ctx.guild.id) if service is not None else Tier.FREE
        )
        if tier < minimum_tier(Feature.WORKFLOWS_HISTORY):
            await ctx.send(
                view=orange_view(
                    description=f"{self.bot.no} Workflow history requires Pro. [Upgrade]({UPGRADE_URL})"
                )
            )
            return
        limit = min(50, max(1, limit))
        rows = await self.bot.db.fetch(
            "SELECT r.workflow_id,w.name,r.trigger_type,r.status,r.started_at,r.error "
            "FROM workflow_runs r LEFT JOIN workflow_definitions w ON w.id=r.workflow_id "
            "WHERE r.guild_id=$1 ORDER BY r.started_at DESC LIMIT $2",
            ctx.guild.id,
            limit,
        )
        if not rows:
            await ctx.send(
                view=orange_view(
                    description=f"{self.bot.no} No workflow executions recorded yet."
                )
            )
            return
        lines = []
        for row in rows:
            name = row["name"] or f"#{row['workflow_id']}"
            err_suffix = f" — `{str(row['error'])[:120]}`" if row["error"] else ""
            lines.append(
                f"`{row['status']}` **{name}** · `{row['trigger_type']}` · "
                f"<t:{int(row['started_at'].timestamp())}:R>{err_suffix}"
            )
        await ctx.send(
            view=normal_view(
                title="Recent Workflow Runs",
                description="\n".join(lines)[:3800],
            )
        )

    @workflow.command(name="toggle")
    async def workflow_toggle(self, ctx: Context, workflow_id: int) -> None:
        """Toggle a workflow's enabled state."""

        if not self.repo.available or ctx.guild is None:
            return await self._no_db(ctx)
        row = await self.repo.get(ctx.guild.id, workflow_id)
        if row is None:
            return await self._not_found(ctx, workflow_id)
        new_state = not row["enabled"]
        if new_state:
            try:
                validate_supported_workflow(row, can_read_message_content=True)
                validate_guild_references(row, ctx.guild)
            except WorkflowValidationError as exc:
                return await self._error(ctx, exc)
        try:
            updated = await self.repo.set_enabled_limited(
                self.bot, ctx.guild.id, workflow_id, new_state
            )
        except WorkflowValidationError as exc:
            return await self._error(ctx, exc)
        if updated is None:
            return await self._not_found(ctx, workflow_id)
        await self._invalidated(ctx.guild.id)
        await ctx.send(
            view=green_view(
                description=(
                    f"{self.bot.yes} `{row['name']}` is now "
                    f"**{'enabled' if new_state else 'disabled'}**."
                )
            )
        )

    @workflow.command(name="delete")
    async def workflow_delete(self, ctx: Context, workflow_id: int) -> None:
        """Delete a workflow and its persisted state."""

        if not self.repo.available or ctx.guild is None:
            return await self._no_db(ctx)
        if not await self.repo.delete(ctx.guild.id, workflow_id):
            return await self._not_found(ctx, workflow_id)
        await self.repo.clear_state(ctx.guild.id, workflow_id)
        await self.repo.cancel_pending_schedule(ctx.guild.id, workflow_id)
        await self._invalidated(ctx.guild.id)
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Workflow `#{workflow_id}` was deleted."
            )
        )

    @workflow.command(name="create")
    async def workflow_create(
        self, ctx: Context, *, definition: str | None = None
    ) -> None:
        """Create a validated workflow from JSON text or an attached file."""

        if not self.repo.available or ctx.guild is None:
            return await self._no_db(ctx)
        raw = definition
        if raw is None and ctx.message.attachments:
            raw = await self._attachment_json(ctx.message.attachments[0])
        await self._install_document(ctx, raw)

    @workflow.command(name="import")
    async def workflow_import(
        self, ctx: Context, *, document: str | None = None
    ) -> None:
        """Import a portable definition, dropping the source guild's IDs."""

        if not self.repo.available or ctx.guild is None:
            return await self._no_db(ctx)
        raw = document
        if raw is None and ctx.message.attachments:
            raw = await self._attachment_json(ctx.message.attachments[0])
        await self._install_document(ctx, raw, portable=True)

    @workflow.command(name="export")
    async def workflow_export(self, ctx: Context, workflow_id: int) -> None:
        """Download a guild-independent JSON definition."""

        if not self.repo.available or ctx.guild is None:
            return await self._no_db(ctx)
        row = await self.repo.get(ctx.guild.id, workflow_id)
        if row is None:
            return await self._not_found(ctx, workflow_id)
        document = json.dumps(export_workflow(row), indent=2, ensure_ascii=False)
        file = discord.File(
            io.BytesIO(document.encode("utf-8")),
            filename=f"workflow-{workflow_id}.json",
        )
        await ctx.send(
            view=green_view(
                title=f"{self.bot.yes} Exported: {row['name']}",
                description="Attach this file to `@Lucent workflow import` on another server.",
            ),
            file=file,
        )

    @workflow.command(name="templates")
    async def workflow_templates(
        self,
        ctx: Context,
        template: str | None = None,
        role: discord.Role | None = None,
        *,
        timezone: str = "UTC",
    ) -> None:
        """Show or install a starter workflow."""

        if not self.repo.available or ctx.guild is None:
            return await self._no_db(ctx)
        if template is None:
            fields: list[tuple[str, str]] = [
                (f"`{key}` — {name}", description)
                for key, (name, description, _builder) in STARTER_TEMPLATES.items()
            ]
            fields.append(
                (
                    "Not included",
                    "Starter templates not included in this build: "
                    + ", ".join(UNAVAILABLE_TEMPLATES),
                )
            )
            await ctx.send(
                view=normal_view(
                    title="Starter Workflow Templates",
                    description=(
                        "Pick one with `@Lucent workflow templates <name>`. "
                        "Custom triggers such as `reaction_add`, `message_delete` and "
                        "`ticket_created` can be installed with `@Lucent workflow create`."
                    ),
                    fields=fields,
                    timestamp=True,
                )
            )
            return
        if template in UNAVAILABLE_TEMPLATES:
            return await self._error(
                ctx,
                WorkflowValidationError(
                    f"Template `{template}` {UNAVAILABLE_TEMPLATES[template]}."
                ),
            )
        entry = STARTER_TEMPLATES.get(template)
        if entry is None:
            return await self._error(ctx, WorkflowValidationError("Unknown template."))
        target = ctx.channel
        await self._install_document(
            ctx,
            entry[2](
                target.id if isinstance(target, discord.TextChannel) else None,
                role.id if role else None,
                timezone,
            ),
        )

    async def _tier(self, guild_id: int):
        service = getattr(self.bot, "entitlements", None)
        if service is not None:
            return await service.tier_for(guild_id)
        return await resolve_tier(self.bot.db, guild_id)

    async def _attachment_json(self, attachment: discord.Attachment) -> str:
        if attachment.size > 65536:
            raise WorkflowValidationError("Attachment is too large (max 64 KiB).")
        try:
            return (await attachment.read()).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise WorkflowValidationError("Attachment must be UTF-8 JSON.") from exc

    async def _install_document(
        self,
        ctx: Context,
        raw: str | dict[str, Any] | None,
        *,
        portable: bool = False,
    ) -> None:
        if ctx.guild is None:
            return
        try:
            if not raw:
                raise WorkflowValidationError("No workflow JSON was provided.")
            if isinstance(raw, dict):
                payload = raw
            else:
                try:
                    payload = json.loads(raw)
                except (TypeError, ValueError, RecursionError) as exc:
                    raise WorkflowValidationError(
                        f"Invalid JSON: {exc}", field="workflow"
                    ) from exc
            definition = (
                import_workflow(payload) if portable else validate_workflow(payload)
            )
            validate_supported_workflow(definition, can_read_message_content=True)
            validate_guild_references(definition, ctx.guild)
            tier = await self._tier(ctx.guild.id)
            created = await self.repo.create_limited(
                self.bot, ctx.guild.id, definition, ctx.author.id
            )
        except WorkflowValidationError as exc:
            return await self._error(ctx, exc)
        except Exception as exc:
            if (
                type(exc).__name__ == "UniqueViolationError"
                or getattr(exc, "sqlstate", None) == "23505"
            ):
                return await self._error(
                    ctx,
                    WorkflowValidationError(
                        "A workflow with that name already exists in this server."
                    ),
                )
            raise
        if created is None:
            return await self._error(
                ctx,
                WorkflowValidationError("Could not create the workflow."),
            )
        await self._invalidated(ctx.guild.id)
        await ctx.send(
            view=green_view(
                title=f"{self.bot.yes} Installed: {created['name']}",
                description=(
                    "Trigger → Conditions → Actions\n"
                    f"**Trigger:** `{created['trigger_type']}`\n"
                    f"**Conditions:** `{len(created['conditions'])}`\n"
                    f"**Actions:** `{len(created['actions'])}`\n\n"
                    f"Plan: **{plan(tier).name}**\n"
                    "Use `@Lucent workflow list` to manage it."
                ),
            )
        )

    async def _invalidated(self, guild_id: int) -> None:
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

    async def _no_db(self, ctx: Context) -> None:
        await ctx.send(
            view=red_view(description=f"{self.bot.no} Database is not available.")
        )

    async def _not_found(self, ctx: Context, workflow_id: int) -> None:
        await ctx.send(
            view=red_view(
                description=f"{self.bot.no} Workflow `#{workflow_id}` was not found."
            )
        )

    async def _error(self, ctx: Context, exc: Exception) -> None:
        await ctx.send(view=red_view(description=f"{self.bot.no} {exc}"))


async def setup(bot: Lucent) -> None:
    await bot.add_cog(Workflows(bot))
