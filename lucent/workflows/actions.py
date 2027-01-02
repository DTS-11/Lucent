"""Discord action registry for workflows.

All handlers are deterministic, check Discord permissions and role hierarchy,
and avoid duplicate side effects where an identifier is available. No action
evaluates user-provided code; template variables are plain string substitution.
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import inspect
import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any

import discord

from utils.container import (
    container_view,
    green_container,
    make_container,
    normal_container,
    normal_view,
)
from workflows.repository import WorkflowRepository
from workflows.triggers import WorkflowContext

logger = logging.getLogger("bot")

_TASK_NAMESPACE = uuid.UUID("5d4f0e7a-8c31-4d0b-9f2b-6a11e2d0c4ad")
_MAX_RENDER = 2000


@dataclass(frozen=True)
class ActionResult:
    index: int
    type: str
    status: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "type": self.type,
            "status": self.status,
            "detail": self.detail[:200],
        }


def render(text: str, variables: dict[str, str]) -> str:
    """Replace ``{name}`` placeholders without evaluating anything."""

    out = str(text or "")
    for key, value in variables.items():
        out = out.replace("{" + key + "}", str(value))
    return out[:_MAX_RENDER]


def build_variables(
    ctx: WorkflowContext, config: dict[str, Any] | None = None
) -> dict[str, str]:
    """Build the small, fixed set of template variables available to actions."""

    config = config or {}
    variables: dict[str, str] = {
        "guild": ctx.guild.name,
        "guild.name": ctx.guild.name,
        "guild.id": str(ctx.guild.id),
        "server.name": ctx.guild.name,
        "server.id": str(ctx.guild.id),
        "timezone": str(config.get("timezone") or ctx.timezone or "UTC"),
        "trigger": ctx.trigger_type,
    }
    user = ctx.user
    if user is not None:
        variables.update(
            {
                "user": str(user),
                "user.mention": user.mention,
                "user.name": getattr(user, "name", str(user)),
                "user.id": str(user.id),
            }
        )
    if ctx.channel is not None:
        channel_mention = getattr(ctx.channel, "mention", str(ctx.channel))
        channel_name = getattr(ctx.channel, "name", str(ctx.channel))
        variables["channel"] = channel_mention
        variables["channel.mention"] = channel_mention
        variables["channel.name"] = channel_name
        variables["channel.id"] = str(getattr(ctx.channel, "id", ""))
    if ctx.message is not None:
        msg_content = str(ctx.message.content or "")[:_MAX_RENDER]
        variables["content"] = msg_content
        variables["message.content"] = msg_content
        variables["message_url"] = ctx.message.jump_url
    if ctx.emoji is not None:
        variables["emoji"] = str(ctx.emoji)
    variables["emoji_count"] = str(ctx.reaction_count)
    for source in (ctx.alert, ctx.event):
        if source:
            for key in ("source", "module", "action_type", "reason", "thread_id"):
                if key in source:
                    variables[key] = str(source[key])[:200]
    variables.update(
        {key: str(value) for key, value in ctx.extra.items() if isinstance(key, str)}
    )
    return variables


class ActionRegistry:
    """Executes validated workflow actions against Discord and owned services."""

    def __init__(self, bot: Any, repository: WorkflowRepository | None = None) -> None:
        self.bot = bot
        self.repo = repository or WorkflowRepository(getattr(bot, "db", None))

    def _me(self, ctx: WorkflowContext) -> discord.Member | None:
        me = ctx.guild.me
        if me is None and getattr(self.bot, "user", None) is not None:
            me = ctx.guild.get_member(self.bot.user.id)
        return me

    def _channel(
        self, ctx: WorkflowContext, action: dict[str, Any], *, embed_links: bool = False
    ) -> discord.abc.Messageable | None:
        channel_id = action.get("channel_id")
        channel: Any = None
        if channel_id:
            channel = ctx.guild.get_channel(channel_id) or ctx.guild.get_thread(
                channel_id
            )
        else:
            channel = ctx.channel
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return None
        me = self._me(ctx)
        if me is None:
            return None
        permissions = channel.permissions_for(me)
        if not permissions.send_messages or (
            embed_links and not permissions.embed_links
        ):
            return None
        return channel

    async def execute(
        self,
        action: dict[str, Any],
        ctx: WorkflowContext,
        variables: dict[str, str],
        *,
        workflow: dict[str, Any] | None = None,
        index: int = 0,
    ) -> ActionResult:
        kind = str(action.get("type", ""))
        handler = getattr(self, f"_action_{kind}", None)
        if handler is None or kind.startswith("_"):
            return ActionResult(index, kind, "skipped", "unknown action")
        wf = workflow or {}
        if wf.get("name") and "workflow.name" not in variables:
            variables = {**variables, "workflow.name": str(wf["name"])[:120]}
        try:
            result = handler(action, ctx, variables, wf, index)
            if hasattr(result, "__await__"):
                result = await result
            return (
                result
                if isinstance(result, ActionResult)
                else ActionResult(index, kind, "success")
            )
        except discord.HTTPException as exc:
            # Rate limits are retried by the engine with the server's delay.
            if exc.status == 429:
                raise
            logger.warning("Workflow action %s failed: %s", kind, exc)
            return ActionResult(index, kind, "failed", f"{type(exc).__name__}: {exc}")
        except Exception as exc:
            logger.warning("Workflow action %s failed: %s", kind, exc, exc_info=True)
            return ActionResult(index, kind, "failed", f"{type(exc).__name__}: {exc}")

    def _role_target(
        self, ctx: WorkflowContext, role_id: int
    ) -> tuple[discord.Member | None, discord.Role | None, discord.Member | None]:
        member = ctx.member if isinstance(ctx.member, discord.Member) else None
        role = ctx.guild.get_role(role_id)
        me = self._me(ctx)
        if member is None or role is None or me is None:
            return None, None, None
        if member == me or role.is_default() or role.managed:
            return None, None, None
        if not me.guild_permissions.manage_roles:
            return None, None, None
        if me.top_role is None or role >= me.top_role:
            return None, None, None
        if member.top_role >= me.top_role:
            return None, None, None
        return member, role, me

    async def _action_add_role(
        self,
        action: dict[str, Any],
        ctx: WorkflowContext,
        variables: dict[str, str],
        workflow: dict[str, Any],
        index: int,
    ) -> ActionResult:
        kind = action["type"]
        member, role, _ = self._role_target(ctx, int(action["role_id"]))
        if member is None or role is None:
            return ActionResult(index, kind, "skipped", "permission or hierarchy")
        has_role = any(item.id == role.id for item in member.roles)
        if kind == "add_role" and has_role:
            return ActionResult(index, kind, "skipped", "already applied")
        if kind == "remove_role" and not has_role:
            return ActionResult(index, kind, "skipped", "not applied")
        if kind == "add_role":
            await member.add_roles(role, reason=f"Workflow: {ctx.trigger_type}")
        else:
            await member.remove_roles(role, reason=f"Workflow: {ctx.trigger_type}")
        return ActionResult(index, kind, "success", role.name)

    _action_remove_role = _action_add_role

    async def _action_delete_message(self, action, ctx, variables, workflow, index):
        message = ctx.message
        me = self._me(ctx)
        if message is None or me is None:
            return ActionResult(index, "delete_message", "skipped", "no source message")
        permissions = (
            message.channel.permissions_for(me)
            if hasattr(message.channel, "permissions_for")
            else None
        )
        if permissions is None or not permissions.manage_messages:
            return ActionResult(
                index, "delete_message", "skipped", "missing permission"
            )
        await message.delete()
        return ActionResult(index, "delete_message", "success", str(message.id))

    async def _action_notify_staff(self, action, ctx, variables, workflow, index):
        channel = self._channel(ctx, action)
        if channel is None:
            return ActionResult(
                index, "notify_staff", "skipped", "no permitted channel"
            )
        safe_vars = dict(variables)
        for untrusted_key in ("content", "message.content", "reason"):
            if untrusted_key in safe_vars:
                safe_vars[untrusted_key] = (
                    safe_vars[untrusted_key]
                    .replace("<@&", "<@\u200b&")
                    .replace("@everyone", "@\u200beveryone")
                    .replace("@here", "@\u200bhere")
                )
        await channel.send(
            view=normal_view(description=render(action["message"], safe_vars)),
            allowed_mentions=discord.AllowedMentions(
                roles=True, users=False, everyone=False
            ),
        )
        return ActionResult(
            index, "notify_staff", "success", str(getattr(channel, "id", ""))
        )

    async def _action_wait(self, action, ctx, variables, workflow, index):
        await asyncio.sleep(int(action["seconds"]))
        return ActionResult(index, "wait", "success", f"{action['seconds']}s")

    async def _action_timeout_member(
        self,
        action: dict[str, Any],
        ctx: WorkflowContext,
        variables: dict[str, str],
        workflow: dict[str, Any],
        index: int,
    ) -> ActionResult:
        member = ctx.member if isinstance(ctx.member, discord.Member) else None
        me = self._me(ctx)
        if member is None or me is None or member == me:
            return ActionResult(index, "timeout_member", "skipped", "no target")
        if not me.guild_permissions.moderate_members:
            return ActionResult(
                index, "timeout_member", "skipped", "missing permission"
            )
        if member.top_role >= me.top_role:
            return ActionResult(index, "timeout_member", "skipped", "hierarchy")
        until = discord.utils.utcnow() + datetime.timedelta(
            minutes=int(action["minutes"])
        )
        is_timed_out = getattr(member, "is_timed_out", None)
        if callable(is_timed_out) and is_timed_out():
            current = getattr(member, "timed_out_until", None)
            if current is not None and current >= until:
                return ActionResult(
                    index, "timeout_member", "skipped", "already timed out"
                )
        await member.timeout(until, reason=f"Workflow: {ctx.trigger_type}")
        return ActionResult(index, "timeout_member", "success", until.isoformat())

    async def _action_send_dm(
        self,
        action: dict[str, Any],
        ctx: WorkflowContext,
        variables: dict[str, str],
        workflow: dict[str, Any],
        index: int,
    ) -> ActionResult:
        user = ctx.user
        if not isinstance(user, (discord.Member, discord.User)):
            return ActionResult(index, "send_dm", "skipped", "no user")
        await user.send(
            view=normal_view(description=render(action["message"], variables))
        )
        return ActionResult(index, "send_dm", "success", str(user.id))

    async def _action_send_message(
        self,
        action: dict[str, Any],
        ctx: WorkflowContext,
        variables: dict[str, str],
        workflow: dict[str, Any],
        index: int,
    ) -> ActionResult:
        channel = self._channel(ctx, action)
        if channel is None:
            return ActionResult(index, "send_message", "skipped", "no channel")
        await channel.send(
            view=normal_view(description=render(action["message"], variables))
        )
        return ActionResult(
            index, "send_message", "success", str(getattr(channel, "id", ""))
        )

    def _build_container(
        self, action: dict[str, Any], ctx: WorkflowContext, variables: dict[str, str]
    ) -> discord.ui.Container:
        if action.get("from_message") and ctx.message is not None:
            source = ctx.message
            title = action.get("title") or f"Message by {source.author}"
            description = action.get("description") or (source.content or "")
            return make_container(
                title=render(title, variables)[:256],
                description=render(description, variables)[:3800],
                color=int(action.get("color", 0x456DD4)),
                header=f"-# {source.author}",
                fields=[("Source", f"[Jump to message]({source.jump_url})")],
                image_url=source.attachments[0].url if source.attachments else None,
                footer=f"ID: {source.id}",
                timestamp=True,
            )
        return make_container(
            title=render(action.get("title", ""), variables)[:256] or None,
            description=render(action.get("description", ""), variables)[:3800] or None,
            color=int(action["color"]) if action.get("color") is not None else 0x456DD4,
            timestamp=True,
        )

    async def _send_container_message(
        self,
        action: dict[str, Any],
        ctx: WorkflowContext,
        variables: dict[str, str],
        index: int,
        action_name: str,
        *,
        content_key: str = "content",
        workflow_id: int = 0,
    ) -> ActionResult:
        """Send a LayoutView containing optional normal text above a container."""
        channel = self._channel(ctx, action, embed_links=True)
        if channel is None:
            return ActionResult(index, action_name, "skipped", "no channel")
        container = self._build_container(action, ctx, variables)
        raw_content = action.get(content_key) or action.get("content", "")
        content = render(raw_content, variables) or None
        items: list[discord.ui.Item[Any]] = []
        if content:
            items.append(discord.ui.TextDisplay(content))
        items.append(container)
        view = container_view(*items)
        if action.get("dedupe") and ctx.message is not None:
            bot_msg_id = await self.repo.get_dedupe(
                ctx.guild.id, ctx.message.id, workflow_id=workflow_id
            )
            if bot_msg_id:
                try:
                    existing = await channel.fetch_message(bot_msg_id)
                    await existing.edit(view=view)
                    return ActionResult(
                        index, action_name, "success", f"updated {bot_msg_id}"
                    )
                except discord.NotFound:
                    pass
        sent = await channel.send(view=view)
        if action.get("dedupe") and ctx.message is not None:
            await self.repo.set_dedupe(
                ctx.guild.id, ctx.message.id, sent.id, workflow_id=workflow_id
            )
        return ActionResult(index, action_name, "success", str(sent.id))

    async def _action_send_embed(
        self,
        action: dict[str, Any],
        ctx: WorkflowContext,
        variables: dict[str, str],
        workflow: dict[str, Any],
        index: int,
    ) -> ActionResult:
        return await self._send_container_message(
            action,
            ctx,
            variables,
            index,
            "send_embed",
            content_key="content",
            workflow_id=int(workflow.get("id") or 0),
        )

    async def _action_send_message_embed(
        self,
        action: dict[str, Any],
        ctx: WorkflowContext,
        variables: dict[str, str],
        workflow: dict[str, Any],
        index: int,
    ) -> ActionResult:
        return await self._send_container_message(
            action,
            ctx,
            variables,
            index,
            "send_message_embed",
            content_key="message",
            workflow_id=int(workflow.get("id") or 0),
        )

    async def _action_log_channel(
        self,
        action: dict[str, Any],
        ctx: WorkflowContext,
        variables: dict[str, str],
        workflow: dict[str, Any],
        index: int,
    ) -> ActionResult:
        channel = action.get("channel_id")
        target: Any = None
        if channel:
            target = ctx.guild.get_channel(int(channel))
        elif self.repo.pool is not None:
            channel_id = await self.repo.pool.fetchval(
                "SELECT log_channel_id FROM guild_config WHERE guild_id=$1",
                ctx.guild.id,
            )
            if channel_id:
                target = ctx.guild.get_channel(int(channel_id))
        if not isinstance(target, discord.TextChannel):
            return ActionResult(index, "log_channel", "skipped", "no log channel")
        me = self._me(ctx)
        if me is None:
            return ActionResult(index, "log_channel", "skipped", "no bot member")
        permissions = target.permissions_for(me)
        if not permissions.send_messages:
            return ActionResult(index, "log_channel", "skipped", "missing permission")
        c = normal_container(
            description=render(action["message"], variables)[:3800],
            timestamp=True,
        )
        send_log = getattr(self.bot, "send_log", None)
        if callable(send_log):
            res = send_log(target, container=c)
            if inspect.isawaitable(res):
                await res
        else:
            await target.send(view=container_view(c))
        return ActionResult(index, "log_channel", "success", str(target.id))

    async def _action_open_ticket(
        self,
        action: dict[str, Any],
        ctx: WorkflowContext,
        variables: dict[str, str],
        workflow: dict[str, Any],
        index: int,
    ) -> ActionResult:
        channel = self._channel(ctx, action)
        member = ctx.member if isinstance(ctx.member, discord.Member) else None
        me = self._me(ctx)
        if not isinstance(channel, discord.TextChannel) or member is None or me is None:
            return ActionResult(index, "open_ticket", "skipped", "no channel or member")
        permissions = channel.permissions_for(me)
        if not (
            me.guild_permissions.manage_threads or permissions.create_private_threads
        ):
            return ActionResult(
                index, "open_ticket", "skipped", "missing thread permission"
            )

        if self.repo.pool is not None:
            existing = await self.repo.pool.fetchval(
                "SELECT thread_id FROM tickets "
                "WHERE guild_id=$1 AND creator_id=$2 AND status='open'",
                ctx.guild.id,
                member.id,
            )
            if existing:
                thread = ctx.guild.get_thread(int(existing))
                if thread is not None:
                    return ActionResult(
                        index, "open_ticket", "skipped", f"existing {thread.id}"
                    )

        thread = await channel.create_thread(
            name=f"ticket-{member.display_name}"[:90],
            reason=f"Workflow ticket: {ctx.trigger_type}",
            invitable=False,
        )
        try:
            await thread.add_user(member)
            if self.repo.pool is not None:
                await self.repo.pool.execute(
                    "INSERT INTO tickets (guild_id, thread_id, creator_id, subject) "
                    "VALUES ($1, $2, $3, $4) ON CONFLICT (thread_id) DO NOTHING",
                    ctx.guild.id,
                    thread.id,
                    member.id,
                    render(action.get("panel_name", "Support"), variables)[:200],
                )
        except Exception as exc:
            try:
                await thread.delete()
            except discord.HTTPException:
                pass
            if (
                type(exc).__name__ == "UniqueViolationError"
                or getattr(exc, "sqlstate", None) == "23505"
            ):
                return ActionResult(index, "open_ticket", "skipped", "existing ticket")
            raise
        if hasattr(self.bot, "dispatch"):
            self.bot.dispatch(
                "ticket_created",
                ctx.guild,
                {
                    "thread_id": thread.id,
                    "channel_id": thread.id,
                    "user_id": member.id,
                    "creator_id": member.id,
                    "panel_name": render(action.get("panel_name", "Support"), variables)[
                        :200
                    ],
                },
            )
        content = member.mention
        support_role_id = action.get("support_role_id")
        support_role = None
        if support_role_id:
            support_role = ctx.guild.get_role(int(support_role_id))
            if support_role is not None:
                content += f" {support_role.mention}"
        c = green_container(
            title=render(action.get("panel_name", "Support"), variables)[:256],
            description=(
                f"Welcome, {member.mention}! A workflow opened this ticket. "
                "Please describe your issue."
            ),
        )
        from utils.ui import TicketSettings

        await thread.send(
            view=TicketSettings(thread.id, self.bot, container=c, header=content),
            allowed_mentions=discord.AllowedMentions(
                users=True,
                roles=[support_role] if support_role is not None else False,
                everyone=False,
            ),
        )
        return ActionResult(index, "open_ticket", "success", str(thread.id))

    async def _action_create_moderation_case(
        self,
        action: dict[str, Any],
        ctx: WorkflowContext,
        variables: dict[str, str],
        workflow: dict[str, Any],
        index: int,
    ) -> ActionResult:
        kind = "create_moderation_case"
        if self.repo.pool is None:
            return ActionResult(index, kind, "skipped", "database unavailable")
        target_id = ctx.user_id
        if target_id is None:
            return ActionResult(index, kind, "skipped", "no subject")
        action_type = str(action["action_type"])
        moderator_id = int(
            action.get("moderator_user_id") or getattr(self.bot.user, "id", 0)
        )
        reason = render(action.get("reason", "Workflow action"), variables)
        digest_source = (
            f"{ctx.guild.id}:{workflow.get('id', 0)}:{ctx.trigger_type}:{target_id}:{action_type}:"
            f"{ctx.event_key or ctx.extra.get('event_digest', '')}"
        )
        idempotency_key = hashlib.sha256(digest_source.encode("utf-8")).hexdigest()[:32]
        case_id = await self.repo.pool.fetchval(
            "INSERT INTO moderation_cases "
            "(case_id, guild_id, subject_user_id, moderator_user_id, action_type, "
            "source, reason, duration_seconds, status, metadata, idempotency_key) "
            "VALUES ($1::uuid, $2, $3, $4, $5, 'workflow', $6, $7, 'active', "
            "$8::jsonb, $9) ON CONFLICT (idempotency_key) DO NOTHING RETURNING case_id",
            str(uuid.uuid4()),
            ctx.guild.id,
            target_id,
            moderator_id,
            action_type,
            reason[:2000],
            action.get("duration_seconds"),
            json.dumps(
                {
                    "workflow_id": workflow.get("id"),
                    "trigger_type": ctx.trigger_type,
                    "event_key": ctx.event_key,
                }
            ),
            idempotency_key,
        )
        if case_id is None:
            return ActionResult(index, kind, "skipped", "duplicate case")
        return ActionResult(index, kind, "success", str(case_id))

    async def _action_set_scheduled_task(
        self,
        action: dict[str, Any],
        ctx: WorkflowContext,
        variables: dict[str, str],
        workflow: dict[str, Any],
        index: int,
    ) -> ActionResult:
        kind = "set_scheduled_task"
        if self.repo.pool is None:
            return ActionResult(index, kind, "skipped", "database unavailable")
        task_kind = str(action["kind"])
        if task_kind not in ("workflow_schedule", "workflow_cooldown"):
            return ActionResult(index, kind, "skipped", "disallowed task kind")
        if "run_at" in action:
            run_at = datetime.datetime.fromisoformat(
                str(action["run_at"]).replace("Z", "+00:00")
            )
            if run_at.tzinfo is None:
                run_at = run_at.replace(tzinfo=datetime.timezone.utc)
        else:
            run_at = discord.utils.utcnow() + datetime.timedelta(
                seconds=int(action["delay_seconds"])
            )
        payload = dict(action.get("payload") or {})
        payload.update(
            {
                "guild_id": ctx.guild.id,
                "workflow_id": workflow.get("id"),
                "definition_id": workflow.get("definition_id"),
                "trigger_type": ctx.trigger_type,
                "event_key": ctx.event_key,
            }
        )
        if ctx.user_id is not None and "user_id" not in payload:
            payload["user_id"] = ctx.user_id
        if task_kind == "workflow_schedule":
            payload["one_shot"] = True
        task_id = str(
            uuid.uuid5(
                _TASK_NAMESPACE,
                f"{ctx.guild.id}:{workflow.get('id', 0)}:{ctx.event_key or ''}:{index}",
            )
        )
        created = await self.repo.create_task(
            ctx.guild.id, task_kind, payload, run_at, task_id=task_id
        )
        if created is None:
            return ActionResult(index, kind, "skipped", "duplicate task")
        if (
            task_kind == "workflow_schedule"
            and workflow.get("id") is not None
            and workflow.get("trigger_type") == "schedule"
        ):
            slot = str(payload.get("slot") or task_id)
            await self.repo.set_state(
                int(workflow["id"]),
                ctx.guild.id,
                "schedule",
                run_at,
                {"kind": "schedule", "slot": slot},
            )
        return ActionResult(index, kind, "success", created)
