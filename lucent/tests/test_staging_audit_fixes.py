"""Regression tests for bugs reproduced and fixed during final staging audit."""

from __future__ import annotations

import asyncio
import datetime
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs.mod import Mod
from cogs.safety import AutoModeration
from cogs.templates import Templates
from cogs.tickets import Tickets
from cogs_hidden.interactions import RoleMenuEvents
from cogs_hidden.safety_hooks import AutoModConfig
from core.bot import INITIAL_EXTENSIONS, SUB_EXTENSIONS, Lucent
from core.entitlements import Limit, Tier, limit_for_tier, tier_from_row
from services.moderation import ModerationService
from services.protection import _normalize, _parse_jsonb
from utils.container import container_from_data, resolve_template_container
from utils.ui import TicketSettings
from workflows.actions import ActionRegistry, build_variables
from workflows.conditions import _compiled
from workflows.engine import WorkflowEngine
from workflows.runner import WorkflowRunner
from workflows.schema import WorkflowValidationError, validate_workflow
from workflows.triggers import WorkflowContext


def _role(pos: int) -> MagicMock:
    r = MagicMock(spec=discord.Role)
    r.position = pos
    r.is_default.return_value = False
    r.managed = False
    r.__le__ = lambda self, o: self.position <= getattr(o, "position", 0)
    r.__lt__ = lambda self, o: self.position < getattr(o, "position", 0)
    r.__ge__ = lambda self, o: self.position >= getattr(o, "position", 0)
    r.__gt__ = lambda self, o: self.position > getattr(o, "position", 0)
    return r


def test_workflow_runner_extension_reloads_cleanly() -> None:
    async def run() -> None:
        bot = Lucent()
        bot.db = None
        for ext in INITIAL_EXTENSIONS + SUB_EXTENSIONS:
            await bot.load_extension(ext)
        try:
            await bot.reload_extension("cogs_hidden.workflow_runner")
            assert bot.get_cog("WorkflowRunner") is not None
        finally:
            await bot.close()

    asyncio.run(run())


def test_moderation_create_case_idempotency_is_guild_scoped() -> None:
    db = MagicMock()
    db.fetchrow = AsyncMock(side_effect=[None, None])
    mod = ModerationService(db)
    res = asyncio.run(
        mod.create_case(2, 51, 61, "warn", reason="g2", idempotency_key="shared-key")
    )
    assert res is None
    followup_sql = db.fetchrow.await_args_list[1].args[0]
    assert "guild_id=$1" in followup_sql
    assert db.fetchrow.await_args_list[1].args[1] == 2


def test_moderation_case_edits_supports_guild_isolation() -> None:
    db = MagicMock()
    db.fetch = AsyncMock(return_value=[])
    mod = ModerationService(db)
    asyncio.run(mod.case_edits("uuid-1", guild_id=42))
    sql, arg1, arg2 = db.fetch.await_args.args
    assert "JOIN moderation_cases" in sql
    assert "guild_id=$2" in sql
    assert arg1 == "uuid-1" and arg2 == 42


def test_container_rejects_unsafe_urls_and_scopes_templates_by_guild() -> None:
    c = container_from_data(
        {
            "title": "Hello",
            "url": "javascript:alert(1)",
            "author": {"name": "Bot", "url": "file:///etc/passwd"},
            "image": {"url": "data:text/html,hi"},
            "thumbnail": {"url": "https://example.com/ok.png"},
            "color": "#zzzzzz",
        }
    )
    texts = [
        item.content
        for item in c.walk_children()
        if isinstance(item, discord.ui.TextDisplay)
    ]
    joined = "\n".join(texts)
    assert "javascript:" not in joined
    assert "file://" not in joined

    pool = MagicMock()
    pool.fetchrow = AsyncMock(return_value=None)
    fallback = discord.ui.Container()
    out = asyncio.run(resolve_template_container(pool, 7, fallback, guild_id=99))
    assert out is fallback
    sql, tid, gid = pool.fetchrow.await_args.args
    assert "guild_id=$2" in sql
    assert (tid, gid) == (7, 99)


def test_protection_unwraps_double_jsonb_and_clamps_bounds() -> None:
    assert _parse_jsonb(json.dumps(json.dumps({"enabled": True}))) == {"enabled": True}
    cfg = _normalize(
        "automod",
        {
            "warn_decay_days": 9999999999,
            "thresholds": [{"warns": "bad", "action": "kick"}, {"warns": 3, "action": "ban"}],
            "overrides": {"123": "invalid"},
        },
    )
    assert cfg["warn_decay_days"] == 3650
    assert cfg["thresholds"] == [{"warns": 3, "action": "ban"}]
    assert cfg["overrides"] == {}

    aa = _normalize("antialt", {"level": 99, "min_age": 9999999999})
    assert aa["level"] == 3
    assert aa["min_age"] == 36500


def test_entitlements_handles_naive_and_iso_period_end() -> None:
    future_naive = (
        datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=5)
    ).replace(tzinfo=None)
    past_iso = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)
    ).isoformat()
    assert (
        tier_from_row({"tier": 2, "status": "active", "current_period_end": future_naive})
        is Tier.PRO
    )
    assert (
        tier_from_row({"tier": 2, "status": "canceled", "current_period_end": past_iso})
        is Tier.FREE
    )
    assert limit_for_tier(Limit.TEMPLATES_MAX, Tier.FREE) == 3
    assert limit_for_tier(Limit.TEMPLATES_MAX, Tier.PLUS) == 15
    assert limit_for_tier(Limit.TEMPLATES_MAX, Tier.PRO) == 100


def test_ban_parses_plain_reason_and_soft_flag_without_bad_bool() -> None:
    bot = MagicMock()
    bot.user = SimpleNamespace(id=999)
    bot.yes = "yes"
    bot.no = "no"
    bot.db = None
    bot.dispatch = MagicMock()
    cog = Mod(bot)
    cog._ban = AsyncMock()
    cog._massban = AsyncMock()

    guild = MagicMock(spec=discord.Guild)
    guild.id = 1
    guild.owner_id = 1
    guild.me = SimpleNamespace(top_role=_role(20))
    member = SimpleNamespace(id=555, top_role=_role(1))
    guild.get_member = MagicMock(return_value=member)
    guild.ban = AsyncMock()
    guild.unban = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500, reason="err"), "fail"))
    cog.moderation = MagicMock()
    cog.moderation.record_manual = AsyncMock()

    ctx = SimpleNamespace(guild=guild, author=SimpleNamespace(id=10, top_role=_role(15)), bot=bot, send=AsyncMock())

    target_id = "555555555555555555"
    member.id = int(target_id)
    # Plain reason starting with non-boolean word routes to permanent _ban
    asyncio.run(cog.ban.callback(cog, ctx, target_id, reason="spam"))
    cog._ban.assert_awaited_once_with(ctx, target_id, reason="spam")

    # soft:true with unban failure records ban honestly
    asyncio.run(cog.ban.callback(cog, ctx, target_id, reason="soft:true purge spam"))
    cog.moderation.record_manual.assert_awaited_once()
    assert cog.moderation.record_manual.await_args.args[3] == "ban"
    sent_view = ctx.send.await_args.kwargs["view"]
    text = "\n".join(i.content for i in sent_view.walk_children() if isinstance(i, discord.ui.TextDisplay))
    assert "unban failed" in text.lower()


def test_automod_invite_exact_match_edit_listener_and_error_isolation() -> None:
    async def run() -> None:
        bot = SimpleNamespace(
            db=None,
            user=SimpleNamespace(id=999),
            dispatch=MagicMock(),
            allowed_mentions=discord.AllowedMentions.none(),
            can_read_message_content=True,
            fetch_invite=AsyncMock(return_value=SimpleNamespace(guild=SimpleNamespace(id=999999))),
            send_log=AsyncMock(),
            get_guild=lambda _id: None,
            wait_until_ready=AsyncMock(),
        )
        am = AutoModConfig(bot)  # type: ignore[arg-type]
        try:
            am._delete = AsyncMock()
            am._send = AsyncMock()

            # Substring of whitelisted invite must NOT bypass!
            msg_inv = SimpleNamespace(
                guild=SimpleNamespace(id=1),
                channel=SimpleNamespace(id=10),
                author=SimpleNamespace(id=2, mention="<@2>"),
                content="join https://discord.gg/a right now",
            )
            assert await am._invites(msg_inv, {"whitelist": ["apple"]}) is True

            # Exact whitelisted code IS allowed
            msg_ok = SimpleNamespace(
                guild=SimpleNamespace(id=1),
                channel=SimpleNamespace(id=10),
                author=SimpleNamespace(id=2, mention="<@2>"),
                content="join https://discord.gg/apple",
            )
            assert await am._invites(msg_ok, {"whitelist": ["https://discord.gg/apple"]}) is False

            # Single module exception does not disable subsequent protection modules
            am.protection = SimpleNamespace(
                automod_enabled=AsyncMock(return_value=True),
                detect_rules=AsyncMock(
                    return_value=[
                        ("all_caps", {"threshold": "bad", "min_length": 1}),
                        ("banned_words", {"words": ["badword"]}),
                    ]
                ),
                tier_for=AsyncMock(return_value=Tier.FREE),
                required_tier=lambda _m: Tier.FREE,
                warn_decay_days=AsyncMock(return_value=0),
                thresholds=AsyncMock(return_value=[]),
            )
            am.moderation = SimpleNamespace(record_automod=AsyncMock(), warn_count=AsyncMock(return_value=1))
            before = SimpleNamespace(content="clean")
            after = SimpleNamespace(
                guild=SimpleNamespace(id=1),
                channel=SimpleNamespace(id=10, mention="<#10>"),
                author=SimpleNamespace(id=3, bot=False, mention="<@3>"),
                content="edited badword here",
                delete=AsyncMock(),
            )
            await am.on_message_edit(before, after)  # type: ignore[arg-type]
            am.moderation.record_automod.assert_awaited_once()
        finally:
            am.scheduler.stop()

    asyncio.run(run())


def test_automod_check_warn_threshold_enforces_downgraded_tier() -> None:
    async def run() -> None:
        bot = SimpleNamespace(
            db=None,
            user=SimpleNamespace(id=999),
            dispatch=MagicMock(),
            allowed_mentions=discord.AllowedMentions.none(),
            get_guild=MagicMock(),
            wait_until_ready=AsyncMock(),
        )
        member = SimpleNamespace(id=5, mention="<@5>", send=AsyncMock(), ban=AsyncMock())
        guild = SimpleNamespace(
            id=1,
            name="G",
            me=SimpleNamespace(guild_permissions=SimpleNamespace(ban_members=True)),
            get_member=lambda uid: member if uid == 5 else None,
        )
        bot.get_guild.return_value = guild
        am = AutoModConfig(bot)  # type: ignore[arg-type]
        try:
            am.protection = SimpleNamespace(
                thresholds=AsyncMock(
                    return_value=[
                        {"warns": 2, "action": "tempban", "unban_days": 7},
                        {"warns": 3, "action": "ban"},
                    ]
                ),
                tier_for=AsyncMock(return_value=Tier.FREE),
                warn_decay_days=AsyncMock(return_value=30),
            )
            am.moderation = SimpleNamespace(warn_count=AsyncMock(return_value=5), record_automod=AsyncMock())
            await am.check_warn_threshold(5, 1)
            member.ban.assert_not_awaited()
        finally:
            am.scheduler.stop()

    asyncio.run(run())


def test_workflow_blocks_redos_and_privileged_scheduled_task_kinds() -> None:
    # Linear-time RE2 rejects backreferences/lookarounds while executing
    # backtracking-prone patterns like `(a+)+$` in O(n) time without hanging.
    with pytest.raises(WorkflowValidationError, match="RE2"):
        validate_workflow(
            {
                "name": "ReDoS",
                "trigger_type": "message_create",
                "trigger_config": {"contains_text": r"(a)\1+$", "match": "regex"},
                "conditions": [],
                "actions": [{"type": "send_message", "message": "x"}],
            }
        )
    assert _compiled(r"(a)\1+$") is None
    compiled = _compiled("(a+)+$")
    assert compiled is not None and compiled.search("a" * 40 + "!") is None

    with pytest.raises(WorkflowValidationError):
        validate_workflow(
            {
                "name": "Escalate",
                "trigger_type": "member_join",
                "trigger_config": {},
                "conditions": [],
                "actions": [
                    {
                        "type": "set_scheduled_task",
                        "kind": "unban",
                        "delay_seconds": 10,
                        "payload": {"user_id": "123"},
                    }
                ],
            }
        )


def test_workflow_notify_staff_neutralizes_untrusted_role_ping_injection() -> None:
    guild = SimpleNamespace(id=1, name="G", me=SimpleNamespace(id=999))
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 10
    channel.permissions_for = MagicMock(return_value=SimpleNamespace(send_messages=True))
    channel.send = AsyncMock()
    guild.get_channel = MagicMock(return_value=channel)
    msg = SimpleNamespace(
        content="hi <@&123456789012345678> @everyone @here",
        jump_url="https://discord.com/x",
        author=SimpleNamespace(id=2, name="alice", mention="<@2>"),
    )
    ctx = WorkflowContext(guild=guild, trigger_type="message_create", message=msg, channel=channel)  # type: ignore[arg-type]
    registry = ActionRegistry(SimpleNamespace(db=None, user=SimpleNamespace(id=999)))
    vars_ = build_variables(ctx)
    res = asyncio.run(
        registry.execute(
            {"type": "notify_staff", "channel_id": 10, "message": "<@&999> Alert: {content}"},
            ctx,
            vars_,
        )
    )
    assert res.status == "success"
    sent_view = channel.send.await_args.kwargs["view"]
    text = "\n".join(i.content for i in sent_view.walk_children() if isinstance(i, discord.ui.TextDisplay))
    assert "<@&999> Alert:" in text
    assert "<@&123456789012345678>" not in text
    assert "@everyone" not in text
    assert "@here" not in text


def test_workflow_runner_skips_fetch_message_without_reaction_workflow() -> None:
    async def run() -> None:
        bot = SimpleNamespace(db=None, get_guild=MagicMock(), wait_until_ready=AsyncMock())
        runner = WorkflowRunner(bot)  # type: ignore[arg-type]
        try:
            runner.engine.workflows_for = AsyncMock(return_value=[])  # type: ignore[method-assign]
            channel = MagicMock(spec=discord.TextChannel)
            channel.fetch_message = AsyncMock()
            guild = SimpleNamespace(id=1, get_channel=lambda _cid: channel, get_thread=lambda _cid: None)
            bot.get_guild.return_value = guild
            payload = SimpleNamespace(guild_id=1, channel_id=10, message_id=20, emoji="⭐", member=None, user_id=3)
            await runner.on_raw_reaction_add(payload)  # type: ignore[arg-type]
            channel.fetch_message.assert_not_awaited()
        finally:
            runner._scheduled_workflows.cancel()
            runner._workflow_history_cleanup.cancel()

    asyncio.run(run())


def test_workflow_engine_prunes_expired_seen_events() -> None:
    bot = SimpleNamespace(db=None, can_read_message_content=True, entitlements=None)
    repo = MagicMock()
    repo.available = False
    repo.finish_run = AsyncMock()
    wf = validate_workflow(
        {
            "name": "W",
            "trigger_type": "message_create",
            "trigger_config": {},
            "conditions": [],
            "actions": [{"type": "send_message", "message": "ok"}],
        }
    ) | {"id": 1, "definition_id": "00000000-0000-0000-0000-000000000001"}
    repo.list_enabled = AsyncMock(return_value=[wf])
    eng = WorkflowEngine(bot, repository=repo)
    eng.actions.execute = AsyncMock(  # type: ignore[method-assign]
        return_value=SimpleNamespace(to_dict=lambda: {"index": 0, "type": "send_message", "status": "success", "detail": ""})
    )
    eng._seen_events = {f"1:1:old-{i}": 0.0 for i in range(2005)}
    msg = SimpleNamespace(
        id=99999,
        content="hi",
        jump_url="https://discord.com/x",
        author=SimpleNamespace(id=1, bot=False, mention="<@1>", name="a"),
        channel=SimpleNamespace(id=2, mention="<#2>", name="gen"),
    )
    ctx = WorkflowContext(guild=SimpleNamespace(id=1, name="G"), trigger_type="message_create", message=msg, channel=msg.channel)  # type: ignore[arg-type]
    asyncio.run(eng.dispatch(ctx))
    assert len(eng._seen_events) < 10


def test_ticket_settings_transcript_fetches_uncached_thread() -> None:
    bot = MagicMock()
    bot.db = None
    bot.yes = "yes"
    bot.no = "no"
    bot.entitlements = SimpleNamespace(has_feature=AsyncMock(return_value=True))
    view = TicketSettings(0, bot)
    thread = MagicMock(spec=discord.Thread)
    guild = MagicMock(spec=discord.Guild)
    guild.id = 1
    guild.get_thread = MagicMock(return_value=None)
    guild.fetch_channel = AsyncMock(return_value=thread)
    member = MagicMock(spec=discord.Member)
    member.guild_permissions = SimpleNamespace(
        manage_threads=True, manage_channels=False, manage_messages=False
    )
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = guild
    interaction.channel_id = 777
    interaction.user = member
    interaction.response = SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock())
    interaction.followup = SimpleNamespace(send=AsyncMock())

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("utils.ui.chat_exporter.quick_export", AsyncMock())
        asyncio.run(view._ticket_transcript(interaction))
    guild.fetch_channel.assert_awaited_once_with(777)
    interaction.followup.send.assert_awaited_once()


def test_role_menu_sync_advances_past_dead_message() -> None:
    bot = SimpleNamespace(db=MagicMock(), wait_until_ready=AsyncMock())
    t0 = datetime.datetime(2026, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)
    t1 = datetime.datetime(2026, 1, 1, 0, 1, 0, tzinfo=datetime.timezone.utc)
    bot.db.fetch = AsyncMock(return_value=[{"id": 1, "guild_id": 10, "updated_at": t1}])
    cog = RoleMenuEvents(bot)  # type: ignore[arg-type]
    cog._last_sync_at = t0
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("cogs_hidden.interactions.refresh_menu", AsyncMock(return_value=False))
        asyncio.run(cog.sync_updated_menus_once())
    assert cog._last_sync_at == t1


def test_safety_decay_and_tickets_delete_resilience() -> None:
    bot = MagicMock()
    bot.yes = "yes"
    bot.no = "no"
    bot.db = MagicMock()
    ctx = SimpleNamespace(guild=SimpleNamespace(id=1, get_channel=lambda _id: SimpleNamespace()), send=AsyncMock())
    am = AutoModeration(bot)
    asyncio.run(am.automod_decay.callback(am, ctx, 9999999999))
    assert "3650" in "\n".join(
        i.content for i in ctx.send.await_args.kwargs["view"].walk_children() if isinstance(i, discord.ui.TextDisplay)
    )

    ch = MagicMock(spec=discord.TextChannel)
    ch.fetch_message = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403, reason="no"), "no"))
    t_cog = Tickets(bot)
    t_cog.tickets = SimpleNamespace(
        get_panel=AsyncMock(return_value={"id": 1, "name": "Support", "channel_id": 5, "message_id": 6}),
        delete_panel=AsyncMock(),
    )
    ctx_t = SimpleNamespace(guild=SimpleNamespace(id=1, get_channel=lambda _id: ch), send=AsyncMock())
    asyncio.run(t_cog.tdelete.callback(t_cog, ctx_t, 1))
    t_cog.tickets.delete_panel.assert_awaited_once_with(1, 1)


def test_templates_enforces_name_and_recursion_error() -> None:
    bot = MagicMock()
    bot.db = MagicMock()
    bot.no = "no"
    bot.yes = "yes"
    bot.entitlements = SimpleNamespace(tier_for=AsyncMock(return_value=Tier.FREE))
    cog = Templates(bot)
    ctx = SimpleNamespace(guild=SimpleNamespace(id=1), author=SimpleNamespace(id=2), send=AsyncMock())
    asyncio.run(cog.template_create.callback(cog, ctx, "x" * 101, json_data='{"title":"hi"}'))
    assert "1 and 100" in "\n".join(
        i.content for i in ctx.send.await_args.kwargs["view"].walk_children() if isinstance(i, discord.ui.TextDisplay)
    )
