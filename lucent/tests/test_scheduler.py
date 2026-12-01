from __future__ import annotations

import asyncio
from types import SimpleNamespace

from services.scheduler import SchedulerService


class FakeBot:
    def __init__(self) -> None:
        self.db = None
        self.user = None

    async def wait_until_ready(self) -> None:
        return None


def test_scheduler_starts_after_cancelled_handle() -> None:
    async def scenario() -> None:
        service = SchedulerService(FakeBot())  # type: ignore[arg-type]
        service.start()
        first = service._due_loop._task
        assert first is not None
        assert service._due_loop.is_running()

        service.stop()
        service.start()  # A reload can happen before cancellation completes.
        await asyncio.sleep(0.01)

        second = service._due_loop._task
        assert second is not first
        assert service._due_loop.is_running()

        service.stop()
        await asyncio.sleep(0.01)
        assert not service._due_loop.is_running()
        pending = [t for t in (first, second) if t is not None]
        await asyncio.gather(*pending, return_exceptions=True)

    asyncio.run(scenario())


def test_scheduler_keeps_running_until_every_user_unloads() -> None:
    async def scenario() -> None:
        service = SchedulerService(FakeBot())  # type: ignore[arg-type]
        service.start()  # First cog.
        task = service._due_loop._task
        service.start()  # Second cog.

        service.stop()  # One unloads.
        assert service._due_loop.is_running()
        assert service._due_loop._task is task

        service.stop()  # Last unload.
        await asyncio.sleep(0.01)
        assert not service._due_loop.is_running()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_scheduler_is_noop_without_a_database() -> None:
    service = SchedulerService(SimpleNamespace(db=None))  # type: ignore[arg-type]
    assert asyncio.run(service.process_due()) == 0
