"""Regression tests covering defects repaired during the system-wide audit."""

from __future__ import annotations

import asyncio
import datetime
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs_hidden.guild_logs import GuildLogs
from cogs_hidden.safety_hooks import (
    INVITE_REGEX,
    AntiAltsConfig,
    _has_zalgo,
    _matches_banned_word,
)
from core.entitlements import Tier
from services.logs import LogService
from services.moderation import ModerationService
from services.scheduler import SchedulerService
from utils.container import _decode_template_data, resolve_template_container_or_none
from utils.ui import _handle_select, _parse_emoji
from workflows.actions import ActionResult
from workflows.conditions import ConditionEvaluator
from workflows.engine import WorkflowEngine
from workflows.repository import WorkflowRepository
from workflows.schema import (
    WorkflowValidationError,
    enforce_tier_limits,
    parse_jsonb,
    validate_workflow,
)
from workflows.triggers import TRIGGERS, WorkflowContext


def test_migration_0009_allows_message_edit_and_enables_archive_rls() -> None:
    sql_path = (
        Path(__file__).resolve().parent.parent
        / "migrations"
        / "0009_allow_message_edit_trigger.sql"
    )
    sql = sql_path.read_text(encoding="utf-8")
    assert "'message_edit'" in sql
    assert "workflow_definitions_trigger_type_check" in sql
    assert "ENABLE ROW LEVEL SECURITY" in sql
    assert "lucent_legacy_%_archive" in sql


def test_scheduler_decodes_json_string_payload_and_continues_after_error() -> None:
    db = MagicMock()
    db.execute = AsyncMock(return_value="UPDATE 1")
    guild = MagicMock(spec=discord.Guild)
    guild.id = 123
    guild.unban = AsyncMock()
    guild.edit = AsyncMock()

    bot = SimpleNamespace(
        db=db,
        user=SimpleNamespace(id=999),
        get_guild=lambda gid: guild if gid == 123 else None,
    )
    scheduler = SchedulerService(bot)
    scheduler.moderation.create_case = AsyncMock()  # type: ignore[method-assign]

    db.fetch = AsyncMock(
        return_value=[
            {
                "task_id": "bad-task",
                "guild_id": 123,
                "kind": "unban",
                "payload": "{not-valid-json",
            },
            {
                "task_id": "good-task",
                "guild_id": 123,
                "kind": "unban",
                "payload": json.dumps({"user_id": 456, "reason": "expired"}),
            },
        ]
    )

    processed = asyncio.run(scheduler.process_due())
    assert processed == 2
    guild.unban.assert_awaited_once()
    scheduler.moderation.create_case.assert_awaited_once()

    assert asyncio.run(scheduler.cancel_task("abc")) is True
    db.execute = AsyncMock(return_value="UPDATE 0")
    assert asyncio.run(scheduler.cancel_task("abc")) is False


def test_template_container_decodes_single_and_double_encoded_jsonb() -> None:
    original = {"title": "Welcome", "description": "Hello {user}"}
    single = json.dumps(original)
    double = json.dumps(single)

    assert _decode_template_data(original) == original
    assert _decode_template_data(single) == original
    assert _decode_template_data(double) == original
    assert _decode_template_data("{broken") is None

    pool = MagicMock()
    pool.fetchrow = AsyncMock(return_value={"data": double})
    container = asyncio.run(
        resolve_template_container_or_none(pool, 7, user="Alice")
    )
    assert container is not None


def test_workflow_parse_jsonb_unwraps_double_encoded_json() -> None:
    raw = {"type": "is_bot", "value": True, "negate": True}
    assert parse_jsonb(json.dumps(json.dumps(raw))) == raw
    with pytest.raises(WorkflowValidationError):
        parse_jsonb("{invalid")


def test_workflow_enforce_tier_limits_rejects_regex_trigger_on_free() -> None:
    with pytest.raises(WorkflowValidationError, match="Regex workflow triggers"):
        asyncio.run(
            enforce_tier_limits(
                None,
                1,
                trigger_config={"contains_text": "foo.*", "match": "regex"},
                conditions=[],
                actions=[{"type": "send_message", "message": "hi"}],
                tier=Tier.FREE,
            )
        )


def test_workflow_repository_casts_previous_result_index_and_updates_payload() -> None:
    pool = MagicMock()
    pool.fetchval = AsyncMock(return_value="success")
    pool.execute = AsyncMock(return_value="UPDATE 1")
    repo = WorkflowRepository(pool)

    status = asyncio.run(repo.previous_action_status(1, 2, 0))
    assert status == "success"
    query = pool.fetchval.await_args.args[0]
    assert "$3::int" in query

    run_at = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
    asyncio.run(
        repo.finish_task("00000000-0000-0000-0000-000000000001", "pending", run_at, {"slot": "2026-01-01"})
    )
    sql = pool.execute.await_args.args[0]
    assert "payload=$3::jsonb" in sql


def test_workflow_event_key_distinguishes_repeatable_events() -> None:
    guild = SimpleNamespace(id=1)
    t1 = datetime.datetime(2026, 1, 1, 12, 0, 0, tzinfo=datetime.timezone.utc)
    t2 = datetime.datetime(2026, 1, 1, 12, 0, 5, tzinfo=datetime.timezone.utc)
    msg1 = SimpleNamespace(id=10, content="a", edited_at=t1, channel=SimpleNamespace(id=20))
    msg2 = SimpleNamespace(id=10, content="b", edited_at=t2, channel=SimpleNamespace(id=20))
    ctx1 = WorkflowContext(guild=guild, trigger_type="message_edit", message=msg1)  # type: ignore[arg-type]
    ctx2 = WorkflowContext(guild=guild, trigger_type="message_edit", message=msg2)  # type: ignore[arg-type]
    assert TRIGGERS.event_key(ctx1) != TRIGGERS.event_key(ctx2)

    react_ctx = WorkflowContext(
        guild=guild,
        trigger_type="reaction_add",
        payload=SimpleNamespace(message_id=10, user_id=20),
        emoji="⭐",
    )  # type: ignore[arg-type]
    assert TRIGGERS.event_key(react_ctx) != TRIGGERS.event_key(react_ctx)


def test_cooldown_not_consumed_when_later_condition_fails() -> None:
    evaluator = ConditionEvaluator()
    cooldown_checker = AsyncMock(return_value=True)

    guild = SimpleNamespace(id=1)
    member = SimpleNamespace(id=2, bot=False, roles=[])
    ctx = WorkflowContext(guild=guild, trigger_type="message_create", member=member)  # type: ignore[arg-type]

    conditions = [
        {"type": "cooldown_sec", "seconds": 60, "scope": "user"},
        {"type": "is_bot", "value": True},
    ]
    evaluation = asyncio.run(
        evaluator.evaluate(
            conditions,
            ctx,
            workflow_id=7,
            guild_id=1,
            cooldown_checker=cooldown_checker,
            consume_cooldowns=False,
        )
    )
    assert evaluation.passed is False
    cooldown_checker.assert_awaited_once()
    assert cooldown_checker.await_args.kwargs.get("consume") is False


def test_workflow_engine_marks_run_failed_when_all_actions_fail() -> None:
    repo = MagicMock()
    repo.list_enabled = AsyncMock(
        return_value=[
            validate_workflow(
                {
                    "name": "Fail WF",
                    "enabled": True,
                    "trigger_type": "member_join",
                    "trigger_config": {},
                    "conditions": [],
                    "actions": [{"type": "send_dm", "message": "hi"}],
                }
            )
            | {"id": 99, "definition_id": "00000000-0000-0000-0000-000000000099"}
        ]
    )
    repo.start_run = AsyncMock(return_value="run-55")
    repo.finish_run = AsyncMock()
    repo.record_run_start = AsyncMock(return_value=55)
    repo.record_run_finish = AsyncMock()
    repo.get_cooldown = AsyncMock(return_value=None)
    repo.set_cooldown = AsyncMock()

    bot = SimpleNamespace(db=None, can_read_message_content=True, entitlements=None)
    engine = WorkflowEngine(bot, repository=repo)
    engine.actions.execute = AsyncMock(  # type: ignore[method-assign]
        return_value=ActionResult(index=0, type="send_dm", status="failed", detail="DMs closed")
    )

    guild = SimpleNamespace(id=1, name="Test")
    member = SimpleNamespace(id=2, name="alice", mention="<@2>", bot=False, roles=[])
    ctx = WorkflowContext(guild=guild, trigger_type="member_join", member=member)  # type: ignore[arg-type]

    asyncio.run(engine.dispatch(ctx))
    assert repo.finish_run.await_args.args[1] == "failed"
    assert "DMs closed" in (repo.finish_run.await_args.args[3] or "")


def test_safety_regex_zalgo_and_word_boundary_helpers() -> None:
    assert INVITE_REGEX.search("join https://DISCORD.COM/INVITE/AbC-123 now")
    assert INVITE_REGEX.search("discord.gg/test123")
    assert not _has_zalgo("café e\u0301")
    assert _has_zalgo("h\u0300\u0301\u0302\u0303ello")
    assert not _matches_banned_word("hello class", "hell")
    assert not _matches_banned_word("hello class", "ass")
    assert _matches_banned_word("what a badword!", "badword")


def test_antialt_level2_does_not_ban_on_first_join() -> None:
    prot = MagicMock()
    prot.antialt_enabled = AsyncMock(return_value=True)
    prot.antialt = AsyncMock(
        return_value={"enabled": True, "min_age": 7, "level": 2, "restricted_role": None}
    )
    logs = MagicMock()
    logs.is_enabled = AsyncMock(return_value=False)
    mod = MagicMock()
    mod.recent_antialt_kick = AsyncMock(return_value=None)
    mod.record_antialt = AsyncMock()
    mod.create_case = AsyncMock()

    bot = SimpleNamespace(
        db=None,
        user=SimpleNamespace(id=999),
        dispatch=MagicMock(),
        allowed_mentions=discord.AllowedMentions.none(),
    )
    guild = MagicMock(spec=discord.Guild)
    guild.id = 10
    guild.name = "G"
    guild.me = SimpleNamespace(
        guild_permissions=SimpleNamespace(kick_members=True, ban_members=True)
    )
    member = MagicMock(spec=discord.Member)
    member.id = 20
    member.bot = False
    member.guild = guild
    member.name = "newbie"
    member.mention = "<@20>"
    member.created_at = datetime.datetime.now(
        datetime.timezone.utc
    ) - datetime.timedelta(hours=1)
    member.send = AsyncMock()
    member.kick = AsyncMock()
    member.ban = AsyncMock()

    async def scenario() -> None:
        cog = AntiAltsConfig(bot)  # type: ignore[arg-type]
        cog.protection = prot
        cog.logs = logs
        cog.moderation = mod
        await cog.antialt_member_join(member)

    asyncio.run(scenario())
    member.kick.assert_awaited_once()
    member.ban.assert_not_awaited()


def test_moderation_resolve_identifier_rejects_cross_user_uuid() -> None:
    case_uuid = "12345678-1234-1234-1234-1234567890ab"
    db = MagicMock()
    db.fetchrow = AsyncMock(
        return_value={
            "case_id": case_uuid,
            "guild_id": 1,
            "subject_user_id": 999,
            "action_type": "warn",
        }
    )
    service = ModerationService(db)

    result = asyncio.run(
        service.resolve_identifier(1, case_uuid, subject_user_id=42)
    )
    assert result is None


def test_log_service_preserves_explicit_empty_modules() -> None:
    db = MagicMock()
    db.fetchrow = AsyncMock(
        return_value={"guild_id": 1, "log_channel_id": 10, "log_modules": []}
    )
    logs = LogService(db)
    cfg = asyncio.run(logs.get(1))
    assert cfg["log_modules"] == []


def test_guild_logs_explicit_empty_modules_disables_all() -> None:
    db = MagicMock()
    db.fetchrow = AsyncMock(return_value={"log_channel_id": 10, "log_modules": []})
    bot = SimpleNamespace(db=db, entitlements=None, get_guild=lambda _gid: None)
    cog = GuildLogs(bot)  # type: ignore[arg-type]
    assert asyncio.run(cog.check_log_enabled(1, "mod")) is False


def test_ui_parse_emoji_rejects_plain_ascii_word() -> None:
    assert _parse_emoji("hello") is None
    assert _parse_emoji("not_an_emoji") is None
    custom = _parse_emoji("<:star:123456789012345678>")
    assert custom is not None and custom.id == 123456789012345678


def test_role_menu_select_enforces_single_mode_and_max_selections() -> None:
    role1 = MagicMock(spec=discord.Role)
    role1.id = 111
    role1.position = 1
    role1.managed = False
    role1.is_default = lambda: False

    role2 = MagicMock(spec=discord.Role)
    role2.id = 222
    role2.position = 1
    role2.managed = False
    role2.is_default = lambda: False

    guild = MagicMock(spec=discord.Guild)
    guild.id = 1
    guild.me = SimpleNamespace(
        top_role=SimpleNamespace(position=10),
        guild_permissions=SimpleNamespace(manage_roles=True),
    )
    guild.get_role = lambda rid: {111: role1, 222: role2}.get(rid)

    member = MagicMock(spec=discord.Member)
    member.roles = []
    member.add_roles = AsyncMock()
    member.remove_roles = AsyncMock()

    db = MagicMock()
    db.fetchrow = AsyncMock(
        return_value={
            "id": 7,
            "guild_id": 1,
            "enabled": True,
            "mode": "single",
            "max_selections": None,
            "required_role_id": None,
        }
    )
    db.fetch = AsyncMock(return_value=[{"role_id": 111}, {"role_id": 222}])

    interaction = MagicMock(spec=discord.Interaction)
    interaction.client = SimpleNamespace(db=db, no="x", yes="ok", entitlements=None)
    interaction.guild = guild
    interaction.user = member
    interaction.response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock())
    interaction.followup = SimpleNamespace(send=AsyncMock())

    asyncio.run(_handle_select(interaction, 7, ["111", "222"]))
    member.add_roles.assert_not_awaited()
    interaction.response.send_message.assert_awaited_once()
