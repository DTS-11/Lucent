from __future__ import annotations

import asyncio
import uuid

from workflows.repository import WorkflowRepository
from workflows.schema import WorkflowValidationError


class RecordingPool:
    def __init__(self, value: object = None) -> None:
        self.value = value
        self.statements: list[str] = []

    async def fetchval(self, sql: str, *args: object) -> object:
        self.statements.append(" ".join(sql.split()))
        return self.value

    async def execute(self, sql: str, *args: object) -> str:
        self.statements.append(" ".join(sql.split()))
        self.retention_days = args[0]
        return "DELETE 3"


def test_get_dedupe_uses_base_table_column_names() -> None:
    # `bot_msg_id` is an alias exposed by the star_info view. The base table
    # column is `bot_message_id`; querying the alias here raises at runtime.
    pool = RecordingPool(4242)
    repo = WorkflowRepository(pool)  # type: ignore[arg-type]

    assert asyncio.run(repo.get_dedupe(10, 20, workflow_id=7)) == 4242
    statement = pool.statements[0]
    assert "SELECT bot_message_id FROM workflow_dedupe" in statement
    assert "workflow_id=$2" in statement
    assert "bot_msg_id" not in statement


def test_history_retention_deletes_only_old_run_rows() -> None:
    pool = RecordingPool()
    repo = WorkflowRepository(pool)  # type: ignore[arg-type]
    assert asyncio.run(repo.cleanup_history(90)) == 3
    assert pool.retention_days == 90
    assert "DELETE FROM workflow_runs" in pool.statements[0]
    assert "started_at < NOW()" in pool.statements[0]
    assert "workflow_definitions" not in pool.statements[0]


def test_history_retention_is_safe_without_database() -> None:
    assert asyncio.run(WorkflowRepository(None).cleanup_history(90)) == 0


class _Transaction:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        if self.db.lock.locked():
            self.db.lock.release()


class _Connection:
    def __init__(self, db):
        self.db = db

    def transaction(self):
        return _Transaction(self.db)

    async def execute(self, sql, *args):
        if "pg_advisory_xact_lock" in sql:
            await self.db.lock.acquire()

    async def fetchrow(self, sql, *args):
        if "FROM subscriptions" in sql:
            return None
        self.db.rows.append(
            {
                "id": len(self.db.rows) + 1,
                "definition_id": str(uuid.uuid4()),
                "guild_id": args[1],
                "name": args[2],
                "description": args[3],
                "enabled": args[4],
                "schema_version": args[5],
                "revision": 1,
                "trigger_type": args[6],
                "trigger_config": args[7],
                "conditions": args[8],
                "actions": args[9],
                "created_by": args[10],
                "created_at": None,
                "updated_at": None,
            }
        )
        return self.db.rows[-1]

    async def fetchval(self, sql, *args):
        if "COUNT(*)" in sql and "workflow_definitions" in sql:
            return len(self.db.rows)
        raise AssertionError(sql)


class _Pool:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.rows = []

    class _Acquire:
        def __init__(self, db):
            self.db = db

        async def __aenter__(self):
            return _Connection(self.db)

        async def __aexit__(self, *args):
            return None

    def acquire(self):
        return self._Acquire(self)


class _Bot:
    entitlements = None


def test_concurrent_free_workflow_creation_respects_database_lock() -> None:
    pool = _Pool()
    repo = WorkflowRepository(pool)  # type: ignore[arg-type]
    definition = {
        "name": "workflow",
        "description": "",
        "enabled": True,
        "schema_version": 2,
        "trigger_type": "member_join",
        "trigger_config": {},
        "conditions": [],
        "actions": [{"type": "send_message", "message": "hello"}],
    }

    async def create_one(index: int):
        try:
            return await repo.create_limited(
                _Bot(), 99, {**definition, "name": str(index)}, index + 1
            )
        except WorkflowValidationError:
            return None

    results = asyncio.run(_run_many(create_one))
    assert len(pool.rows) == 5
    assert sum(result is not None for result in results) == 5


async def _run_many(create_one):
    return await asyncio.gather(*(create_one(index) for index in range(6)))
