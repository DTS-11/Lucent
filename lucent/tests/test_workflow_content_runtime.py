from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import discord

from core.entitlements import Tier
from workflows.actions import ActionRegistry, build_variables
from workflows.conditions import ConditionEvaluator
from workflows.runner import WorkflowRunner
from workflows.schema import (
    WorkflowValidationError,
    validate_tier_workflow,
    validate_workflow,
)
from workflows.triggers import TRIGGERS, WorkflowContext


class FakeMessage:
    def __init__(self, content: str) -> None:
        self.content = content
        self.author: Any = SimpleNamespace(
            bot=False, id=10, mention="<@10>", name="user"
        )
        self.channel: Any = SimpleNamespace(id=20)
        self.id = 30
        self.jump_url = "https://discord.test/message/30"
        self.guild: Any = SimpleNamespace(id=1, name="server")


def test_message_edit_trigger_and_regex_condition_use_message_content() -> None:
    message: Any = FakeMessage("urgent: server is down")
    ctx = TRIGGERS.from_message(message, "message_edit")
    workflow = validate_workflow(
        {
            "name": "edited alert",
            "trigger_type": "message_edit",
            "trigger_config": {"contains_text": "^urgent", "match": "regex"},
            "conditions": [
                {"type": "contains_text", "text": "down", "match": "contains"}
            ],
            "actions": [{"type": "send_message", "message": "Alert: {content}"}],
        }
    )
    assert TRIGGERS.matches(workflow, ctx)
    result = asyncio.run(ConditionEvaluator().evaluate(workflow["conditions"], ctx))
    assert result.passed
    assert ctx.content() == message.content


def test_workflow_tier_action_limits_and_plus_features() -> None:
    base = {
        "actions": [{"type": "send_message", "message": "x"}] * 20,
        "conditions": [],
    }
    validate_tier_workflow(base, Tier.PRO)
    try:
        validate_tier_workflow(base, Tier.PLUS)
    except WorkflowValidationError:
        pass
    else:
        raise AssertionError("Plus must be capped at five actions")
    advanced = {"actions": [{"type": "notify_staff", "message": "x"}], "conditions": []}
    try:
        validate_tier_workflow(advanced, Tier.FREE)
    except WorkflowValidationError:
        pass
    else:
        raise AssertionError("advanced actions must be Plus gated")


def test_plus_and_pro_action_allowances_and_pro_role_gate() -> None:
    for tier, count in ((Tier.FREE, 2), (Tier.PLUS, 5), (Tier.PRO, 20)):
        validate_tier_workflow(
            {
                "actions": [{"type": "send_message", "message": "x"}] * count,
                "conditions": [],
            },
            tier,
        )
    try:
        validate_tier_workflow(
            {
                "actions": [{"type": "add_role", "role_id": 123456789012345678}],
                "conditions": [],
            },
            Tier.PLUS,
        )
    except WorkflowValidationError:
        pass
    else:
        raise AssertionError("workflow role changes must be Pro gated")


def test_message_edit_gateway_adapter_dispatches_updated_content() -> None:
    runner: Any = WorkflowRunner.__new__(WorkflowRunner)
    captured = []

    async def capture(ctx):
        captured.append(ctx)

    runner._dispatch = capture
    before: Any = FakeMessage("old")
    after: Any = FakeMessage("new text")
    asyncio.run(WorkflowRunner.on_message_edit(runner, before, after))
    assert captured[0].trigger_type == "message_edit"
    assert captured[0].content() == "new text"


def test_message_content_workflow_reaches_action_runtime(monkeypatch) -> None:
    sent = []

    class FakeChannel:
        id = 20
        mention = "<#20>"

        def permissions_for(self, _member):
            return SimpleNamespace(send_messages=True, embed_links=True)

        async def send(self, content=None, *, view=None, **_kwargs):
            if view is not None:
                parts = [
                    item.content
                    for item in view.walk_children()
                    if isinstance(item, discord.ui.TextDisplay)
                ]
                sent.append("\n".join(parts))
            else:
                sent.append(content)
            return SimpleNamespace(id=99)

    channel = FakeChannel()
    guild = SimpleNamespace(
        id=1,
        name="server",
        me=SimpleNamespace(guild_permissions=SimpleNamespace()),
        get_channel=lambda _id: channel,
        get_thread=lambda _id: None,
    )
    monkeypatch.setattr(discord, "TextChannel", FakeChannel)
    message: Any = FakeMessage("alert: outage")
    message.guild = guild
    message.channel = channel
    ctx = TRIGGERS.from_message(message, "message_create")
    workflow = validate_workflow(
        {
            "name": "responder",
            "trigger_type": "message_create",
            "trigger_config": {"contains_text": "outage"},
            "conditions": [{"type": "contains_text", "text": "alert"}],
            "actions": [{"type": "send_message", "message": "Saw: {content}"}],
        }
    )
    assert TRIGGERS.matches(workflow, ctx)
    evaluation = asyncio.run(ConditionEvaluator().evaluate(workflow["conditions"], ctx))
    assert evaluation.passed
    registry = ActionRegistry(SimpleNamespace(user=None))
    result = asyncio.run(
        registry.execute(workflow["actions"][0], ctx, build_variables(ctx), index=0)
    )
    assert result.status == "success"
    assert sent == ["Saw: alert: outage"]


def test_scheduled_workflows_retries_transient_db_connection_error() -> None:
    import asyncpg

    calls = 0

    class FakeEngine:
        async def ensure_schedules(self, guild_id: int) -> None:
            return None

        async def tick_schedules(self) -> list[object]:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise asyncpg.ConnectionDoesNotExistError(
                    "connection was closed in the middle of operation"
                )
            return []

    runner: Any = WorkflowRunner.__new__(WorkflowRunner)
    runner.bot = SimpleNamespace(guilds=[])
    runner.engine = FakeEngine()
    runner._schedules_ready = True

    asyncio.run(WorkflowRunner._scheduled_workflows.coro(runner))
    assert calls == 2
