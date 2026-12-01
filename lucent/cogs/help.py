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

_CATEGORY_DESCRIPTIONS: dict[str, str] = {
    "Moderation Actions": "Bans, kicks, timeouts, warnings and message controls",
    "Server Management": "Roles, channels, visibility, logs and insights",
    "Information": (
        "Help and setup information. Message Content "
        "dependent features are unavailable/future (no intent)."
    ),
    "Automation": "Workflows, automod and anti-alt configuration",
    "Community": "Tags, templates, tickets and role menus",
    "Utility": "Bot status, timezone, billing, invites and server/user utilities",
    "Quick Actions": "Right-click moderation shortcuts",
    "Other": "Additional commands",
}


def _emoji_text(value: Any) -> str:
    """Render an emoji for embed titles, field names, and select options."""
    return str(value) if value is not None else ""


def _emoji_key(emoji: Any) -> str:
    """Return a stable key for deduplicating custom and Unicode emojis."""
    emoji_id = getattr(emoji, "id", None)
    return str(emoji_id) if emoji_id is not None else str(emoji)


_CATEGORY_FALLBACK_EMOJIS: dict[str, discord.PartialEmoji] = {
    "Moderation Actions": discord.PartialEmoji(name="\N{SHIELD}"),
    "Server Management": discord.PartialEmoji(name="\N{CLIPBOARD}"),
    "Information": discord.PartialEmoji(name="\N{INFORMATION SOURCE}"),
    "Automation": discord.PartialEmoji(name="\N{GEAR}"),
    "Community": discord.PartialEmoji(name="\N{SPEECH BALLOON}"),
    "Utility": discord.PartialEmoji(name="\N{TOOLBOX}"),
    "Quick Actions": discord.PartialEmoji(name="\N{HIGH VOLTAGE SIGN}"),
    "Other": discord.PartialEmoji(name="\N{COMPASS}"),
}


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
    """Resolve the emoji declared on the cog that owns an app command.

    ``Cog.emoji`` uses ``bot.get_emoji()`` for numeric IDs, so guild emoji are
    fetched from the bot's cache and unknown IDs still render as partial emoji.
    """
    cog = _command_cog(command, bot)
    return getattr(cog, "emoji", None)


def _category_emojis(categories: dict[str, list[HelpEntry]]) -> dict[str, Any]:
    """Pick a distinct cog-resolved emoji for each help category."""
    result: dict[str, Any] = {}
    used: set[str] = set()
    for category, entries in categories.items():
        chosen = None
        for entry in entries:
            if entry.emoji is None:
                continue
            key = _emoji_key(entry.emoji)
            if key not in used:
                chosen = entry.emoji
                used.add(key)
                break
        if chosen is None:
            fallback = _CATEGORY_FALLBACK_EMOJIS.get(category)
            if fallback is not None and _emoji_key(fallback) not in used:
                chosen = fallback
                used.add(_emoji_key(fallback))
            else:
                for entry in entries:
                    if entry.emoji is not None:
                        chosen = entry.emoji
                        break
        if chosen is not None:
            result[category] = chosen
    return result


def _entry_color(entry: HelpEntry, bot: Lucent | None) -> int | None:
    """Return the owning cog's emoji color for a help entry, if available."""
    cog = _command_cog(entry.command, bot)
    color = getattr(cog, "color", None)
    return color if isinstance(color, int) else None


def _category_color(entries: list[HelpEntry], bot: Lucent | None) -> int | None:
    """Pick a representative cog emoji color for a category page."""
    for entry in entries:
        color = _entry_color(entry, bot)
        if color is not None:
            return color
    return None


_MOD_ACTIONS = frozenset(
    {
        "ban",
        "unban",
        "banlist",
        "kick",
        "timeout",
        "warn",
        "warnings",
        "clear",
        "slowmode",
        "prune",
        "nick",
        "decancer",
        "visibility",
        "lock",
    }
)
_CATEGORY_BY_COG: dict[str, str] = {
    "help": "Information",
    "setup": "Information",
    "mod": "Moderation Actions",
    "safety": "Automation",
    "workflows": "Automation",
    "tickets": "Community",
    "rolemenus": "Community",
    "tags": "Community",
    "templates": "Community",
    "utility": "Utility",
    "moderationactions": "Moderation Actions",
    "servermanagement": "Server Management",
}
_TOP_LEVEL_CATEGORIES: dict[str, str] = {
    "help": "Information",
    "setup": "Information",
    "view_setup": "Information",
    "info": "Information",
    "antialt": "Automation",
    "automod": "Automation",
    "workflow": "Automation",
    "tag": "Community",
    "template": "Community",
    "tickets": "Community",
    "rolemenu": "Community",
}
_HIDDEN_HELP_NAMES = frozenset({"jishaku"})


@dataclass(frozen=True)
class HelpEntry:
    """One discoverable command with ready-to-show usage text."""

    path: str
    category: str
    label: str
    description: str
    usage: str
    example: str
    command: HelpCommand
    emoji: Any | None = None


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
    """Recognize developer cogs that should never appear in user help."""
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


def _command_category(command: HelpCommand, fallback: str) -> str:
    owner = getattr(command, "binding", None) or getattr(command, "cog", None)
    cog_name = (getattr(owner, "qualified_name", "") or "").casefold()
    if cog_name in _CATEGORY_BY_COG:
        return _CATEGORY_BY_COG[cog_name]
    module = getattr(command, "module", "") or ""
    module_name = module.rsplit(".", 1)[-1].casefold()
    if module_name in _CATEGORY_BY_COG:
        return _CATEGORY_BY_COG[module_name]
    return fallback


def _make_entry(
    command: HelpCommand,
    path: str,
    category: str,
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
        category=category,
        label=label,
        description=_short_description(command),
        usage=usage.strip()[:300],
        example=example.strip()[:300],
        command=command,
        emoji=emoji,
    )


def _build_entries(bot: Lucent) -> dict[str, list[HelpEntry]]:
    """Build categorized help entries from live prefix and application commands."""
    categories: dict[str, list[HelpEntry]] = {
        name: [] for name in _CATEGORY_DESCRIPTIONS
    }
    app_paths: dict[str, HelpCommand] = {}

    def add(command: HelpCommand, path: str, category: str, **kwargs: Any) -> None:
        if _is_internal(command):
            return
        categories.setdefault(category, []).append(
            _make_entry(command, path, category, bot, **kwargs)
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
        category = _TOP_LEVEL_CATEGORIES.get(
            path.split(" ", 1)[0], _command_category(command, "Other")
        )
        add(command, path, category, app_command=command)

    for command in bot.tree.get_commands(type=discord.AppCommandType.chat_input):
        walk_app(command)

    for menu_type in (discord.AppCommandType.user, discord.AppCommandType.message):
        for menu in bot.tree.get_commands(type=menu_type):
            add(menu, menu.name, "Quick Actions", app_command=menu)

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
        first = path.split(" ", 1)[0]
        if first in _MOD_ACTIONS:
            category = "Moderation Actions"
        elif first in {
            "logs",
            "insights",
            "channel",
            "role",
            "slowmode",
        }:
            category = "Server Management"
        elif first in {"antialt", "automod", "workflow"}:
            category = "Automation"
        elif first in {
            "tag",
            "template",
            "tickets",
            "tsetup",
            "tpanels",
            "tdelete",
            "tadd",
            "tremove",
            "tclose",
            "trename",
            "rolemenu",
        }:
            category = "Community"
        else:
            category = _command_category(command, "Other")
        add(command, path, category)

    for entry in categories.get("Information", []):
        if (
            entry.path in {"help", "setup", "view_setup"}
            and entry.path not in app_paths
        ):
            app_paths[entry.path] = entry.command

    for entries in categories.values():
        entries.sort(key=lambda entry: entry.path)
    return {name: entries for name, entries in categories.items() if entries}


def _find_entry(
    categories: dict[str, list[HelpEntry]], query: str
) -> tuple[str, HelpEntry] | None:
    """Find an entry by full path, falling back to a unique leaf name."""
    wanted = query.strip().lstrip("/").casefold()
    all_entries = [
        (category, entry)
        for category, entries in categories.items()
        for entry in entries
    ]
    for category, entry in all_entries:
        if entry.path.casefold() == wanted:
            return category, entry
    matches = [
        (category, entry)
        for category, entry in all_entries
        if entry.path.rsplit(" ", 1)[-1] == wanted
    ]
    return matches[0] if len(matches) == 1 else None


async def _home_help_embed(
    ctx: Context,
    categories: dict[str, list[HelpEntry]],
    emojis: dict[str, Any] | None = None,
) -> discord.Embed:
    """Build the compact landing embed; navigation lives in the view."""
    emojis = emojis or _category_emojis(categories)
    embed = await ctx_embed(ctx, title="Lucent \u2014 Command Help", timestamp=True)
    embed.description = (
        "**Your server, on autopilot.**\n"
        "Automate the boring parts of Discord with custom rules, welcome flows, "
        "and built-in anti-alt & automod protection. Fast, reliable, and zero bloat.\n\n"
        "**Quick guide:**\n"
        "• Mention (`@Lucent ban @user spam`) for daily commands and arguments.\n"
        "• Slash (`/help`, `/setup`, `/view_setup`, `/status`) for discovery and setup.\n"
        "• Right-click a user or message for quick moderation actions.\n\n"
        "Pick a category below, then select an entry for usage and an example. "
        "Use `/help <name>` to jump straight to details. "
        "`<>` required  •  `[]` optional\n\n"
        f"[Invite]({REG_INVITE}) \u2022 [Support]({SUPPORT_SERVER}) \u2022 "
        f"[Source]({REPO_LINK})"
    )
    for category, entries in categories.items():
        label = f"{_emoji_text(emojis.get(category))} {category}".strip()
        embed.add_field(
            name=label,
            value=f"{_CATEGORY_DESCRIPTIONS.get(category, '')} \u2014 `{len(entries)}` commands",
            inline=False,
        )
    return embed


async def _category_help_embed(
    ctx: Context,
    category: str,
    entries: list[HelpEntry],
    page: int,
    pages: int,
    emojis: dict[str, Any] | None = None,
) -> discord.Embed:
    """Build one paginated category page (never one giant embed)."""
    prefix = _emoji_text((emojis or {}).get(category))
    title = f"{prefix} {category}".strip() if prefix else category
    color = _category_color(entries, getattr(ctx, "bot", None))
    embed = await ctx_embed(ctx, title=title, color=color, timestamp=True)
    embed.description = _CATEGORY_DESCRIPTIONS.get(category, "")
    distinct_emojis = {
        _emoji_key(entry.emoji) for entry in entries if entry.emoji is not None
    }
    show_entry_emoji = len(distinct_emojis) > 1
    start = page * PAGE_SIZE
    for entry in entries[start : start + PAGE_SIZE]:
        field_name = (
            f"{_emoji_text(entry.emoji)} {entry.label}".strip()
            if show_entry_emoji and entry.emoji is not None
            else entry.label
        )
        embed.add_field(name=field_name, value=entry.description, inline=False)
    embed.set_footer(
        text=f"Page {page + 1}/{pages}  \u2022  Select a command for usage",
        icon_url=ctx.author.display_avatar.url,
    )
    return embed


async def _entry_help_embed(
    ctx: Context,
    category: str,
    entry: HelpEntry,
    emojis: dict[str, Any] | None = None,
) -> discord.Embed:
    """Build the detail embed for a single command."""
    emoji = entry.emoji if entry.emoji is not None else (emojis or {}).get(category)
    prefix = _emoji_text(emoji)
    title = f"{prefix} {entry.label}".strip() if prefix else entry.label
    color = _entry_color(entry, getattr(ctx, "bot", None))
    embed = await ctx_embed(ctx, title=title, color=color, timestamp=True)
    embed.description = entry.description
    embed.add_field(name="Usage", value=f"```{entry.usage}```", inline=False)
    embed.add_field(name="Example", value=f"```{entry.example}```", inline=False)
    embed.add_field(name="Category", value=category, inline=True)
    cooldown = getattr(getattr(entry.command, "_buckets", None), "_cooldown", None)
    if cooldown is not None:
        embed.add_field(
            name="Cooldown",
            value=f"{cooldown.rate}x per {cooldown.per:.0f}s",
            inline=True,
        )
    embed.set_footer(
        text="Use Back to return to the category list.",
        icon_url=ctx.author.display_avatar.url,
    )
    return embed


class _HelpCategorySelect(ui.Select):
    """Top-level category picker."""

    def __init__(self, view: HelpView) -> None:
        self.help_view = view
        options = [
            SelectOption(
                label=category[:100],
                description=_truncate(description, 100),
                emoji=view.category_emojis.get(category),
            )
            for category, description in _CATEGORY_DESCRIPTIONS.items()
            if category in view.categories
        ]
        super().__init__(
            placeholder="Choose a category\u2026",
            min_values=1,
            max_values=1,
            options=options[:25],
            custom_id="help_category_select",
        )

    async def callback(self, interaction: Interaction) -> None:
        await self.help_view.show_category(interaction, self.values[0])


class _HelpCommandSelect(ui.Select):
    """Command picker for the current category page."""

    def __init__(self, view: HelpView) -> None:
        self.help_view = view
        super().__init__(
            placeholder="Choose a command\u2026",
            min_values=1,
            max_values=1,
            options=[SelectOption(label="Choose a category first", value="__home")],
            custom_id="help_command_select",
        )

    async def callback(self, interaction: Interaction) -> None:
        if self.values[0] == "__home":
            await self.help_view.go_home(interaction)
        else:
            await self.help_view.show_entry(interaction, self.values[0])


class HelpView(ui.View):
    """Paginated help browser with category/command selects and buttons."""

    def __init__(
        self,
        ctx: Context,
        bot: Lucent,
        categories: dict[str, list[HelpEntry]],
        *,
        category: str | None = None,
        selected: str | None = None,
        category_emojis: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(timeout=180)
        self.ctx = ctx
        self.bot = bot
        self.categories = categories
        self.category = category
        self.selected = selected
        self.page = 0
        self.history: list[tuple[str | None, int, str | None]] = []
        self.message: discord.Message | None = None
        self.category_emojis = (
            _category_emojis(categories) if category_emojis is None else category_emojis
        )
        self.category_select = _HelpCategorySelect(self)
        self.command_select = _HelpCommandSelect(self)
        self.add_item(self.category_select)
        self.add_item(self.command_select)
        self._refresh_components()

    def _page_count(self) -> int:
        if self.category is None:
            return 1
        return max(1, math.ceil(len(self.categories[self.category]) / PAGE_SIZE))

    def _page_entries(self) -> list[HelpEntry]:
        if self.category is None:
            return []
        entries = self.categories[self.category]
        return entries[self.page * PAGE_SIZE : (self.page + 1) * PAGE_SIZE]

    def _refresh_components(self) -> None:
        if self.category is not None and self.selected is None:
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
            options = [SelectOption(label="Choose a category", value="__home")]
        self.command_select.options = options[:25]

        disabled = {
            "help_prev": self.category is None or self.page <= 0,
            "help_next": self.category is None or self.page >= self._page_count() - 1,
            "help_back": not self.history,
        }
        for child in self.children:
            custom_id = getattr(child, "custom_id", "")
            if custom_id in disabled:
                cast(Any, child).disabled = disabled[custom_id]

    def _remember(self) -> None:
        self.history.append((self.category, self.page, self.selected))

    async def _render_embed(self) -> discord.Embed:
        if self.selected is not None:
            found = _find_entry(self.categories, self.selected)
            if found is not None:
                category, entry = found
                return await _entry_help_embed(
                    self.ctx, category, entry, self.category_emojis
                )
        if self.category is None:
            return await _home_help_embed(
                self.ctx, self.categories, self.category_emojis
            )
        return await _category_help_embed(
            self.ctx,
            self.category,
            self.categories[self.category],
            self.page,
            self._page_count(),
            self.category_emojis,
        )

    async def _render(self, interaction: Interaction) -> None:
        embed = await self._render_embed()
        self._refresh_components()
        await interaction.response.edit_message(embed=embed, view=self)

    async def show_category(self, interaction: Interaction, category: str) -> None:
        """Switch to a category, remembering where the user came from."""
        if category not in self.categories:
            await interaction.response.send_message(
                "That category is no longer available.", ephemeral=True
            )
            return
        self._remember()
        self.category = category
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
        """Return to the category overview."""
        self._remember()
        self.category = None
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
        """Step back through previous categories and command details."""
        if not self.history:
            await interaction.response.send_message(
                "You are already at the home menu.", ephemeral=True
            )
            return
        self.category, self.page, self.selected = self.history.pop()
        await self._render(interaction)

    @ui.button(
        emoji="\N{BLACK LEFT-POINTING TRIANGLE}",
        style=ButtonStyle.gray,
        custom_id="help_prev",
    )
    async def previous_page(self, interaction: Interaction, button: ui.Button) -> None:
        """Show the previous page of the current category."""
        if self.category is None or self.page <= 0:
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
        """Show the next page of the current category."""
        if self.category is None or self.page >= self._page_count() - 1:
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
        categories = _build_entries(self.bot)
        category_emojis = _category_emojis(categories)
        view: HelpView | None = None

        if query:
            wanted = query.strip().casefold()
            for category, entries in categories.items():
                if category.casefold() == wanted:
                    embed = await _category_help_embed(
                        ctx,
                        category,
                        entries,
                        0,
                        math.ceil(len(entries) / PAGE_SIZE),
                        category_emojis,
                    )
                    view = HelpView(
                        ctx,
                        self.bot,
                        categories,
                        category=category,
                        category_emojis=category_emojis,
                    )
                    break
            else:
                found = _find_entry(categories, wanted)
                if found is not None:
                    category, entry = found
                    embed = await _entry_help_embed(
                        ctx, category, entry, category_emojis
                    )
                    view = HelpView(
                        ctx,
                        self.bot,
                        categories,
                        category=category,
                        selected=entry.path,
                        category_emojis=category_emojis,
                    )
                else:
                    embed = red_embed(
                        description=f"No command or category named `{query}` was found. "
                        "Use `/help` to browse."
                    )
        else:
            embed = await _home_help_embed(ctx, categories, category_emojis)
            view = HelpView(
                ctx,
                self.bot,
                categories,
                category_emojis=category_emojis,
            )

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
        help="Browse commands or get detailed help for one command/category.",
        with_app_command=True,
    )
    @app_commands.describe(query="Command or category to look up (optional)")
    async def help_command(self, ctx: Context, *, query: str | None = None) -> None:
        """Browse the interactive command menu or look up one command."""
        await self._send_help(ctx, query)

    @help_command.autocomplete("query")
    async def help_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Suggest real slash paths and category names."""
        current = current.casefold().lstrip("/")
        names: set[str] = set()
        for category, entries in _build_entries(self.bot).items():
            if not current or current in category.casefold():
                names.add(category)
            for entry in entries:
                if not current or current in entry.path.casefold():
                    names.add(entry.path)
        return [
            app_commands.Choice(name=name[:100], value=name)
            for name in sorted(names)[:25]
        ]


async def setup(bot: Lucent) -> None:
    await bot.add_cog(Help(bot))
