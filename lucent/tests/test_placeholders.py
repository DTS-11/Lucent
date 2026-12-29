"""Tests for placeholder variable generation and substitution across modules."""

from __future__ import annotations

from types import SimpleNamespace

from utils.container import build_render_vars, sub_vars
from workflows.actions import build_variables, render
from workflows.triggers import WorkflowContext


def test_build_render_vars_and_sub_vars():
    guild = SimpleNamespace(id=123456789, name="Lucent HQ")
    user = SimpleNamespace(
        id=987654321,
        name="deon",
        mention="<@987654321>",
        __str__=lambda self: "deon#0",
    )
    channel = SimpleNamespace(id=555555555, name="welcome", mention="<#555555555>")

    rv = build_render_vars(guild=guild, user=user, channel=channel)

    assert rv["guild"] == "Lucent HQ"
    assert rv["guild.name"] == "Lucent HQ"
    assert rv["guild.id"] == "123456789"
    assert rv["server.name"] == "Lucent HQ"
    assert rv["server.id"] == "123456789"
    assert rv["user.name"] == "deon"
    assert rv["user.mention"] == "<@987654321>"
    assert rv["user.id"] == "987654321"
    assert rv["channel"] == "<#555555555>"
    assert rv["channel.mention"] == "<#555555555>"
    assert rv["channel.name"] == "welcome"
    assert rv["channel.id"] == "555555555"

    rendered = sub_vars(
        "Welcome to {server.name}, {user.mention}! Check {channel.mention} (#{channel.name}).",
        rv,
    )
    assert (
        rendered == "Welcome to Lucent HQ, <@987654321>! Check <#555555555> (#welcome)."
    )


def test_workflow_build_variables_includes_server_channel_and_message_aliases():
    guild = SimpleNamespace(id=111, name="Test Server")
    user = SimpleNamespace(id=222, name="alice", mention="<@222>")
    channel = SimpleNamespace(id=333, name="general", mention="<#333>")
    message = SimpleNamespace(content="hello world", jump_url="https://discord.com/1")
    ctx = WorkflowContext(
        guild=guild,
        trigger_type="message_create",
        member=user,
        channel=channel,
        message=message,
    )

    variables = build_variables(ctx)
    assert variables["server.name"] == "Test Server"
    assert variables["server.id"] == "111"
    assert variables["channel.mention"] == "<#333>"
    assert variables["channel.name"] == "general"
    assert variables["message.content"] == "hello world"
    assert (
        render(
            "{user.mention} in {server.name} ({channel.mention}): {message.content}",
            variables,
        )
        == "<@222> in Test Server (<#333>): hello world"
    )
