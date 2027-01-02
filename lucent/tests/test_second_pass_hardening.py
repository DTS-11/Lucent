from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image

from cogs.mod import Mod
from cogs.utility import _extract_dominant_color
from cogs_hidden.safety_hooks import AutoModConfig
from core.entitlements import Tier
from core.logging import SecretRedactionFilter, redact_secrets
from services.protection import ProtectionService
from workflows import actions, conditions, schema, triggers
from workflows.repository import WorkflowRepository


def _make_png_bytes(width: int = 16, height: int = 16, color=(40, 120, 220)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def test_re2_handles_adversarial_redos_patterns_in_linear_time() -> None:
    patterns = [
        "(a+)+$",
        "(a|aa)+$",
        "(a|a?)+$",
        "([a-z]|[a-z][a-z])+$",
        "((a?){25}a{25})",
        "(?:a|a)+$",
        "([()]|a+)+$",
        "(a|aa)+b",
        "(" + "a|" * 45 + "aa)+$",
        r"(\s|\s\s)+$",
        "a*a*a*a*b",
    ]
    probe = (
        "import json, sys, time; sys.path.insert(0, '.'); "
        "from workflows import schema; "
        "pats = json.loads(sys.argv[1]); text = 'a' * 60 + '!'; "
        "t0 = time.perf_counter(); "
        "[schema.compile_regex(p, ignore_case=True).search(text) for p in pats]; "
        "print(round((time.perf_counter() - t0) * 1000, 3))"
    )
    out = subprocess.check_output(
        [sys.executable, "-c", probe, json.dumps(patterns)],
        timeout=3,
        text=True,
    )
    elapsed_ms = float(out.strip())
    assert elapsed_ms < 200.0, f"RE2 adversarial batch took {elapsed_ms}ms"


@pytest.mark.parametrize(
    "bad_pattern",
    [
        r"(a)\1+",
        "(?=a)a",
        "(?!a)b",
        "(?<=a)b",
        "a{100}{100}",
        "a{1001}",
        "[unclosed",
        "x" * 201,
        "",
    ],
)
def test_schema_rejects_unsupported_or_oversized_regex(bad_pattern: str) -> None:
    assert schema.is_safe_regex(bad_pattern) is False
    with pytest.raises(schema.WorkflowValidationError):
        schema._pattern(bad_pattern, "trigger_config.contains_text")


def test_re2_valid_patterns_and_unicode_work_in_triggers_and_conditions() -> None:
    for pattern, sample in [
        ("foo.*", "hello FOO bar"),
        ("^urgent", "Urgent alert"),
        (r"\bwarn\b", "please warn them"),
        ("hello|world", "hi WORLD"),
        ("😀+", "wow 😀😀"),
    ]:
        assert schema.is_safe_regex(pattern) is True
        assert triggers._matches_text(sample, pattern, "regex") is True
        evaluator = conditions.ConditionEvaluator()
        assert evaluator._matches_text(sample, pattern, "regex") is True


@pytest.mark.parametrize(
    ("reason", "expected_soft", "expected_reason"),
    [
        (None, False, None),
        ("spam", False, "spam"),
        ("soft:true", True, None),
        ("soft:true clean up", True, "clean up"),
        ("soft:false stay banned", False, "stay banned"),
        ("soft:true:weird", False, "soft:true:weird"),
        ("soft:yes done", True, "done"),
        ("soft=1 done", True, "done"),
        ("soft:maybe spam", False, "soft:maybe spam"),
        ("yes", False, "yes"),
        ("true", False, "true"),
        ("this is soft:true", False, "this is soft:true"),
    ],
)
def test_ban_soft_flag_parsing_edge_cases(
    reason: str | None, expected_soft: bool, expected_reason: str | None
) -> None:
    bot = SimpleNamespace(
        user=SimpleNamespace(id=999999999999999999),
        yes="ok",
        no="no",
        dispatch=MagicMock(),
    )
    guild = SimpleNamespace(
        id=100000000000000001,
        owner_id=100000000000000002,
        me=SimpleNamespace(top_role=10),
        get_member=lambda _uid: None,
        ban=AsyncMock(),
        unban=AsyncMock(),
    )
    ctx = SimpleNamespace(
        guild=guild,
        author=SimpleNamespace(id=100000000000000003, top_role=9),
        bot=bot,
        send=AsyncMock(),
    )
    cog = Mod.__new__(Mod)
    cog.bot = bot  # type: ignore[assignment]
    cog.moderation = SimpleNamespace(record_manual=AsyncMock())  # type: ignore[assignment]
    cog._ban = AsyncMock()  # type: ignore[method-assign]
    cog._massban = AsyncMock()  # type: ignore[method-assign]

    asyncio.run(
        cog.ban.callback(
            cog,
            ctx,  # type: ignore[arg-type]
            "200000000000000001",
            reason=reason,
        )
    )

    if expected_soft:
        guild.ban.assert_awaited_once()
        guild.unban.assert_awaited_once()
        cog._ban.assert_not_awaited()
        audit_passed = guild.ban.await_args.kwargs["reason"]
        if expected_reason is None:
            assert audit_passed.startswith("Banned by ")
        else:
            assert audit_passed == expected_reason
    else:
        guild.ban.assert_not_awaited()
        cog._ban.assert_awaited_once()
        assert cog._ban.await_args.kwargs["reason"] == expected_reason


def test_protection_detect_rules_enforces_free_cap_and_ignores_overrides_on_downgrade() -> (
    None
):
    service = ProtectionService(pool=None)
    asyncio.run(
        service.set_automod(
            42,
            {
                "enabled": True,
                "banned_words": {"enabled": True, "words": ["bad"]},
                "all_caps": {"enabled": True, "threshold": 70, "min_length": 8},
                "message_spam": {"enabled": True, "threshold": 5, "window_seconds": 6},
                "newline_spam": {"enabled": True, "threshold": 10},
                "join_rate": {"enabled": True, "threshold": 10},
                "overrides": {
                    "999": {
                        "banned_words": {"enabled": False},
                        "all_caps": {"enabled": True, "threshold": 55},
                    }
                },
            },
        )
    )

    free_rules = asyncio.run(service.detect_rules(42, 999, tier=Tier.FREE))
    assert len(free_rules) == 1
    assert free_rules[0][0] == "banned_words"  # override disabling it ignored on Free

    # Content intent unavailable -> Free falls through to 1 allowed metadata module
    free_meta = asyncio.run(
        service.detect_rules(
            42, 999, can_read_message_content=False, tier=Tier.FREE
        )
    )
    assert [m for m, _ in free_meta] == ["message_spam"]

    # Upgrading back to Plus restores multiple Free+Plus modules and channel override
    plus_rules = asyncio.run(service.detect_rules(42, 999, tier=Tier.PLUS))
    plus_map = dict(plus_rules)
    assert "banned_words" not in plus_map  # override honored on Plus
    assert plus_map["all_caps"]["threshold"] == 55
    assert "newline_spam" in plus_map
    assert "join_rate" not in plus_map  # Pro-only

    # Persisted config was never wiped during downgrade evaluation
    persisted = asyncio.run(service.automod(42))
    assert persisted["banned_words"]["enabled"] is True
    assert persisted["join_rate"]["enabled"] is True


def test_secret_redaction_filter_scrubs_tokens_dsns_headers_dicts_and_tracebacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLIENT_SECRET", "super-secret-oauth-value-12345")
    fake_token = ".".join(
        ["MTIzNDU2Nzg5MDEyMzQ1Njc4", "AbCdEf", "abcdefghijklmnopqrstuvwxyz12345"]
    )
    dsn = "postgresql://admin:hunter2@db.example.com:5432/prod"
    webhook = "https://discord.com/api/webhooks/123456789/secretWebhookToken_abc"

    filt = SecretRedactionFilter()
    rec = logging.LogRecord(
        name="bot",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="Failed auth=%s cfg=%s",
        args=(
            f"Authorization: Bot {fake_token}",
            {
                "pg_url": dsn,
                "webhook": webhook,
                "polar_secret": "polar_oat_1234567890abcdef",
                "nested": {"api_key": "whsec_abcdef1234567890"},
                "note": "super-secret-oauth-value-12345",
            },
        ),
        exc_info=None,
    )
    assert filt.filter(rec) is True
    rendered = rec.getMessage()
    for leaked in (
        fake_token,
        "hunter2",
        "secretWebhookToken_abc",
        "polar_oat_1234567890abcdef",
        "whsec_abcdef1234567890",
        "super-secret-oauth-value-12345",
    ):
        assert leaked not in rendered

    try:
        raise RuntimeError(f"boom {dsn} {fake_token}")
    except RuntimeError:
        exc_rec = logging.LogRecord(
            "bot", logging.ERROR, __file__, 2, "err", (), sys.exc_info()
        )
    assert filt.filter(exc_rec) is True
    assert exc_rec.exc_text is not None
    assert "hunter2" not in exc_rec.exc_text
    assert fake_token not in exc_rec.exc_text
    assert "[REDACTED_TOKEN]" in redact_secrets(f"Bearer {fake_token}")


def test_extract_dominant_color_validates_format_size_and_dimensions() -> None:
    color = _extract_dominant_color(_make_png_bytes(16, 16, (30, 140, 210)))
    assert color is not None and len(color) == 3

    assert _extract_dominant_color(b"<svg><script>alert(1)</script></svg>") is None
    assert _extract_dominant_color(b"not an image") is None
    assert _extract_dominant_color(b"x" * (2 * 1024 * 1024 + 1)) is None
    assert _extract_dominant_color(_make_png_bytes(4097, 1)) is None


def test_username_filter_uses_staff_cache_and_invalidates_on_updates() -> None:
    staff_perm = SimpleNamespace(
        kick_members=True,
        ban_members=False,
        administrator=False,
        manage_guild=False,
    )
    normal_perm = SimpleNamespace(
        kick_members=False,
        ban_members=False,
        administrator=False,
        manage_guild=False,
    )
    staff_role = SimpleNamespace(permissions=staff_perm)
    member_role = SimpleNamespace(permissions=normal_perm)

    class _CountingGuild:
        def __init__(self, count: int) -> None:
            self.id = 777
            self.owner_id = 1
            self.scans = 0
            self._members = [
                SimpleNamespace(
                    id=1,
                    display_name="OwnerAdmin",
                    name="owneradmin",
                    roles=[staff_role],
                )
            ] + [
                SimpleNamespace(
                    id=i + 2,
                    display_name=f"Member{i}",
                    name=f"member{i}",
                    roles=[member_role],
                )
                for i in range(count)
            ]

        @property
        def members(self):
            self.scans += 1
            return self._members

    bot = SimpleNamespace(
        allowed_mentions=None,
        db=None,
        dispatch=lambda *a, **k: None,
    )
    cog = AutoModConfig.__new__(AutoModConfig)
    cog.bot = bot  # type: ignore[assignment]
    cog._staff_cache = {}
    cog._module_allowed = AsyncMock(return_value=True)  # type: ignore[method-assign]
    cog._record_join_action = AsyncMock()  # type: ignore[method-assign]
    cog._log = AsyncMock()  # type: ignore[method-assign]

    guild = _CountingGuild(2000)
    cfg = {"username_filter": {"enabled": True, "impersonation_check": True, "similarity": 0.85}}

    for idx in range(25):
        benign = SimpleNamespace(
            id=90000 + idx,
            display_name=f"Visitor{idx}",
            name=f"visitor{idx}",
            guild=guild,
            kick=AsyncMock(),
        )
        asyncio.run(cog._check_username_filter(benign, cfg))  # type: ignore[arg-type]
        benign.kick.assert_not_awaited()

    assert guild.scans == 1

    impersonator = SimpleNamespace(
        id=99999,
        display_name="OwnerAdmln",
        name="owneradmln",
        mention="<@99999>",
        guild=guild,
        kick=AsyncMock(),
    )
    asyncio.run(cog._check_username_filter(impersonator, cfg))  # type: ignore[arg-type]
    impersonator.kick.assert_awaited_once()
    assert guild.scans == 1

    before = SimpleNamespace(display_name="OwnerAdmin", roles=[staff_role], guild=guild)
    after = SimpleNamespace(display_name="RenamedAdmin", roles=[staff_role], guild=guild)
    asyncio.run(cog.on_member_update(before, after))  # type: ignore[arg-type]
    assert guild.id not in cog._staff_cache


def test_workflow_dedupe_is_scoped_per_workflow_id() -> None:
    pool = MagicMock()
    pool.fetchval = AsyncMock(return_value=555)
    pool.execute = AsyncMock()
    repo = WorkflowRepository(pool)

    assert asyncio.run(repo.get_dedupe(10, 20, workflow_id=1)) == 555
    assert "workflow_id=$2" in pool.fetchval.await_args.args[0]
    assert pool.fetchval.await_args.args[2] == 1

    asyncio.run(repo.set_dedupe(10, 20, 888, workflow_id=2))
    assert "ON CONFLICT (guild_id, workflow_id, source_message_id)" in (
        pool.execute.await_args.args[0]
    )
    assert pool.execute.await_args.args[2] == 2

    reg = actions.ActionRegistry(SimpleNamespace(db=pool), repo)
    channel = SimpleNamespace(
        id=1,
        permissions_for=lambda _me: SimpleNamespace(
            send_messages=True, embed_links=True
        ),
        send=AsyncMock(return_value=SimpleNamespace(id=999)),
        fetch_message=AsyncMock(return_value=SimpleNamespace(edit=AsyncMock())),
    )
    reg._channel = lambda *_a, **_k: channel  # type: ignore[method-assign]
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=10, name="G", me=SimpleNamespace(), get_channel=lambda _i: channel),
        trigger_type="message_create",
        member=None,
        message=SimpleNamespace(id=20, content="hi", author="u", jump_url="https://x", attachments=[]),
        channel=channel,
        alert=None,
        event=None,
        emoji=None,
        reaction_count=0,
        role_event=None,
        timezone="UTC",
        extra={},
        user=None,
    )
    res = asyncio.run(
        reg.execute(
            {"type": "send_embed", "title": "T", "dedupe": True},
            ctx,  # type: ignore[arg-type]
            {},
            workflow={"id": 42, "name": "WF"},
            index=0,
        )
    )
    assert res.status == "success"
    assert pool.fetchval.await_args.args[2] == 42
