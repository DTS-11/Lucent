"""Regression checks that setup interactions are acknowledged before DB work."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import discord
import pytest

import cogs.setup as setup_cog_module
from cogs.setup import Setup, ViewSetupView, WorkflowTypeView


class _Permissions:
    manage_guild = True


class _User:
    id = 1
    guild_permissions = _Permissions()


class _Guild:
    id = 2


class _Response:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    async def defer(self, **kwargs: object) -> None:
        self.log.append("defer")

    async def send_message(self, **kwargs: object) -> None:
        self.log.append("send_message")


class _Followup:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    async def send(self, **kwargs: object) -> None:
        self.log.append("send")


class _Interaction:
    def __init__(self, log: list[str]) -> None:
        self.log = log
        self.guild = _Guild()
        self.user = _User()
        self.response = _Response(log)
        self.followup = _Followup(log)

    async def edit_original_response(self, **kwargs: object) -> None:
        self.log.append("edit")


class _Bot:
    db = None
    can_read_message_content = True
    yes = "yes"
    no = "no"

    def get_cog(self, name: str) -> None:
        return None


def _stub_overview(cog: Setup, log: list[str]) -> None:
    async def overview(guild_id: int) -> discord.ui.Container:
        log.append("overview")
        return discord.ui.Container(discord.ui.TextDisplay("## Configuration"))

    cog.overview_container = overview  # type: ignore[method-assign]


def test_view_setup_defers_before_database_work() -> None:
    log: list[str] = []
    cog = Setup(_Bot())  # type: ignore[arg-type]
    _stub_overview(cog, log)

    from typing import Any, cast

    asyncio.run(cast(Any, cog.view_setup.callback)(cog, _Interaction(log)))

    assert log == ["defer", "overview", "send"]


def test_view_setup_refresh_defers_before_database_work() -> None:
    log: list[str] = []
    cog = Setup(_Bot())  # type: ignore[arg-type]
    _stub_overview(cog, log)

    async def _run() -> None:
        view = ViewSetupView(cog, 2, 1)
        await ViewSetupView.refresh(view, _Interaction(log))

    asyncio.run(_run())

    assert log == ["defer", "overview", "edit"]


class _ModalResponse:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    async def send_modal(self, modal: object) -> None:
        self.log.append("modal")


class _BuilderMessage:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    async def edit(self, **kwargs: object) -> None:
        self.log.append("edit")


class _ModalInteraction:
    """A component interaction answered with a modal has no original response."""

    def __init__(self, log: list[str]) -> None:
        self.log = log
        self.response = _ModalResponse(log)
        self.message = _BuilderMessage(log)


def test_workflow_modals_refresh_the_builder_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeModal:
        def __init__(self, title: str, label: str, default: str = "") -> None:
            self.value = SimpleNamespace(value="updated")

        async def wait(self) -> None:
            return None

    monkeypatch.setattr(setup_cog_module, "_ReasonModal", _FakeModal)
    parent = SimpleNamespace(
        user_id=1,
        workflow=SimpleNamespace(
            trigger="message_create",
            condition="none",
            condition_value="",
            action="warn",
            action_value="",
            name="Draft",
        ),
        cog=SimpleNamespace(
            workflow_container=lambda workflow: discord.ui.Container(
                discord.ui.TextDisplay("## Workflow builder")
            )
        ),
    )

    async def scenario() -> None:
        view = WorkflowTypeView(parent)  # type: ignore[arg-type]
        log: list[str] = []
        interaction = _ModalInteraction(log)
        await view.name(interaction)  # type: ignore[arg-type]
        view.condition_select._values = ["account_age_lt"]  # type: ignore[attr-defined]
        await view.condition(interaction)  # type: ignore[arg-type]
        view.action_select._values = ["warn"]  # type: ignore[attr-defined]
        await view.action(interaction)  # type: ignore[arg-type]
        return log  # type: ignore[return-value]

    log: list[str] = asyncio.run(scenario())  # type: ignore[assignment]

    assert log == ["modal", "edit"] * 3
    assert parent.workflow.name == "updated"
    assert parent.workflow.condition_value == "updated"
    assert parent.workflow.action_value == "updated"
