from __future__ import annotations

import asyncio

from core.database import (
    _legacy_row_values,
    _restore_legacy_data,
    normalize_legacy_tier,
)


def test_legacy_json_configuration_maps_to_current_columns() -> None:
    row = {
        "guild_id": 12,
        "automod": {"enabled": True, "banned_words": {"enabled": True}},
        "antialt": {"enabled": False},
        "safety": {"join_rate": {"threshold": 8}},
        "unused_legacy_field": "kept only in archive",
    }
    values = _legacy_row_values(
        "lucent_legacy_automation_config_archive",
        "automation_config",
        set(row),
        row,
    )
    assert {
        key: values[key] for key in ("guild_id", "automod", "antialt", "safety")
    } == {key: row[key] for key in ("guild_id", "automod", "antialt", "safety")}
    assert values["unused_legacy_field"] == "kept only in archive"


def test_legacy_log_aliases_and_tiers_are_normalized() -> None:
    row = {"guild_id": 9, "channel_id": 400, "modules": ["mod", "joins"]}
    values = _legacy_row_values(
        "lucent_legacy_logs_config_archive", "guild_config", set(row), row
    )
    assert values == {
        "guild_id": 9,
        "log_channel_id": 400,
        "log_modules": ["mod", "joins"],
    }
    assert [
        normalize_legacy_tier(value)
        for value in ("Free", "Basic", "Plus", "Pro", 0, 1, 2)
    ] == [0, 1, 1, 2, 0, 1, 2]


def test_archived_workflow_rows_receive_current_required_metadata() -> None:
    row = {
        "id": 3,
        "guild_id": 7,
        "name": "Welcome",
        "enabled": True,
        "trigger_type": "member_join",
        "trigger_config": {},
        "conditions": [],
        "actions": [{"type": "send_message", "message": "Hi"}],
        "created_by": 44,
    }
    values = _legacy_row_values("workflows", "workflow_definitions", set(row), row)
    assert values["id"] == 3
    assert values["schema_version"] == 1
    assert values["revision"] == 1
    assert values["created_by"] == 44
    assert values["definition_id"]


class _Transaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None


class _Connection:
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[object, ...]]] = []
        self.restored = False

    def transaction(self):
        return _Transaction()

    async def fetchval(self, sql: str, *args: object):
        if "SELECT complete FROM legacy_restore_state" in sql:
            return self.restored
        if "pg_get_serial_sequence" in sql:
            return None
        return args[0] == "public.lucent_legacy_automation_config_archive"

    async def fetch(self, sql: str, *args: object):
        if "information_schema.columns" in sql:
            if "data_type IN" in sql:
                return [
                    {"column_name": "automod"},
                    {"column_name": "antialt"},
                    {"column_name": "safety"},
                ]
            if args[0] == "automation_config":
                return [
                    {"column_name": name}
                    for name in ("guild_id", "automod", "antialt", "safety")
                ]
            if args[0] == "lucent_legacy_automation_config_archive":
                return [
                    {"column_name": name}
                    for name in ("guild_id", "automod", "antialt", "safety", "old_key")
                ]
            return []
        if "is_nullable='NO'" in sql:
            return [{"column_name": "guild_id"}]
        if "SELECT * FROM public." in sql:
            return [
                {
                    "guild_id": 51,
                    "automod": '{"enabled": true}',
                    "antialt": "{}",
                    "safety": "{}",
                    "old_key": "keep",
                }
            ]
        return []

    async def execute(self, sql: str, *args: object) -> str:
        self.executed.append((sql, args))
        if "INSERT INTO legacy_restore_state" in sql:
            self.restored = True
        return "INSERT 0 1"


class _Pool:
    def __init__(self) -> None:
        self.connection = _Connection()

    class _Acquire:
        def __init__(self, connection: _Connection) -> None:
            self.connection = connection

        async def __aenter__(self):
            return self.connection

        async def __aexit__(self, *args):
            return None

    def acquire(self):
        return self._Acquire(self.connection)


def test_restore_uses_conflict_safe_inserts_and_keeps_archive() -> None:
    pool = _Pool()
    asyncio.run(_restore_legacy_data(pool))
    asyncio.run(_restore_legacy_data(pool))
    inserts = [
        sql
        for sql, _ in pool.connection.executed
        if 'INSERT INTO public."automation_config"' in sql
    ]
    assert inserts
    assert "ON CONFLICT DO NOTHING" in inserts[0]
    assert len(inserts) == 1
    assert (
        'DELETE FROM public."lucent_legacy_automation_config_archive"' not in inserts[0]
    )
