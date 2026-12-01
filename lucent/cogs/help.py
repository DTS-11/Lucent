"""Interactive help command browser.

``/help`` builds its menu from the live application and prefix command trees,
so every path shown to users matches what Lucent actually registers.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, cast

import discord
from discord import ButtonStyle, Interaction, SelectOption, app_commands, ui
from discord.ext import commands
from discord.ext.commands import Context

from core.bot import Lucent
from core.cog import Cog
from utils.config import REG_INVITE, REPO_LINK, SUPPORT_SERVER
from utils.embed import ctx_embed, red_embed

HelpCommand = Any
PAGE_SIZE = 6

_HIDDEN_HELP_NAMES = frozenset({"jishaku", "help"})


def _emoji_text(value: Any) -> str:
    """Render an emoji for embed titles, field names, and select options."""
    return str(value) if value is not None else ""


def _command_cog(command: HelpCommand, bot: Lucent | None) -> Any | None:
    """Resolve the cog that owns a prefix, slash, or context-menu command."""
    owner = getattr(command, "binding", None) or getattr(command, "cog", None)
    if owner is not None:
        return owner
    if bot is None:
        return None
    module = getattr(command, "module", "") or ""
    cog_name = module.rsplit(".", 1)[-1]
    return bot.get_cog(cog_name)


def _command_emoji(command: HelpCommand, bot: Lucent) -> Any | None:
    """Resolve the emoji declared on the cog that owns a command."""
    cog = _command_cog(command, bot)
    return getattr(cog, "emoji", None)


def _entry_color(entry: HelpEntry, bot: Lucent | None) -> int | None:
    """Return the owning cog's emoji color for a help entry, if available."""
    cog = _command_cog(entry.command, bot)
    color = getattr(cog, "color", None)
    return color if isinstance(color, int) else None


@dataclass(frozen=True)
class HelpEntry:
    """One discoverable command with ready-to-show usage text."""

    path: str
    module: str
    label: str
    description: str
    usage: str
    example: str
    command: HelpCommand
    emoji: Any | None = None


@dataclass(frozen=True)
class HelpModule:
    """A cog/module with its emoji, description, color, and help entries."""

    name: str
    description: str
    emoji: Any | None
    color: int | None
    entries: list[HelpEntry]


def _app_command_path(command: HelpCommand) -> str:
    """Return an application command's full slash path."""
    parts: list[str] = []
    current: HelpCommand | None = command
    while current is not None:
        parts.append(getattr(current, "name", ""))
        current = getattr(current, "parent", None)
    return " ".join(part for part in reversed(parts) if part)


def _command_description(command: HelpCommand) -> str:
    """Return a command's help text across hybrid, app and context commands."""
    callback = getattr(command, "callback", None)
    doc = getattr(callback, "__doc__", None)
    doc_text = " ".join(doc.split()) if isinstance(doc, str) else ""
    return (
        getattr(command, "short_doc", None)
        or getattr(command, "help", None)
        or getattr(command, "description", None)
        or doc_text
        or "No description provided."
    )


def _truncate(text: str, limit: int = 100) -> str:
    collapsed = " ".join(text.split())
    return collapsed if len(collapsed) <= limit else f"{collapsed[: limit - 1]}\u2026"


def _short_description(command: HelpCommand, limit: int = 70) -> str:
    """Return a compact one-line description for lists and select options."""
    return _truncate(_command_description(command), limit)


def _param_example(param: Any) -> str:
    """Pick a human-friendly example value for a command parameter."""
    name = getattr(param, "name", "value").casefold()
    choices = getattr(param, "choices", ()) or ()
    if choices:
        return str(getattr(choices[0], "value", choices[0]))
    if "member" in name or "user" in name or name in {"target", "targets"}:
        return "@member"
    if "role" in name:
        return "@role"
    if "channel" in name:
        return "#channel"
    if name == "duration":
        return "1h"
    if name in {"amount", "size", "days", "seconds", "warn_id", "user_id"}:
        return "10"
    if name in {"reason", "text", "nickname", "name", "source", "query"}:
        return "text"
    if name in {"soft", "clear", "bot_only", "locked", "hide", "hoist"}:
        return "true"
    return "value"


def _command_root(command: HelpCommand) -> HelpCommand:
    current = command
    while getattr(current, "parent", None) is not None:
        current = current.parent
    return current


def _is_bundled_developer_tooling(command: HelpCommand) -> bool:
    """Recognize developer or meta cogs that should never appear in user help."""
    owner = getattr(command, "binding", None) or getattr(command, "cog", None)
    cog_name = (getattr(owner, "qualified_name", "") or "").casefold()
    if cog_name in _HIDDEN_HELP_NAMES:
        return True
    module = getattr(command, "module", "") or ""
    return module.casefold().split(".", 1)[0] in _HIDDEN_HELP_NAMES


def _is_internal(command: HelpCommand) -> bool:
    """Hide owner/developer commands and hidden helpers from user help."""
    current: HelpCommand | None = command
    while current is not None:
        if _is_bundled_developer_tooling(current):
            return True
        if getattr(current, "hidden", False) or getattr(current, "is_owner", False):
            return True
        checks = getattr(current, "checks", ()) or ()
        if any(
            getattr(check, "__qualname__", "").endswith("is_owner") for check in checks
        ):
            return True
        current = getattr(current, "parent", None)
    return False


def _make_entry(
    command: HelpCommand,
    path: str,
    module_name: str,
    bot: Lucent,
    *,
    app_command: HelpCommand | None = None,
) -> HelpEntry:
    """Derive usage and an example from a real command's parameters."""
    app = app_command or command
    command_type = getattr(app, "type", None)
    is_app = isinstance(app, discord.app_commands.Command) or app_command is not None
    is_context = command_type in (
        discord.AppCommandType.user,
        discord.AppCommandType.message,
    )
    params = getattr(app, "_params", None)
    if is_context:
        target = (
            "a user" if command_type == discord.AppCommandType.user else "a message"
        )
        label = f"Right-click {target}: {path}"
        usage = label
        example = label
    elif params:
        required: list[str] = []
        optional: list[str] = []
        for param in params.values():
            kind = str(getattr(param, "type", "value")).rsplit(".", 1)[-1]
            snippet = f"{getattr(param, 'name', 'value')}:<{kind}>"
            if getattr(param, "required", False):
                required.append(snippet)
            else:
                optional.append(f"[{snippet}]")
        label = f"/{path}"
        usage = f"{label} " + " ".join(required + optional)
        example = f"{label} " + " ".join(
            f"{getattr(param, 'name', 'value')}:{_param_example(param)}"
            for param in params.values()
        )
    else:
        signature = getattr(command, "signature", "") or ""
        if is_app:
            label = f"/{path}"
            usage = f"{label} {signature}".strip()
        else:
            label = f"@Lucent {path}"
            usage = f"{label} {signature}".strip()
        example = usage
    emoji = _command_emoji(app, bot)
    return HelpEntry(
        path=path,
        module=module_name,
        label=label,
        description=_short_description(command),
        usage=usage.strip()[:300],
        example=example.strip()[:300],
        command=command,
        emoji=emoji,
    )


def _cog_metadata(cog: Any | None) -> tuple[str, str, Any | None, int | None]:
    """Extract display metadata from a cog instance."""
    if cog is None:
        return "Other", "Additional commands.", None, None
    name = getattr(cog, "qualified_name", None) or type(cog).__name__
    description = " ".join((getattr(cog, "description", "") or "").split())
    emoji = getattr(cog, "emoji", None)
    raw_color = getattr(cog, "color", None)
    color = raw_color if isinstance(raw_color, int) else None
    return name, description, emoji, color


def _build_modules(bot: Lucent) -> dict[str, HelpModule]:
    """Build per-cog help modules from live prefix and application commands."""
    grouped: dict[str, list[HelpEntry]] = {}
    meta: dict[str, tuple[str, Any | None, int | None]] = {}
    app_paths: dict[str, HelpCommand] = {}

    def add(command: HelpCommand, path: str, **kwargs: Any) -> None:
        if _is_internal(command):
            return
        app = kwargs.get("app_command") or command
        cog = _command_cog(app, bot) or _command_cog(command, bot)
        name, description, emoji, color = _cog_metadata(cog)
        meta.setdefault(name, (description, emoji, color))
        grouped.setdefault(name, []).append(
            _make_entry(command, path, name, bot, **kwargs)
        )

    def walk_app(command: HelpCommand, parent: str = "") -> None:
        if _is_internal(command):
            return
        path = f"{parent} {command.name}".strip()
        if isinstance(command, discord.app_commands.Group):
            for child in command.commands:
                walk_app(child, path)
            return
        app_paths[path.casefold()] = command
        add(command, path, app_command=command)

    for command in bot.tree.get_commands(type=discord.AppCommandType.chat_input):
        walk_app(command)

    for menu_type in (discord.AppCommandType.user, discord.AppCommandType.message):
        for menu in bot.tree.get_commands(type=menu_type):
            add(menu, menu.name, app_command=menu)

    seen: set[str] = set()
    for command in bot.walk_commands():
        if _is_internal(command) or isinstance(command, commands.Group):
            continue
        root = _command_root(command)
        if getattr(root, "name", "") in {"setup", "view_setup"}:
            continue
        path = command.qualified_name
        if path.casefold() in app_paths:
            seen.add(path.casefold())
            continue
        if path.casefold() in seen:
            continue
        seen.add(path.casefold())
        add(command, path)

    modules: dict[str, HelpModule] = {}
    for name in sorted(grouped, key=str.casefold):
        entries = grouped[name]
        entries.sort(key=lambda entry: entry.path)
        description, emoji, color = meta[name]
        modules[name] = HelpModule(
            name=name,
            description=description,
            emoji=emoji,
            color=color,
            entries=entries,
        )
    return modules


def _find_entry(
    modules: dict[str, HelpModule], query: str
) -> tuple[HelpModule, HelpEntry] | None:
    """Find an entry by full path, falling back to a unique leaf name."""
    wanted = query.strip().lstrip("/").casefold()
    all_entries = [
        (module, entry) for module in modules.values() for entry in module.entries
    ]
    for module, entry in all_entries:
        if entry.path.casefold() == wanted:
            return module, entry
    matches = [
        (module, entry)
        for module, entry in all_entries
        if entry.path.rsplit(" ", 1)[-1].casefold() == wanted
    ]
    return matches[0] if len(matches) == 1 else None


async def _home_help_embed(
    ctx: Context,
    modules: dict[str, HelpModule],
) -> discord.Embed:
    """Build the compact landing embed; navigation lives in the view."""
    embed = await ctx_embed(ctx, title="Lucent \u2014 Command Help", timestamp=True)
    embed.description = (
        "**Your server, on autopilot.**\n"
        "Automate the boring parts of Discord with custom rules, welcome flows, "
        "and built-in anti-alt & automod protection. Fast, reliable, and zero bloat.\n\n"
        "**Quick guide:**\n"
        "• Mention (`@Lucent ban @user spam`) for daily commands and arguments.\n"
        "• Slash (`/help`, `/setup`, `/view_setup`, `/status`) for discovery and setup.\n"
        "• Right-click a user or message for quick moderation actions.\n\n"
        "Pick a module below, then select an entry for usage and an example. "
        "Use `/help <module>` to jump straight to details. "
        "`<>` required  •  `[]` optional\n\n"
        f"[Invite]({REG_INVITE}) \u2022 [Support]({SUPPORT_SERVER}) \u2022 "
        f"[Source]({REPO_LINK})"
    )
    for module in modules.values():
        label = f"{_emoji_text(module.emoji)} {module.name}".strip()
        desc = module.description or "No description provided."
        noun = "command" if len(module.entries) == 1 else "commands"
        embed.add_field(
            name=label,
            value=f"{desc} \u2014 `{len(module.entries)}` {noun}",
            inline=False,
        )
    return embed


async def _module_help_embed(
    ctx: Context,
    module: HelpModule,
    page: int,
    pages: int,
) -> discord.Embed:
    """Build one paginated module page (never one giant embed)."""
    prefix = _emoji_text(module.emoji)
    title = f"{prefix} {module.name}".strip() if prefix else module.name
    embed = await ctx_embed(ctx, title=title, color=module.color, timestamp=True)
    embed.description = module.description
    start = page * PAGE_SIZE
    for entry in module.entries[start : start + PAGE_SIZE]:
        embed.add_field(name=entry.label, value=entry.description, inline=False)
    embed.set_footer(
        text=f"Page {page + 1}/{pages}  \u2022  Select a command for usage",
        icon_url=ctx.author.display_avatar.url,
    )
    return embed


async def _entry_help_embed(
    ctx: Context,
    module: HelpModule,
    entry: HelpEntry,
) -> discord.Embed:
    """Build the detail embed for a single command."""
    emoji = entry.emoji if entry.emoji is not None else module.emoji
    prefix = _emoji_text(emoji)
    title = f"{prefix} {entry.label}".strip() if prefix else entry.label
    color = _entry_color(entry, getattr(ctx, "bot", None)) or module.color
    embed = await ctx_embed(ctx, title=title, color=color, timestamp=True)
    embed.description = entry.description
    embed.add_field(name="Usage", value=f"```{entry.usage}```", inline=False)
    embed.add_field(name="Example", value=f"```{entry.example}```", inline=False)
    embed.add_field(name="Module", value=module.name, inline=True)
    cooldown = getattr(getattr(entry.command, "_buckets", None), "_cooldown", None)
    if cooldown is not None:
        embed.add_field(
            name="Cooldown",
            value=f"{cooldown.rate}x per {cooldown.per:.0f}s",
            inline=True,
        )
    embed.set_footer(
        text="Use Back to return to the module list.",
        icon_url=ctx.author.display_avatar.url,
    )
    return embed


class _HelpModuleSelect(ui.Select):
    """Top-level module picker."""

    def __init__(self, view: HelpView) -> None:
        self.help_view = view
        options = [
            SelectOption(
                label=module.name[:100],
                description=_truncate(
                    module.description or "No description provided.", 100
                ),
                value=module.name,
                emoji=module.emoji,
            )
            for module in view.modules.values()
        ]
        super().__init__(
            placeholder="Choose a module\u2026",
            min_values=1,
            max_values=1,
            options=options[:25] or [SelectOption(label="No modules", value="__home")],
            custom_id="help_module_select",
        )

    async def callback(self, interaction: Interaction) -> None:
        if self.values[0] == "__home":
            await self.help_view.go_home(interaction)
        else:
            await self.help_view.show_module(interaction, self.values[0])


class _HelpCommandSelect(ui.Select):
    """Command picker for the current module page."""

    def __init__(self, view: HelpView) -> None:
        self.help_view = view
        super().__init__(
            placeholder="Choose a command\u2026",
            min_values=1,
            max_values=1,
            options=[SelectOption(label="Choose a module first", value="__home")],
            custom_id="help_command_select",
        )

    async def callback(self, interaction: Interaction) -> None:
        if self.values[0] == "__home":
            await self.help_view.go_home(interaction)
        else:
            await self.help_view.show_entry(interaction, self.values[0])


class HelpView(ui.View):
    """Paginated help browser with module/command selects and buttons."""

    def __init__(
        self,
        ctx: Context,
        bot: Lucent,
        modules: dict[str, HelpModule],
        *,
        module: str | None = None,
        selected: str | None = None,
    ) -> None:
        super().__init__(timeout=180)
        self.ctx = ctx
        self.bot = bot
        self.modules = modules
        self.module = module
        self.selected = selected
        self.page = 0
        self.history: list[tuple[str | None, int, str | None]] = []
        self.message: discord.Message | None = None
        self.module_select = _HelpModuleSelect(self)
        self.command_select = _HelpCommandSelect(self)
        self.add_item(self.module_select)
        self.add_item(self.command_select)
        self._refresh_components()

    def _page_count(self) -> int:
        if self.module is None:
            return 1
        return max(1, math.ceil(len(self.modules[self.module].entries) / PAGE_SIZE))

    def _page_entries(self) -> list[HelpEntry]:
        if self.module is None:
            return []
        entries = self.modules[self.module].entries
        return entries[self.page * PAGE_SIZE : (self.page + 1) * PAGE_SIZE]

    def _refresh_components(self) -> None:
        if self.module is not None and self.selected is None:
            options = [
                SelectOption(
                    label=entry.label[:100],
                    description=entry.description[:100],
                    value=entry.path,
                    emoji=entry.emoji,
                )
                for entry in self._page_entries()
            ]
        else:
            options = [SelectOption(label="Choose a module", value="__home")]
        self.command_select.options = options[:25]

        disabled = {
            "help_prev": self.module is None or self.page <= 0,
            "help_next": self.module is None or self.page >= self._page_count() - 1,
            "help_back": not self.history,
        }
        for child in self.children:
            custom_id = getattr(child, "custom_id", "")
            if custom_id in disabled:
                cast(Any, child).disabled = disabled[custom_id]

    def _remember(self) -> None:
        self.history.append((self.module, self.page, self.selected))

    async def _render_embed(self) -> discord.Embed:
        if self.selected is not None:
            found = _find_entry(self.modules, self.selected)
            if found is not None:
                module, entry = found
                return await _entry_help_embed(self.ctx, module, entry)
        if self.module is None:
            return await _home_help_embed(self.ctx, self.modules)
        return await _module_help_embed(
            self.ctx,
            self.modules[self.module],
            self.page,
            self._page_count(),
        )

    async def _render(self, interaction: Interaction) -> None:
        embed = await self._render_embed()
        self._refresh_components()
        await interaction.response.edit_message(embed=embed, view=self)

    async def show_module(self, interaction: Interaction, module: str) -> None:
        """Switch to a module, remembering where the user came from."""
        if module not in self.modules:
            await interaction.response.send_message(
                "That module is no longer available.", ephemeral=True
            )
            return
        self._remember()
        self.module = module
        self.page = 0
        self.selected = None
        await self._render(interaction)

    async def show_entry(self, interaction: Interaction, path: str) -> None:
        """Show usage and an example for one command."""
        self._remember()
        self.selected = path
        await self._render(interaction)

    @ui.button(
        label="Home",
        emoji="\N{HOUSE BUILDING}",
        style=ButtonStyle.blurple,
        custom_id="help_home",
    )
    async def _home_button(self, interaction: Interaction, button: ui.Button) -> None:
        """Button wrapper around :meth:`go_home`."""
        await self.go_home(interaction)

    async def go_home(self, interaction: Interaction) -> None:
        """Return to the module overview."""
        self._remember()
        self.module = None
        self.page = 0
        self.selected = None
        await self._render(interaction)

    @ui.button(
        label="Back",
        emoji="\N{LEFTWARDS ARROW WITH HOOK}",
        style=ButtonStyle.gray,
        custom_id="help_back",
    )
    async def go_back(self, interaction: Interaction, button: ui.Button) -> None:
        """Step back through previous modules and command details."""
        if not self.history:
            await interaction.response.send_message(
                "You are already at the home menu.", ephemeral=True
            )
            return
        self.module, self.page, self.selected = self.history.pop()
        await self._render(interaction)

    @ui.button(
        emoji="\N{BLACK LEFT-POINTING TRIANGLE}",
        style=ButtonStyle.gray,
        custom_id="help_prev",
    )
    async def previous_page(self, interaction: Interaction, button: ui.Button) -> None:
        """Show the previous page of the current module."""
        if self.module is None or self.page <= 0:
            await interaction.response.send_message(
                "There is no previous page.", ephemeral=True
            )
            return
        self.page -= 1
        self.selected = None
        await self._render(interaction)

    @ui.button(
        emoji="\N{BLACK RIGHT-POINTING TRIANGLE}",
        style=ButtonStyle.gray,
        custom_id="help_next",
    )
    async def next_page(self, interaction: Interaction, button: ui.Button) -> None:
        """Show the next page of the current module."""
        if self.module is None or self.page >= self._page_count() - 1:
            await interaction.response.send_message(
                "There is no next page.", ephemeral=True
            )
            return
        self.page += 1
        self.selected = None
        await self._render(interaction)

    @ui.button(emoji="\N{WASTEBASKET}", style=ButtonStyle.red, custom_id="help_delete")
    async def delete_menu(self, interaction: Interaction, button: ui.Button) -> None:
        """Close the help menu, including ephemeral menus that cannot be deleted."""
        message = interaction.message
        flags = getattr(message, "flags", None)
        ephemeral = bool(flags is not None and getattr(flags, "ephemeral", False))

        async def clear_components() -> None:
            payload = {"content": "Help menu closed.", "embeds": [], "view": None}
            try:
                if interaction.response.is_done():
                    await interaction.edit_original_response(**payload)
                else:
                    await interaction.response.edit_message(**payload)
            except discord.HTTPException:
                pass

        if message is not None and not ephemeral:
            await interaction.response.defer()
            try:
                await message.delete()
            except discord.HTTPException:
                await clear_components()
        else:
            await clear_components()
        self.stop()

    async def on_timeout(self) -> None:
        """Disable all components when the menu expires."""
        if self.message is None:
            return
        for child in self.children:
            cast(Any, child).disabled = True
        try:
            await self.message.edit(view=self)
        except discord.HTTPException:
            pass

    async def interaction_check(self, interaction: Interaction) -> bool:
        """Only let the requester navigate the menu."""
        if interaction.user == self.ctx.author:
            return True
        await interaction.response.send_message(
            "This help menu belongs to the person who opened it.", ephemeral=True
        )
        return False


class Help(Cog, emoji="\N{INFORMATION SOURCE}"):
    """Interactive command help browser."""

    def __init__(self, bot: Lucent):
        self.bot: Lucent = bot
        self.bot.help_command = None  # type: ignore[assignment]

    async def _respond(self, ctx: Context, embed: discord.Embed) -> None:
        """Send slash help privately; prefix invocations stay public."""
        interaction = ctx.interaction
        if interaction is not None and not interaction.response.is_done():
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return
        await ctx.send(embed=embed)

    async def _send_help(self, ctx: Context, query: str | None = None) -> None:
        modules = _build_modules(self.bot)
        view: HelpView | None = None

        if query:
            wanted = query.strip().casefold()
            for module in modules.values():
                if module.name.casefold() == wanted:
                    embed = await _module_help_embed(
                        ctx,
                        module,
                        0,
                        math.ceil(len(module.entries) / PAGE_SIZE),
                    )
                    view = HelpView(
                        ctx,
                        self.bot,
                        modules,
                        module=module.name,
                    )
                    break
            else:
                found = _find_entry(modules, wanted)
                if found is not None:
                    module, entry = found
                    embed = await _entry_help_embed(ctx, module, entry)
                    view = HelpView(
                        ctx,
                        self.bot,
                        modules,
                        module=module.name,
                        selected=entry.path,
                    )
                else:
                    embed = red_embed(
                        description=f"No module or command named `{query}` was found. "
                        "Use `/help` to browse."
                    )
        else:
            embed = await _home_help_embed(ctx, modules)
            view = HelpView(ctx, self.bot, modules)

        if view is not None:
            view.message = await self._send_with_view(ctx, embed, view)
        else:
            await self._respond(ctx, embed)

    async def _send_with_view(
        self, ctx: Context, embed: discord.Embed, view: HelpView
    ) -> discord.Message:
        interaction = ctx.interaction
        if interaction is not None and not interaction.response.is_done():
            await interaction.response.send_message(
                embed=embed, view=view, ephemeral=True
            )
            return await interaction.original_response()
        return await ctx.send(embed=embed, view=view)

    @commands.hybrid_command(
        name="help",
        aliases=["h"],
        help="Browse commands or get detailed help for a module.",
        with_app_command=True,
    )
    @app_commands.describe(query="Module to look up (optional)")
    async def help_command(self, ctx: Context, *, query: str | None = None) -> None:
        """Browse the interactive command menu or look up a module."""
        await self._send_help(ctx, query)

    @help_command.autocomplete("query")
    async def help_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Suggest modules with their emoji, name, and description."""
        needle = current.strip().casefold().lstrip("/")
        choices: list[app_commands.Choice[str]] = []
        for module in _build_modules(self.bot).values():
            if (
                needle
                and needle not in module.name.casefold()
                and needle not in module.description.casefold()
            ):
                continue
            label = f"{_emoji_text(module.emoji)} {module.name}".strip()
            display = (
                f"{label} \u2014 {module.description}" if module.description else label
            )
            choices.append(
                app_commands.Choice(
                    name=_truncate(display, 100),
                    value=module.name[:100],
                )
            )
        return choices[:25]


async def setup(bot: Lucent) -> None:
    await bot.add_cog(Help(bot))
