"""Deterministic workflow condition evaluation.

Conditions never execute user code. Regular expressions are capped in both
pattern and input length, cached, and evaluated on a bounded copy of the event
text. ``negate`` is supported uniformly on every condition type.
"""

from __future__ import annotations

import datetime
import functools
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo

import discord

from workflows import schema
from workflows.triggers import WorkflowContext

logger = logging.getLogger("bot")

_LINK_REGEX = re.compile(
    r"https?://|discord\.(gg|io|me|li)/|discordapp\.com|discord\.com/invite/",
    re.IGNORECASE,
)
_MAX_INPUT = 4000
_COOLDOWN_TTL = 86400


@dataclass(frozen=True)
class ConditionResult:
    type: str
    passed: bool
    negate: bool = False
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "passed": self.passed,
            "negate": self.negate,
            "detail": self.detail[:200],
        }


@dataclass
class Evaluation:
    results: list[ConditionResult] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(result.passed for result in self.results)

    def as_dicts(self) -> list[dict[str, Any]]:
        return [result.to_dict() for result in self.results]


@functools.lru_cache(maxsize=256)
def _compiled(pattern: str) -> Any | None:
    return schema.compile_regex(pattern, ignore_case=True)


class ConditionEvaluator:
    """Evaluate validated conditions against a normalized event context."""

    def __init__(self) -> None:
        self._memory_cooldowns: dict[tuple[int, int, str], float] = {}

    @staticmethod
    def _text(text: Any) -> str:
        return str(text or "")[:_MAX_INPUT]

    def _matches_text(self, text: str, expected: str, match: str) -> bool:
        text = self._text(text)
        if match == "exact":
            return text.lower() == expected.lower()
        if match == "starts_with":
            return text.lower().startswith(expected.lower())
        if match == "regex":
            compiled = _compiled(expected)
            return bool(compiled and compiled.search(text))
        return expected.lower() in text.lower()

    @staticmethod
    def _source(ctx: WorkflowContext) -> dict[str, Any]:
        return ctx.alert or ctx.event or {}

    async def evaluate(
        self,
        conditions: list[dict[str, Any]],
        ctx: WorkflowContext,
        *,
        workflow_id: int | None = None,
        guild_id: int | None = None,
        cooldown_checker: Any = None,
        previous_result_checker: Any = None,
        consume_cooldowns: bool = True,
    ) -> Evaluation:
        """Return structured results; evaluation stops at the first failure."""

        evaluation = Evaluation()
        guild_id = guild_id if guild_id is not None else ctx.guild.id
        for condition in conditions:
            kind = condition.get("type", "")
            negate = bool(condition.get("negate", False))
            base, detail = await self._base(
                kind,
                condition,
                ctx,
                workflow_id,
                guild_id,
                cooldown_checker,
                previous_result_checker,
                negate,
                consume_cooldowns=consume_cooldowns,
            )
            passed = base != negate
            evaluation.results.append(ConditionResult(kind, passed, negate, detail))
            if not passed:
                break
        return evaluation

    async def consume_cooldowns(
        self,
        conditions: list[dict[str, Any]],
        ctx: WorkflowContext,
        *,
        workflow_id: int | None = None,
        guild_id: int | None = None,
        cooldown_checker: Any = None,
    ) -> bool:
        """Atomically consume non-negated cooldown conditions after a run is accepted."""

        guild_id = guild_id if guild_id is not None else ctx.guild.id
        for condition in conditions:
            if condition.get("type") != "cooldown_sec" or bool(
                condition.get("negate", False)
            ):
                continue
            ready, _ = await self._cooldown(
                condition,
                ctx,
                workflow_id,
                guild_id,
                cooldown_checker,
                False,
                consume=True,
            )
            if not ready:
                return False
        return True

    async def _base(
        self,
        kind: str,
        condition: dict[str, Any],
        ctx: WorkflowContext,
        workflow_id: int | None,
        guild_id: int,
        cooldown_checker: Any,
        previous_result_checker: Any,
        negate: bool,
        *,
        consume_cooldowns: bool = True,
    ) -> tuple[bool, str]:
        if kind == "account_age_lt":
            created = getattr(ctx.member, "created_at", None)
            if created is None:
                return False, "no account timestamp"
            age = (
                datetime.datetime.now(datetime.timezone.utc) - created
            ).total_seconds() / 86400
            return age < int(condition["days"]), f"age={age:.2f}d"

        if kind == "has_permission":
            member = ctx.member
            permissions = getattr(member, "guild_permissions", None)
            return bool(
                getattr(permissions, condition["permission"], False)
            ), "permission"

        if kind == "time_window":
            now = datetime.datetime.now(ZoneInfo(condition.get("timezone", "UTC")))
            days = condition.get("days", list(range(7)))
            start_h, start_m = (int(part) for part in condition["start"].split(":"))
            end_h, end_m = (int(part) for part in condition["end"].split(":"))
            current = now.hour * 60 + now.minute
            start, end = start_h * 60 + start_m, end_h * 60 + end_m
            in_range = (
                (start <= current < end)
                if start <= end
                else (current >= start or current < end)
            )
            return now.weekday() in days and in_range, "local time"

        if kind == "previous_result":
            if previous_result_checker is not None and workflow_id is not None:
                status = await previous_result_checker(
                    workflow_id, guild_id, int(condition["index"])
                )
                return status == condition["status"], "previous workflow run"
            source = ctx.event or ctx.alert or {}
            results = (
                source.get("previous_results")
                or ctx.extra.get("previous_results")
                or []
            )
            index = int(condition["index"])
            if (
                not isinstance(results, list)
                or index >= len(results)
                or not isinstance(results[index], dict)
            ):
                return False, "no prior result"
            return str(results[index].get("status")) == condition[
                "status"
            ], "prior result"

        if kind == "contains_link":
            return bool(_LINK_REGEX.search(self._text(ctx.content()))), "content"

        if kind == "contains_text":
            matched = self._matches_text(
                ctx.content(),
                str(condition["text"]),
                str(condition.get("match", "contains")),
            )
            return matched, "content"

        if kind == "has_role":
            roles = getattr(ctx.member, "roles", []) or []
            return any(
                getattr(role, "id", None) == condition["role_id"] for role in roles
            ), "roles"

        if kind == "channel_in":
            channel_id = getattr(ctx.channel, "id", None)
            return channel_id in set(condition.get("channel_ids") or []), "channel"

        if kind == "cooldown_sec":
            return await self._cooldown(
                condition,
                ctx,
                workflow_id,
                guild_id,
                cooldown_checker,
                negate,
                consume=consume_cooldowns and not negate,
            )

        if kind == "is_bot":
            user = ctx.user
            return bool(getattr(user, "bot", False)) == bool(condition["value"]), "user"

        if kind == "emoji_is":
            return ctx.emoji == condition.get("emoji"), "emoji"

        if kind == "reaction_count_gte":
            return ctx.reaction_count >= int(condition["count"]), "reaction count"

        if kind == "not_self_react":
            if not condition.get("enabled", True):
                return True, "disabled"
            reactor = getattr(ctx.payload, "user_id", None)
            if reactor is None:
                reactor = ctx.extra.get("user_id")
            author = getattr(ctx.message.author, "id", None) if ctx.message else None
            return author is not None and reactor is not None and int(author) != int(
                reactor
            ), "reactor"

        if kind == "safety_source":
            source = str(self._source(ctx).get("source", ""))
            return source == str(condition["source"]), "source"

        if kind == "safety_module":
            module = str(self._source(ctx).get("module", ""))
            return module == str(condition["module"]), "module"

        if kind == "moderation_action":
            event = self._source(ctx)
            action = str(event.get("action_type") or event.get("action") or "")
            return action == str(condition["action"]), "action"

        logger.warning("Unknown workflow condition type %s", kind)
        return False, "unknown condition"

    async def _cooldown(
        self,
        condition: dict[str, Any],
        ctx: WorkflowContext,
        workflow_id: int | None,
        guild_id: int,
        checker: Any,
        negate: bool,
        *,
        consume: bool = True,
    ) -> tuple[bool, str]:
        scope = str(condition.get("scope", "user"))
        if scope == "user":
            scope_id = ctx.user_id or 0
        elif scope == "guild":
            scope_id = guild_id
        else:
            scope_id = 0
        key = f"cooldown:{scope}:{scope_id}"
        seconds = int(condition["seconds"])

        if checker is not None:
            should_consume = consume and not negate
            try:
                ready = checker(
                    workflow_id, guild_id, key, seconds, consume=should_consume
                )
            except TypeError:
                ready = checker(workflow_id, guild_id, key, seconds)
            if hasattr(ready, "__await__"):
                ready = await ready
            return bool(ready), "persisted cooldown"

        # Offline fallback for pools that are not available (tests/startup).
        now = time.monotonic()
        memory_key = (guild_id, workflow_id or 0, key)
        last = self._memory_cooldowns.get(memory_key)
        if last is None or now - last >= seconds:
            if consume and not negate:
                self._memory_cooldowns[memory_key] = now
                if len(self._memory_cooldowns) > 10000:
                    cutoff = now - _COOLDOWN_TTL
                    self._memory_cooldowns = {
                        k: v for k, v in self._memory_cooldowns.items() if v >= cutoff
                    }
            return True, "memory cooldown"
        return False, "memory cooldown"
