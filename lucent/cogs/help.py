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
from utils.container import make_container, red_view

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


async def _home_help_container(
    ctx: Context,
    modules: dict[str, HelpModule],
) -> ui.Container:
    """Build the compact landing container; navigation lives in the view."""
    description = (
        "**Your server, on autopilot.**\n"
        "Automate the boring parts of Discord with custom rules, welcome flows, "
        "and built-in anti-alt & automod protection. Fast, reliable, and zero bloat.\n\n"
        "**Quick guide:**\n"
        "> <:bell:1268855316817383487>  Mention (`@Lucent ban @user spam`) for daily commands and arguments.\n"
        "> <:slashcommand:1268857586917310557>  Slash (`/help`, `/setup`, `/view_setup`, `/status`) for discovery and setup.\n"
        "> <:arrow:1267380018116563016>  Right-click a user or message for quick moderation actions.\n\n"
        "Pick a module below, then select an entry for usage and an example. "
        "Use `/help <module>` to jump straight to details. "
        "`<>` required  •  `[]` optional\n\n"
        f"[Invite]({REG_INVITE}) \u2022 [Support]({SUPPORT_SERVER}) \u2022 "
        f"[Source]({REPO_LINK})"
    )
    fields: list[tuple[str, str]] = []
    for module in modules.values():
        label = f"{_emoji_text(module.emoji)} {module.name}".strip()
        desc = module.description or "No description provided."
        noun = "command" if len(module.entries) == 1 else "commands"
        fields.append((label, f"{desc} \u2014 `{len(module.entries)}` {noun}"))
    return make_container(
        title="Lucent \u2014 Command Help",
        description=description,
        fields=fields,
        timestamp=True,
    )


async def _module_help_container(
    ctx: Context,
    module: HelpModule,
    page: int,
    pages: int,
) -> ui.Container:
    """Build one paginated module page container."""
    prefix = _emoji_text(module.emoji)
    title = f"{prefix} {module.name}".strip() if prefix else module.name
    start = page * PAGE_SIZE
    fields = [
        (entry.label, entry.description)
        for entry in module.entries[start : start + PAGE_SIZE]
    ]
    return make_container(
        title=title,
        description=module.description,
        color=module.color,
        fields=fields,
        footer=f"Page {page + 1}/{pages}  \u2022  Select a command for usage",
        timestamp=True,
    )


async def _entry_help_container(
    ctx: Context,
    module: HelpModule,
    entry: HelpEntry,
) -> ui.Container:
    """Build the detail container for a single command."""
    emoji = entry.emoji if entry.emoji is not None else module.emoji
    prefix = _emoji_text(emoji)
    title = f"{prefix} {entry.label}".strip() if prefix else entry.label
    color = _entry_color(entry, getattr(ctx, "bot", None)) or module.color
    fields: list[tuple[str, str]] = [
        ("Usage", f"```{entry.usage}```"),
        ("Example", f"```{entry.example}```"),
        ("Module", module.name),
    ]
    cooldown = getattr(getattr(entry.command, "_buckets", None), "_cooldown", None)
    if cooldown is not None:
        fields.append(("Cooldown", f"{cooldown.rate}x per {cooldown.per:.0f}s"))
    return make_container(
        title=title,
        description=entry.description,
        color=color,
        fields=fields,
        footer="Use Back to return to the module list.",
        timestamp=True,
    )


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


class HelpView(ui.LayoutView):
    """Paginated help browser with module/command selects and buttons."""

    def __init__(
        self,
        ctx: Context,
        bot: Lucent,
        modules: dict[str, HelpModule],
        *,
        module: str | None = None,
        selected: str | None = None,
        initial_container: ui.Container | None = None,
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

        self._home_btn = ui.Button(
            label="Home",
            emoji="\N{HOUSE BUILDING}",
            style=ButtonStyle.blurple,
            custom_id="help_home",
        )
        self._home_btn.callback = self.go_home

        self._back_btn = ui.Button(
            label="Back",
            emoji="\N{LEFTWARDS ARROW WITH HOOK}",
            style=ButtonStyle.gray,
            custom_id="help_back",
        )
        self._back_btn.callback = self.go_back

        self._prev_btn = ui.Button(
            emoji="\N{BLACK LEFT-POINTING TRIANGLE}",
            style=ButtonStyle.gray,
            custom_id="help_prev",
        )
        self._prev_btn.callback = self.previous_page

        self._next_btn = ui.Button(
            emoji="\N{BLACK RIGHT-POINTING TRIANGLE}",
            style=ButtonStyle.gray,
            custom_id="help_next",
        )
        self._next_btn.callback = self.next_page

        self._delete_btn = ui.Button(
            emoji="\N{WASTEBASKET}",
            style=ButtonStyle.red,
            custom_id="help_delete",
        )
        self._delete_btn.callback = self.delete_menu

        self._refresh_components()
        if initial_container is not None:
            self._set_layout(initial_container)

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

        self._prev_btn.disabled = self.module is None or self.page <= 0
        self._next_btn.disabled = (
            self.module is None or self.page >= self._page_count() - 1
        )
        self._back_btn.disabled = not self.history

    def _set_layout(self, container: ui.Container) -> None:
        self.clear_items()
        self.add_item(container)
        self.add_item(ui.ActionRow(self.module_select))
        self.add_item(ui.ActionRow(self.command_select))
        self.add_item(
            ui.ActionRow(
                self._home_btn,
                self._back_btn,
                self._prev_btn,
                self._next_btn,
                self._delete_btn,
            )
        )

    def _remember(self) -> None:
        self.history.append((self.module, self.page, self.selected))

    async def _render_container(self) -> ui.Container:
        if self.selected is not None:
            found = _find_entry(self.modules, self.selected)
            if found is not None:
                module, entry = found
                return await _entry_help_container(self.ctx, module, entry)
        if self.module is None:
            return await _home_help_container(self.ctx, self.modules)
        return await _module_help_container(
            self.ctx,
            self.modules[self.module],
            self.page,
            self._page_count(),
        )

    async def _render(self, interaction: Interaction) -> None:
        container = await self._render_container()
        self._refresh_components()
        self._set_layout(container)
        await interaction.response.edit_message(view=self)

    async def show_module(self, interaction: Interaction, module: str) -> None:
        """Switch to a module, remembering where the user came from."""
        if module not in self.modules:
            await interaction.response.send_message(
                view=red_view(
                    description=f"{self.bot.no} That module is no longer available."
                ),
                ephemeral=True,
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

    async def go_home(self, interaction: Interaction) -> None:
        """Return to the module overview."""
        self._remember()
        self.module = None
        self.page = 0
        self.selected = None
        await self._render(interaction)

    async def go_back(self, interaction: Interaction) -> None:
        """Step back through previous modules and command details."""
        if not self.history:
            await interaction.response.send_message(
                view=red_view(
                    description=f"{self.bot.no} You are already at the home menu."
                ),
                ephemeral=True,
            )
            return
        self.module, self.page, self.selected = self.history.pop()
        await self._render(interaction)

    async def previous_page(self, interaction: Interaction) -> None:
        """Show the previous page of the current module."""
        if self.module is None or self.page <= 0:
            await interaction.response.send_message(
                view=red_view(description=f"{self.bot.no} There is no previous page."),
                ephemeral=True,
            )
            return
        self.page -= 1
        self.selected = None
        await self._render(interaction)

    async def next_page(self, interaction: Interaction) -> None:
        """Show the next page of the current module."""
        if self.module is None or self.page >= self._page_count() - 1:
            await interaction.response.send_message(
                view=red_view(description=f"{self.bot.no} There is no next page."),
                ephemeral=True,
            )
            return
        self.page += 1
        self.selected = None
        await self._render(interaction)

    async def delete_menu(self, interaction: Interaction) -> None:
        """Close the help menu, including ephemeral menus that cannot be deleted."""
        message = interaction.message
        flags = getattr(message, "flags", None)
        ephemeral = bool(flags is not None and getattr(flags, "ephemeral", False))

        async def clear_components() -> None:
            closed_view = make_container(description="Help menu closed.")
            from utils.container import container_view

            payload = {"view": container_view(closed_view)}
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
        for child in self.walk_children():
            if hasattr(child, "disabled"):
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
            view=red_view(
                description=f"{self.bot.no} This help menu belongs to the person who opened it."
            ),
            ephemeral=True,
        )
        return False


class Help(Cog, emoji="\N{INFORMATION SOURCE}"):
    """Interactive command help browser."""

    def __init__(self, bot: Lucent):
        self.bot: Lucent = bot
        self.bot.help_command = None  # type: ignore[assignment]

    async def _respond(self, ctx: Context, view: ui.LayoutView) -> None:
        """Send help publicly for both slash and prefix invocations."""
        interaction = ctx.interaction
        if interaction is not None and not interaction.response.is_done():
            await interaction.response.send_message(view=view)
            return
        await ctx.send(view=view)

    async def _send_help(self, ctx: Context, query: str | None = None) -> None:
        modules = _build_modules(self.bot)
        view: HelpView | None = None
        fallback_view: ui.LayoutView | None = None

        if query:
            wanted = query.strip().casefold()
            for module in modules.values():
                if module.name.casefold() == wanted:
                    container = await _module_help_container(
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
                        initial_container=container,
                    )
                    break
            else:
                found = _find_entry(modules, wanted)
                if found is not None:
                    module, entry = found
                    container = await _entry_help_container(ctx, module, entry)
                    view = HelpView(
                        ctx,
                        self.bot,
                        modules,
                        module=module.name,
                        selected=entry.path,
                        initial_container=container,
                    )
                else:
                    fallback_view = red_view(
                        description=f"{self.bot.no} No module or command named `{query}` was found. "
                        "Use `/help` to browse."
                    )
        else:
            container = await _home_help_container(ctx, modules)
            view = HelpView(
                ctx,
                self.bot,
                modules,
                initial_container=container,
            )

        if view is not None:
            view.message = await self._send_with_view(ctx, view)
        elif fallback_view is not None:
            await self._respond(ctx, fallback_view)

    async def _send_with_view(self, ctx: Context, view: HelpView) -> discord.Message:
        interaction = ctx.interaction
        if interaction is not None and not interaction.response.is_done():
            await interaction.response.send_message(view=view)
            return await interaction.original_response()
        return await ctx.send(view=view)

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
        """Suggest module names."""
        needle = current.strip().casefold().lstrip("/")
        choices: list[app_commands.Choice[str]] = []
        for module in _build_modules(self.bot).values():
            if needle and needle not in module.name.casefold():
                continue
            choices.append(
                app_commands.Choice(
                    name=_truncate(module.name, 100),
                    value=module.name[:100],
                )
            )
        return choices[:25]


async def setup(bot: Lucent) -> None:
    await bot.add_cog(Help(bot))
