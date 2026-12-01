"""Regression checks for the interactive help command surface."""

from __future__ import annotations

import asyncio
import io
from types import SimpleNamespace
from typing import Any

from PIL import Image

from cogs.help import (
    _build_modules,
    _entry_help_embed,
    _home_help_embed,
    _is_internal,
    _module_help_embed,
)
from cogs.utility import _PREMIUM_HELP
from core.bot import INITIAL_EXTENSIONS, Lucent
from core.cog import Cog
from utils.embed import ctx_embed
from utils.emoji_color import _CACHE as _EMOJI_COLOR_CACHE

_PLAN_MARKERS = ("Free", "Plus", "Pro", "$0", "$7/month", "$15/month")
_CONTEXT_DESCRIPTIONS = {
    "Ban": "Ban a member",
    "Kick": "Kick a member",
    "Warn": "Warn a member",
    "Timeout": "Timeout a member",
    "View Cases": "Show a member's warning cases",
    "Delete": "Delete a single message",
    "Warn Author": "Warn the author",
}


def _loaded_bot(*extensions: str) -> Lucent:
    async def load() -> Lucent:
        bot = Lucent()
        bot.db = None
        for extension in extensions:
            await bot.load_extension(extension)
        return bot

    return asyncio.run(load())


def _all_entries(bot: Lucent) -> list[Any]:
    return [
        entry for module in _build_modules(bot).values() for entry in module.entries
    ]


def _embed_text(embed: Any) -> str:
    fields = "\n".join(f"{field.name}\n{field.value}" for field in embed.fields)
    return "\n".join((embed.title or "", embed.description or "", fields))


def test_jishaku_commands_are_hidden_from_help() -> None:
    bot = _loaded_bot("jishaku")
    try:
        cog = bot.get_cog("Jishaku")
        assert cog is not None
        jishaku_commands = [
            command
            for command in bot.walk_commands()
            if getattr(command, "cog", None) is cog
        ]
        assert jishaku_commands
        assert all(_is_internal(command) for command in jishaku_commands)

        entries = _all_entries(bot)
        assert not any(entry.path.casefold().startswith("jishaku") for entry in entries)
    finally:
        asyncio.run(bot.close())


def test_help_cog_is_hidden_from_help_menu() -> None:
    bot = _loaded_bot(*INITIAL_EXTENSIONS)
    try:
        help_cog: Any = bot.get_cog("help")
        assert help_cog is not None
        help_commands = list(help_cog.get_commands())
        assert help_commands
        assert all(_is_internal(command) for command in help_commands)

        modules = _build_modules(bot)
        assert "help" not in {name.casefold() for name in modules}
        assert not any(entry.path.casefold() == "help" for entry in _all_entries(bot))

        choices = asyncio.run(help_cog.help_autocomplete(SimpleNamespace(), ""))
        assert "help" not in {choice.value.casefold() for choice in choices}
    finally:
        asyncio.run(bot.close())


def test_help_menu_does_not_display_plans() -> None:
    ctx: Any = SimpleNamespace(guild=None, bot=None)
    embed = asyncio.run(_home_help_embed(ctx, {}))
    text = _embed_text(embed)

    assert "Plans" not in {field.name for field in embed.fields}
    for marker in _PLAN_MARKERS:
        assert marker not in text
        assert marker not in _PREMIUM_HELP


def test_premium_command_remains_in_help_without_plan_copy() -> None:
    bot = _loaded_bot("cogs.utility")
    try:
        entries = _all_entries(bot)
        premium = next(entry for entry in entries if entry.path.casefold() == "premium")
        for marker in _PLAN_MARKERS:
            assert marker not in premium.description
    finally:
        asyncio.run(bot.close())


def test_help_and_utility_cogs_are_separated() -> None:
    bot = _loaded_bot(*INITIAL_EXTENSIONS)
    try:
        help_cog = bot.get_cog("help")
        utility_cog = bot.get_cog("utility")
        assert help_cog is not None
        assert utility_cog is not None
        assert {c.qualified_name for c in help_cog.get_commands()} == {"help"}
        utility_commands = {c.qualified_name for c in utility_cog.get_commands()}
        assert {"invite", "premium", "status", "timezone"}.issubset(utility_commands)
        assert "help" not in utility_commands
        utility_entries = _build_modules(bot)["Utility"].entries
        assert {"invite", "premium", "status", "timezone"}.issubset(
            {e.path for e in utility_entries}
        )
    finally:
        asyncio.run(bot.close())


def test_context_menu_entries_have_descriptions() -> None:
    bot = _loaded_bot(*INITIAL_EXTENSIONS)
    try:
        entries = _build_modules(bot)["Mod"].entries
        assert all(entry.description != "No description provided." for entry in entries)
        descriptions = {entry.path: entry.description for entry in entries}
        for path, snippet in _CONTEXT_DESCRIPTIONS.items():
            assert snippet in descriptions[path]
    finally:
        asyncio.run(bot.close())


def test_home_help_embed_displays_each_cog_with_emoji_and_description() -> None:
    bot = _loaded_bot(*INITIAL_EXTENSIONS)
    try:
        modules = _build_modules(bot)
        assert "Dev" not in modules
        ctx: Any = SimpleNamespace(
            guild=None,
            bot=bot,
            author=SimpleNamespace(
                display_avatar=SimpleNamespace(url="https://example.com/a.png")
            ),
        )
        embed = asyncio.run(_home_help_embed(ctx, modules))
        fields = {field.name: field.value for field in embed.fields}
        for module in modules.values():
            expected_name = f"{module.emoji} {module.name}".strip()
            assert expected_name in fields
            assert module.description in (fields[expected_name] or "")

        mod_module = modules["Mod"]
        mod_embed = asyncio.run(_module_help_embed(ctx, mod_module, 0, 1))
        assert mod_embed.title == f"{mod_module.emoji} {mod_module.name}".strip()
        assert mod_embed.description == mod_module.description
    finally:
        asyncio.run(bot.close())


def test_help_autocomplete_only_returns_modules_with_emoji_and_description() -> None:
    bot = _loaded_bot(*INITIAL_EXTENSIONS)
    try:
        help_cog: Any = bot.get_cog("help")
        assert help_cog is not None
        modules = _build_modules(bot)
        interaction: Any = SimpleNamespace()

        choices = asyncio.run(help_cog.help_autocomplete(interaction, ""))
        assert {choice.value for choice in choices} == set(modules)
        for choice in choices:
            module = modules[choice.value]
            assert str(module.emoji) in choice.name
            assert module.name in choice.name
            if module.description:
                assert module.description[:20] in choice.name

        filtered = asyncio.run(help_cog.help_autocomplete(interaction, "ticket"))
        assert [choice.value for choice in filtered] == ["Tickets"]
        assert asyncio.run(help_cog.help_autocomplete(interaction, "ban")) == []
    finally:
        asyncio.run(bot.close())


def test_cog_emoji_color_extracted_with_colorthief_and_used_in_embeds() -> None:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (220, 40, 40)).save(buf, format="PNG")
    png_bytes = buf.getvalue()

    class _FakeResponse:
        status = 200

        async def read(self) -> bytes:
            return png_bytes

        async def __aenter__(self) -> "_FakeResponse":
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

    class _FakeSession:
        closed = True

        def get(self, url: str) -> _FakeResponse:
            return _FakeResponse()

    class _TestCog(Cog, emoji=999999999999999991):
        def __init__(self, bot: Any) -> None:
            self.bot = bot

    async def run() -> None:
        _EMOJI_COLOR_CACHE.pop("999999999999999991", None)
        bot = Lucent()
        bot.db = None
        bot.session = _FakeSession()
        try:
            cog = _TestCog(bot)
            await cog.cog_load()
            assert cog.color != 0x456DD4
            r = (cog.color >> 16) & 0xFF
            g = (cog.color >> 8) & 0xFF
            b = cog.color & 0xFF
            assert r > 180 and g < 80 and b < 80

            ctx: Any = SimpleNamespace(
                guild=None,
                bot=bot,
                cog=cog,
                author=SimpleNamespace(
                    display_avatar=SimpleNamespace(url="https://example.com/a.png")
                ),
            )
            direct_embed = await ctx_embed(ctx, title="Test")
            assert direct_embed.color is not None
            assert direct_embed.color.value == cog.color

            await bot.load_extension("cogs.tags")
            tags_cog: Any = bot.get_cog("tags")
            assert tags_cog is not None
            tags_cog._emoji_color = cog.color
            tags_module = _build_modules(bot)["Tags"]
            tag_entry = next(
                e for e in tags_module.entries if e.path.startswith("tag ")
            )
            entry_embed = await _entry_help_embed(ctx, tags_module, tag_entry)
            assert entry_embed.color is not None
            assert entry_embed.color.value == cog.color
        finally:
            _EMOJI_COLOR_CACHE.pop("999999999999999991", None)
            await bot.close()

    asyncio.run(run())
