from __future__ import annotations

import copy

import pytest

from core.entitlements import Tier
from workflows import (
    CURRENT_SCHEMA_VERSION,
    WorkflowDefinition,
    WorkflowValidationError,
    export_workflow,
    import_workflow,
    limits_for_tier,
    validate_workflow,
)

BASE = {
    "name": "Welcome",
    "description": "Welcome new members.",
    "trigger_type": "member_join",
    "trigger_config": {},
    "conditions": [{"type": "account_age_lt", "days": 7}],
    "actions": [{"type": "send_message", "message": "Hello {user.mention}"}],
}


def test_validation_adds_versioned_metadata() -> None:
    result = validate_workflow(BASE)
    assert result["schema_version"] == CURRENT_SCHEMA_VERSION
    assert result["enabled"] is True
    assert result["description"] == "Welcome new members."
    assert result["workflow_id"] is None


def test_validation_rejects_unknown_fields() -> None:
    payload = copy.deepcopy(BASE)
    payload["malicious"] = "value"
    with pytest.raises(WorkflowValidationError) as exc:
        validate_workflow(payload)
    assert exc.value.field == "workflow"


def test_validation_rejects_unknown_action() -> None:
    payload = copy.deepcopy(BASE)
    payload["actions"] = [{"type": "run_shell", "command": "rm -rf /"}]
    with pytest.raises(WorkflowValidationError):
        validate_workflow(payload)


def test_portable_export_drops_guild_identifiers() -> None:
    payload = copy.deepcopy(BASE)
    payload.update(
        {
            "schema_version": CURRENT_SCHEMA_VERSION,
            "guild_id": 123,
            "definition_id": "19f6d3ba-5a3f-4b51-a3bc-2e4b98ad0a11",
            "revision": 4,
        }
    )
    exported = export_workflow(payload)
    assert "guild_id" not in exported
    assert "definition_id" not in exported
    assert "revision" not in exported
    assert import_workflow(exported) == exported
    assert WorkflowDefinition.from_mapping(exported).name == "Welcome"


def test_tier_limits_are_monotonic() -> None:
    assert limits_for_tier(Tier.FREE).max_active == 5
    assert limits_for_tier(Tier.FREE).max_actions == 2
    assert limits_for_tier(Tier.PLUS).max_active == 25
    assert limits_for_tier(Tier.PLUS).max_actions == 5
    assert limits_for_tier(Tier.PRO).max_active is None
    assert limits_for_tier(Tier.PRO).max_actions == 20


def test_limits_come_from_the_central_entitlement_table() -> None:
    from core.entitlements import Limit, limit_for_tier

    for tier in Tier:
        limits = limits_for_tier(tier)
        assert limits.max_active == limit_for_tier(Limit.WORKFLOWS_ACTIVE, tier)
        assert limits.max_actions == limit_for_tier(Limit.WORKFLOWS_ACTIONS, tier)


def test_send_message_embed_schema_validation() -> None:
    payload = copy.deepcopy(BASE)
    payload["actions"] = [
        {
            "type": "send_message_embed",
            "channel_id": 123456789012345678,
            "message": "Welcome {user.mention}!",
            "title": "Welcome to {guild}!",
            "description": "Read the rules.",
            "color": "#57F287",
        }
    ]
    result = validate_workflow(payload)
    action = result["actions"][0]
    assert action["type"] == "send_message_embed"
    assert action["message"] == "Welcome {user.mention}!"
    assert action["title"] == "Welcome to {guild}!"
    assert action["color"] == 0x57F287

    missing_msg = copy.deepcopy(BASE)
    missing_msg["actions"] = [{"type": "send_message_embed", "title": "Only embed"}]
    with pytest.raises(WorkflowValidationError):
        validate_workflow(missing_msg)
