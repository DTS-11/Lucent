"""Reusable Discord UI components.

Contains persistent and ephemeral views for pagination, confirmations, tickets,
and role menus, along with their database-backed helpers.
"""

from typing import Any, List, Optional, Union

import chat_exporter
import discord
from discord import ButtonStyle, Interaction, SelectOption, ui
from discord.ext import commands
from discord.ext.commands import Context

from core.bot import Lucent
from core.entitlements import Feature
from utils.config import UPGRADE_URL
from utils.container import (
    BRAND_COLOR,
    build_render_vars,
    container_view,
    golden_view,
    green_view,
    make_container,
    red_view,
    resolve_template_container,
    sub_vars,
)


def _rowcount(status: str) -> int:
    """Return the affected-row count from an asyncpg command tag."""
    try:
        return int(status.rsplit(" ", 1)[-1])
    except (AttributeError, ValueError):
        return 0


class Paginator(ui.LayoutView):
    def __init__(
        self,
        ctx: Context,
        containers: List[ui.Container],
        file_paths: Optional[List[str]] = None,
    ):
        super().__init__(timeout=180)
        self.ctx = ctx
        self.containers = containers
        self.file_paths = file_paths
        self.current = 0

        self.first = ui.Button(emoji="⏮", style=ButtonStyle.gray)
        self.first.callback = self._first
        self.back = ui.Button(emoji="◀", style=ButtonStyle.blurple)
        self.back.callback = self._back
        self.delete = ui.Button(label="Quit", style=ButtonStyle.red)
        self.delete.callback = self._delete
        self.next = ui.Button(emoji="▶", style=ButtonStyle.blurple)
        self.next.callback = self._next
        self.last = ui.Button(emoji="⏭", style=ButtonStyle.gray)
        self.last.callback = self._last

        self._render_layout()

    def _update_button_states(self):
        is_first = self.current == 0
        is_last = self.current == len(self.containers) - 1
        self.first.disabled = is_first
        self.back.disabled = is_first
        self.next.disabled = is_last
        self.last.disabled = is_last

    def _render_layout(self):
        self._update_button_states()
        self.clear_items()
        self.add_item(self.containers[self.current])
        if len(self.containers) > 1:
            self.add_item(
                ui.TextDisplay(f"-# Page {self.current + 1} of {len(self.containers)}")
            )
            self.add_item(
                ui.ActionRow(self.first, self.back, self.delete, self.next, self.last)
            )
        else:
            self.add_item(ui.ActionRow(self.delete))

    def get_current_file(self):
        if self.file_paths and self.current < len(self.file_paths):
            return discord.File(
                self.file_paths[self.current], filename=f"image_{self.current + 1}.png"
            )
        return None

    async def update_message(self, interaction: Interaction):
        file = self.get_current_file()
        self._render_layout()
        await interaction.response.edit_message(
            attachments=[file] if file else [], view=self
        )

    async def _first(self, interaction: Interaction):
        self.current = 0
        await self.update_message(interaction)

    async def _back(self, interaction: Interaction):
        self.current = max(0, self.current - 1)
        await self.update_message(interaction)

    async def _delete(self, interaction: Interaction):
        try:
            await interaction.response.defer()
        except discord.HTTPException:
            pass
        if interaction.message is not None:
            try:
                await interaction.message.delete()
            except discord.HTTPException:
                pass

    async def _next(self, interaction: Interaction):
        self.current = min(len(self.containers) - 1, self.current + 1)
        await self.update_message(interaction)

    async def _last(self, interaction: Interaction):
        self.current = len(self.containers) - 1
        await self.update_message(interaction)

    async def interaction_check(self, interaction: Interaction) -> bool:
        if interaction.user == self.ctx.author:
            return True
        await interaction.response.send_message(
            view=red_view(description=f"{self.ctx.bot.no} Not your command ._."),
            ephemeral=True,
        )
        return False


class ConfirmationView(ui.LayoutView):
    def __init__(
        self,
        ctx: Context,
        timeout: Optional[int] = 300,
        user: Optional[Union[discord.Member, discord.User]] = None,
        container: Optional[ui.Container] = None,
    ):
        super().__init__(timeout=timeout)
        self.value = None
        self.ctx = ctx
        self.user = user or self.ctx.author

        self.confirm = ui.Button(label="Confirm", emoji="✅", style=ButtonStyle.green)
        self.confirm.callback = self._confirm
        self.abort = ui.Button(label="Cancel", emoji="✖", style=ButtonStyle.red)
        self.abort.callback = self._abort

        if container is not None:
            self.add_item(container)
        self.add_item(ui.ActionRow(self.confirm, self.abort))

    async def _confirm(self, interaction: Interaction):
        self.value = True
        await interaction.response.defer()
        self.stop()

    async def _abort(self, interaction: Interaction):
        self.value = False
        await interaction.response.defer()
        self.stop()

    async def interaction_check(self, interaction: Interaction) -> bool:
        if interaction.user != self.user:
            await interaction.response.send_message(
                view=red_view(
                    description=f"{self.ctx.bot.no} This confirmation dialog is not for you ._."
                ),
                ephemeral=True,
            )
            return False
        return True


class TicketView(ui.LayoutView):
    def __init__(
        self,
        bot: Lucent,
        button_label: str = "Open Ticket",
        button_emoji: str = "\N{ADMISSION TICKETS}",
        container: Optional[ui.Container] = None,
    ):
        self.bot = bot
        self.thread_id = None
        super().__init__(timeout=None)
        self.create_ticket = ui.Button(
            label=button_label,
            emoji=button_emoji,
            style=ButtonStyle.blurple,
            custom_id="create_ticket_btn",
        )
        self.create_ticket.callback = self._create_ticket
        if container is not None:
            self.add_item(container)
        self.add_item(ui.ActionRow(self.create_ticket))

    async def _create_ticket(self, interaction: Interaction):
        if not interaction.guild:
            return

        if (
            interaction.guild.me
            and not interaction.guild.me.guild_permissions.create_private_threads
        ):
            return await interaction.response.send_message(
                view=red_view(
                    description=f"{self.bot.no} I'm missing the **Create Private Threads** permission."
                ),
                ephemeral=True,
            )

        await interaction.response.defer(ephemeral=True)

        panel = None
        if self.bot.db and interaction.message:
            panel = await self.bot.db.fetchrow(
                "SELECT * FROM ticket_panels WHERE message_id=$1 AND guild_id=$2",
                interaction.message.id,
                interaction.guild.id,
            )
            if panel is None:
                return await interaction.followup.send(
                    view=red_view(
                        description=f"{self.bot.no} This ticket panel is no longer active."
                    ),
                    ephemeral=True,
                )
            if not panel["enabled"]:
                return await interaction.followup.send(
                    view=red_view(
                        description=f"{self.bot.no} This ticket panel is currently disabled."
                    ),
                    ephemeral=True,
                )

        # The partial unique index on tickets guarantees one open ticket per
        # creator, so check the durable record before creating a thread.
        existing = None
        if self.bot.db:
            existing = await self.bot.db.fetchrow(
                "SELECT thread_id FROM tickets "
                "WHERE guild_id=$1 AND creator_id=$2 AND status='open'",
                interaction.guild.id,
                interaction.user.id,
            )
        if existing is not None:
            existing_thread = interaction.guild.get_thread(existing["thread_id"])
            mention = (
                existing_thread.mention if existing_thread else "an existing thread"
            )
            return await interaction.followup.send(
                view=red_view(
                    description=f"{self.bot.no} You already have an open ticket: {mention}"
                ),
                ephemeral=True,
            )

        if isinstance(interaction.channel, discord.TextChannel):
            tvars = build_render_vars(guild=interaction.guild, user=interaction.user)
            fallback_container = make_container(
                title="Ticket Opened",
                description=(
                    f"Welcome, {interaction.user.mention}!\n\n"
                    "Please describe your issue in detail and a member of our support team will be with you shortly.\n\n"
                    "Use the **Close Ticket** button below when your issue has been resolved."
                ),
                color=0x57F287,
                footer=str(interaction.user),
            )
            if panel and panel.get("template_id"):
                container = await resolve_template_container(
                    self.bot.db,
                    panel["template_id"],
                    fallback_container,
                    guild_id=interaction.guild.id,
                    **tvars,
                )
            else:
                container = fallback_container

            thread = await interaction.channel.create_thread(
                name=f"ticket-{interaction.user}"[:100],
                reason=f"Ticket created by {interaction.user}",
                invitable=False,  # type: ignore
            )
            try:
                await thread.add_user(interaction.user)
                if self.bot.db:
                    inserted = await self.bot.db.execute(
                        "INSERT INTO tickets (guild_id, thread_id, panel_id, creator_id) "
                        "VALUES ($1, $2, $3, $4) "
                        "ON CONFLICT (guild_id, creator_id) WHERE status='open' DO NOTHING",
                        interaction.guild.id,
                        thread.id,
                        panel["id"] if panel else None,
                        interaction.user.id,
                    )
                    if _rowcount(inserted) == 0:
                        try:
                            await thread.delete()
                        except discord.HTTPException:
                            pass
                        return await interaction.followup.send(
                            view=red_view(
                                description=f"{self.bot.no} You already have an open ticket."
                            ),
                            ephemeral=True,
                        )
            except Exception:
                try:
                    await thread.delete()
                except discord.HTTPException:
                    pass
                raise

            support_role = None
            if panel and panel["support_role_id"]:
                support_role = interaction.guild.get_role(panel["support_role_id"])

            mention_text = interaction.user.mention
            if support_role:
                mention_text += f" {support_role.mention}"

            await thread.send(
                view=TicketSettings(
                    thread.id,
                    self.bot,
                    container=container,
                    header=mention_text,
                ),
                allowed_mentions=discord.AllowedMentions(
                    users=True,
                    roles=[support_role] if support_role else False,
                    everyone=False,
                ),
            )
            self.thread_id = thread.id
            self.bot.dispatch(
                "ticket_created",
                interaction.guild,
                {
                    "thread_id": thread.id,
                    "channel_id": thread.id,
                    "user_id": interaction.user.id,
                    "creator_id": interaction.user.id,
                    "panel_id": panel["id"] if panel else None,
                },
            )

            await interaction.followup.send(
                view=green_view(
                    description=f"{self.bot.yes} Your ticket has been created: {thread.mention}"
                ),
                ephemeral=True,
            )


class TicketSettings(ui.LayoutView):
    def __init__(
        self,
        thread_id: int,
        bot,
        container: Optional[ui.Container] = None,
        header: Optional[str] = None,
    ):
        self.thread_id = thread_id
        self.bot = bot
        super().__init__(timeout=None)

        self.close_btn = ui.Button(
            label="Close Ticket",
            emoji="🔒",
            style=ButtonStyle.red,
            custom_id="close_ticket_btn",
        )
        self.close_btn.callback = self._close_ticket

        self.transcript_btn = ui.Button(
            label="Transcript",
            emoji="📄",
            style=ButtonStyle.gray,
            custom_id="ticket_transcript_btn",
        )
        self.transcript_btn.callback = self._ticket_transcript

        if header:
            self.add_item(ui.TextDisplay(header))
        if container is not None:
            self.add_item(container)
        self.add_item(ui.ActionRow(self.close_btn, self.transcript_btn))

    async def check_premium(self, guild_id: int) -> bool:
        service = getattr(self.bot, "entitlements", None)
        if service is None:
            return False
        return await service.has_feature(guild_id, Feature.TICKETS_TRANSCRIPTS)

    async def _close_ticket(self, interaction: Interaction):
        if interaction.guild is None:
            return

        member = interaction.guild.get_member(interaction.user.id)
        if not member or not (
            member.guild_permissions.manage_threads
            or member.guild_permissions.manage_channels
        ):
            return await interaction.response.send_message(
                view=red_view(
                    description=f"{self.bot.no} You need **Manage Threads** or **Manage Channels** permission to close tickets."
                ),
                ephemeral=True,
            )

        thread_id = interaction.channel_id or self.thread_id
        thread = interaction.guild.get_thread(thread_id)
        if thread is None:
            try:
                fetched = await interaction.guild.fetch_channel(thread_id)
                if isinstance(fetched, discord.Thread):
                    thread = fetched
            except discord.HTTPException:
                thread = None

        if thread:
            try:
                await thread.edit(archived=True, locked=True)
            except discord.HTTPException:
                return await interaction.response.send_message(
                    view=red_view(
                        description=f"{self.bot.no} I couldn't archive/lock this thread. Check my **Manage Threads** permission."
                    ),
                    ephemeral=True,
                )

            closed_rows = 0
            if self.bot.db:
                status = await self.bot.db.execute(
                    "UPDATE tickets SET closed_at=NOW(), closed_by=$1, status='closed' "
                    "WHERE thread_id=$2 AND guild_id=$3 AND status='open'",
                    interaction.user.id,
                    thread_id,
                    interaction.guild.id,
                )
                closed_rows = _rowcount(status)

            await interaction.response.send_message(
                view=red_view(
                    description="🔒 This ticket has been closed and archived."
                )
            )
            if self.bot.db and closed_rows == 0:
                await interaction.followup.send(
                    view=red_view(
                        description=f"{self.bot.no} Ticket record was already closed or missing; the thread is archived."
                    ),
                    ephemeral=True,
                )
        else:
            await interaction.response.send_message(
                view=red_view(
                    description=f"{self.bot.no} Unable to find the ticket thread."
                ),
                ephemeral=True,
            )

    async def _ticket_transcript(self, interaction: Interaction):
        if interaction.guild is None:
            return
        if not isinstance(interaction.user, discord.Member) or not (
            interaction.user.guild_permissions.manage_threads
            or interaction.user.guild_permissions.manage_channels
            or interaction.user.guild_permissions.manage_messages
        ):
            return await interaction.response.send_message(
                view=red_view(
                    description=f"{self.bot.no} You need **Manage Threads**, **Manage Channels**, or **Manage Messages** permission to export transcripts."
                ),
                ephemeral=True,
            )

        is_premium = await self.check_premium(interaction.guild.id)
        if not is_premium:
            return await interaction.response.send_message(
                view=golden_view(
                    description=(
                        f"{self.bot.no} Transcripts are available on **Plus** and **Pro** tiers.\n"
                        f"[Upgrade now]({UPGRADE_URL})."
                    )
                ),
                ephemeral=True,
            )

        thread_id = interaction.channel_id or self.thread_id
        thread = interaction.guild.get_thread(thread_id)
        if thread is None:
            try:
                fetched = await interaction.guild.fetch_channel(thread_id)
                if isinstance(fetched, discord.Thread):
                    thread = fetched
            except discord.HTTPException:
                thread = None

        if thread:
            await interaction.response.defer(ephemeral=True)
            try:
                await chat_exporter.quick_export(thread)
                await interaction.followup.send(
                    view=green_view(description=f"{self.bot.yes} Transcript exported."),
                    ephemeral=True,
                )
            except discord.HTTPException:
                await interaction.followup.send(
                    view=red_view(
                        description=f"{self.bot.no} Could not export the transcript. Check my channel permissions."
                    ),
                    ephemeral=True,
                )
        else:
            await interaction.response.send_message(
                view=red_view(
                    description=f"{self.bot.no} Unable to generate a transcript for this ticket."
                ),
                ephemeral=True,
            )


DISCORD_MAX_ITEMS = 25


def _parse_emoji(raw: Optional[str]) -> Optional[discord.PartialEmoji]:
    if not raw:
        return None
    raw = raw.strip()
    if raw.startswith("<") and raw.endswith(">"):
        try:
            animated = raw.startswith("<a:")
            name, emoji_id = raw.rsplit(":", 1)
            name = name.split(":")[-1]
            return discord.PartialEmoji(
                name=name, id=int(emoji_id[:-1]), animated=animated
            )
        except (ValueError, IndexError):
            return None
    # Reject plain ASCII words/sentences that Discord API rejects as invalid emoji.
    if raw.isascii() and not any(ch in raw for ch in ("#", "*", "0", "1", "2", "3", "4", "5", "6", "7", "8", "9")):
        return None
    if len(raw) > 16 or " " in raw:
        return None
    return discord.PartialEmoji(name=raw)


def _item_label(item: dict, guild: Optional[discord.Guild]) -> str:
    label = item.get("label")
    if label:
        return label[:80]
    if guild:
        role = guild.get_role(item["role_id"])
        if role:
            return role.name[:80]
    return f"Role {item['role_id']}"


class RoleMenuButton(discord.ui.Button["RoleMenuView"]):
    def __init__(self, menu_id: int, item: dict, guild: Optional[discord.Guild]):
        super().__init__(
            style=ButtonStyle.secondary,
            label=_item_label(item, guild),
            emoji=_parse_emoji(item.get("emoji")),
            custom_id=f"rm:btn:{menu_id}:{item['role_id']}",
        )
        self.menu_id = menu_id
        self.role_id = item["role_id"]

    async def callback(self, interaction: Interaction) -> None:
        await _handle_button(interaction, self.menu_id, self.role_id)


class RoleMenuSelect(discord.ui.Select["RoleMenuView"]):
    def __init__(
        self,
        menu_id: int,
        menu: dict,
        items: list[dict],
        guild: Optional[discord.Guild],
    ):
        options = [
            SelectOption(
                label=_item_label(item, guild),
                value=str(item["role_id"]),
                description=(item.get("description") or None),
                emoji=_parse_emoji(item.get("emoji")),
            )
            for item in items
        ]
        if not options:
            options = [SelectOption(label="(empty)", value="0", default=False)]

        if menu.get("mode") == "single":
            min_values, max_values = 0, 1
        else:
            limit = menu.get("max_selections") or len(items) or 1
            max_values = max(1, min(limit, len(items) or 1, DISCORD_MAX_ITEMS))
            min_values = 0

        super().__init__(
            placeholder="Pick your roles…",
            min_values=min_values,
            max_values=max_values,
            options=options,
            custom_id=f"rm:sel:{menu_id}",
        )
        self.menu_id = menu_id

    async def callback(self, interaction: Interaction) -> None:
        await _handle_select(interaction, self.menu_id, self.values)


class RoleMenuView(ui.LayoutView):
    """View used both for sending new menus and for persistent reattachment."""

    def __init__(
        self,
        menu: dict,
        items: list[dict],
        guild: Optional[discord.Guild],
        container: Optional[ui.Container] = None,
    ):
        super().__init__(timeout=None)
        menu_id = menu["id"]
        items = items[:DISCORD_MAX_ITEMS]

        if container is not None:
            self.add_item(container)

        if menu.get("type") == "select":
            self.add_item(ui.ActionRow(RoleMenuSelect(menu_id, menu, items, guild)))
        else:
            for i in range(0, len(items), 5):
                row_buttons = [
                    RoleMenuButton(menu_id, item, guild) for item in items[i : i + 5]
                ]
                self.add_item(ui.ActionRow(*row_buttons))


async def _fetch_menu(
    bot: Lucent, menu_id: int, guild_id: Optional[int] = None
) -> Optional[dict]:
    if not bot.db:
        return None
    if guild_id is None:
        row = await bot.db.fetchrow("SELECT * FROM role_menus WHERE id=$1", menu_id)
    else:
        row = await bot.db.fetchrow(
            "SELECT * FROM role_menus WHERE id=$1 AND guild_id=$2", menu_id, guild_id
        )
    return dict(row) if row else None


async def _fetch_items(
    bot: Lucent, menu_id: int, guild_id: Optional[int] = None
) -> list[dict]:
    if not bot.db:
        return []
    if guild_id is None:
        rows = await bot.db.fetch(
            "SELECT * FROM role_menu_items WHERE menu_id=$1 ORDER BY position, role_id",
            menu_id,
        )
    else:
        rows = await bot.db.fetch(
            "SELECT item.* FROM role_menu_items AS item "
            "JOIN role_menus AS menu ON menu.id=item.menu_id "
            "WHERE item.menu_id=$1 AND menu.guild_id=$2 "
            "ORDER BY item.position, item.role_id",
            menu_id,
            guild_id,
        )
    return [dict(r) for r in rows]


def build_container(
    menu: dict,
    items: list[dict],
    guild: Optional[discord.Guild],
    *,
    render_vars: Optional[dict[str, str]] = None,
) -> ui.Container:
    rv = render_vars or build_render_vars(guild=guild)
    title = sub_vars(menu.get("title") or menu["name"], rv)
    description = sub_vars(menu.get("description"), rv)
    if not description:
        bullets = []
        for item in items:
            label = _item_label(item, guild)
            emoji = item.get("emoji") or ""
            bullets.append(f"{emoji} <@&{item['role_id']}> — {label}".strip())
        description = "\n".join(bullets) or "No roles configured yet."
    return make_container(title=title, description=description, color=BRAND_COLOR)


async def _build_container_with_template(
    bot: Lucent,
    menu: dict,
    items: list[dict],
    guild: Optional[discord.Guild],
    *,
    channel: Optional[Any] = None,
) -> ui.Container:
    """Build the menu container, falling back to the inline title/description if no template."""
    rv = build_render_vars(guild=guild, channel=channel)
    fallback = build_container(menu, items, guild, render_vars=rv)
    return await resolve_template_container(
        bot.db,
        menu.get("template_id"),
        fallback,
        guild_id=menu["guild_id"],
        **rv,
    )


async def publish_menu(
    bot: Lucent,
    menu: dict,
    items: list[dict],
    channel: discord.abc.Messageable,
) -> discord.Message:
    """Post a new menu message and persist its IDs. Returns the sent message."""

    guild = getattr(channel, "guild", None)
    container = await _build_container_with_template(
        bot, menu, items, guild, channel=channel
    )
    view = RoleMenuView(menu, items, guild, container=container)
    message = await channel.send(view=view)
    if bot.db:
        await bot.db.execute(
            "UPDATE role_menus SET channel_id=$1, message_id=$2, updated_at=NOW() "
            "WHERE id=$3 AND guild_id=$4",
            message.channel.id,
            message.id,
            menu["id"],
            menu["guild_id"],
        )
    bot.add_view(view, message_id=message.id)
    return message


async def refresh_menu(
    bot: Lucent, menu_id: int, guild_id: Optional[int] = None
) -> bool:
    """Rebuild the container + view for an existing posted menu. No-op if not posted."""

    menu = await _fetch_menu(bot, menu_id, guild_id)
    if not menu or not menu.get("message_id") or not menu.get("channel_id"):
        return False

    guild = bot.get_guild(menu["guild_id"])
    channel = (
        (guild.get_channel(menu["channel_id"]) or guild.get_thread(menu["channel_id"]))
        if guild
        else None
    )
    if channel is None and guild is not None:
        try:
            channel = await guild.fetch_channel(menu["channel_id"])
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            channel = None
    if not isinstance(channel, (discord.TextChannel, discord.Thread)):
        return False

    items = await _fetch_items(bot, menu_id, menu["guild_id"])
    container = await _build_container_with_template(
        bot, menu, items, guild, channel=channel
    )
    view = RoleMenuView(menu, items, guild, container=container)
    try:
        message = await channel.fetch_message(menu["message_id"])
        await message.edit(view=view)
    except (discord.NotFound, discord.Forbidden):
        return False

    bot.add_view(view, message_id=menu["message_id"])
    return True


async def _ensure_can_use(
    interaction: Interaction, menu: dict
) -> tuple[bool, discord.Member | None]:
    bot: Lucent = interaction.client  # type: ignore[assignment]
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(
            view=red_view(
                description=f"{bot.no} Role menus can only be used in a server."
            ),
            ephemeral=True,
        )
        return False, None

    if not menu.get("enabled", True):
        await interaction.response.send_message(
            view=red_view(description=f"{bot.no} This role menu is disabled."),
            ephemeral=True,
        )
        return False, None

    required = menu.get("required_role_id")
    if required:
        if not any(r.id == required for r in interaction.user.roles):
            await interaction.response.send_message(
                view=red_view(
                    description=f"{bot.no} You need <@&{required}> to use this menu."
                ),
                ephemeral=True,
            )
            return False, None

    return True, interaction.user


async def _handle_button(interaction: Interaction, menu_id: int, role_id: int) -> None:
    bot: Lucent = interaction.client  # type: ignore[assignment]
    menu = await _fetch_menu(
        bot, menu_id, interaction.guild.id if interaction.guild else None
    )
    if not menu:
        await interaction.response.send_message(
            view=red_view(description=f"{bot.no} This menu no longer exists."),
            ephemeral=True,
        )
        return

    ok, member = await _ensure_can_use(interaction, menu)
    if not ok or not member or not interaction.guild:
        return

    role = interaction.guild.get_role(role_id)
    if not role:
        await interaction.response.send_message(
            view=red_view(description=f"{bot.no} That role no longer exists."),
            ephemeral=True,
        )
        return

    if (
        not interaction.guild.me.guild_permissions.manage_roles
        or role >= interaction.guild.me.top_role
    ):
        await interaction.response.send_message(
            view=red_view(
                description=f"{bot.no} I can't manage **{role.name}** — check my permissions and role position."
            ),
            ephemeral=True,
        )
        return

    items = await _fetch_items(bot, menu_id, interaction.guild.id)
    menu_role_ids = {it["role_id"] for it in items}
    user_role_ids = {r.id for r in member.roles}
    has_role = role.id in user_role_ids
    mode = menu.get("mode") or "multi"

    try:
        if has_role:
            await member.remove_roles(role, reason=f"Role menu {menu_id}")
            msg = f"{bot.yes} Removed {role.mention}."
        else:
            if mode == "single":
                bot_top = interaction.guild.me.top_role
                to_remove = [
                    interaction.guild.get_role(rid)
                    for rid in (menu_role_ids & user_role_ids)
                    if rid != role.id
                ]
                to_remove = [r for r in to_remove if r and r < bot_top]
                if to_remove:
                    await member.remove_roles(
                        *to_remove, reason=f"Role menu {menu_id} (single)"
                    )
            elif menu.get("max_selections"):
                limit = menu["max_selections"]
                current_from_menu = menu_role_ids & user_role_ids
                if len(current_from_menu) >= limit:
                    await interaction.response.send_message(
                        view=red_view(
                            description=(
                                f"{bot.no} You can only pick **{limit}** role(s) from this menu. "
                                f"Remove one first."
                            )
                        ),
                        ephemeral=True,
                    )
                    return
            await member.add_roles(role, reason=f"Role menu {menu_id}")
            msg = f"{bot.yes} Gave you {role.mention}."
    except discord.Forbidden:
        await interaction.response.send_message(
            view=red_view(
                description=f"{bot.no} I don't have permission to change your roles."
            ),
            ephemeral=True,
        )
        return
    except discord.HTTPException:
        await interaction.response.send_message(
            view=red_view(
                description=f"{bot.no} Something went wrong updating your roles."
            ),
            ephemeral=True,
        )
        return

    await interaction.response.send_message(
        view=green_view(description=msg), ephemeral=True
    )


async def _handle_select(
    interaction: Interaction, menu_id: int, values: list[str]
) -> None:
    bot: Lucent = interaction.client  # type: ignore[assignment]
    menu = await _fetch_menu(
        bot, menu_id, interaction.guild.id if interaction.guild else None
    )
    if not menu:
        await interaction.response.send_message(
            view=red_view(description=f"{bot.no} This menu no longer exists."),
            ephemeral=True,
        )
        return

    ok, member = await _ensure_can_use(interaction, menu)
    if not ok or not member or not interaction.guild:
        return

    if not interaction.guild.me.guild_permissions.manage_roles:
        await interaction.response.send_message(
            view=red_view(
                description=f"{bot.no} I'm missing the Manage Roles permission."
            ),
            ephemeral=True,
        )
        return

    items = await _fetch_items(bot, menu_id, interaction.guild.id)
    menu_role_ids = {it["role_id"] for it in items}

    selected_ids: set[int] = set()
    for v in values:
        try:
            selected_ids.add(int(v))
        except ValueError:
            continue
    selected_ids &= menu_role_ids

    mode = menu.get("mode") or "multi"
    max_sel = menu.get("max_selections")
    if mode == "single" and len(selected_ids) > 1:
        return await interaction.response.send_message(
            view=red_view(
                description=f"{bot.no} This menu only allows selecting **1** role."
            ),
            ephemeral=True,
        )
    if max_sel and len(selected_ids) > int(max_sel):
        return await interaction.response.send_message(
            view=red_view(
                description=f"{bot.no} You can only select up to **{max_sel}** role(s) from this menu."
            ),
            ephemeral=True,
        )

    bot_top = interaction.guild.me.top_role
    manageable = lambda r: r is not None and r < bot_top  # noqa: E731

    user_role_ids = {r.id for r in member.roles}
    to_add: list[discord.Role] = []
    to_remove: list[discord.Role] = []

    for rid in selected_ids - user_role_ids:
        role = interaction.guild.get_role(rid)
        if manageable(role):
            to_add.append(role)  # type: ignore[arg-type]

    for rid in (menu_role_ids & user_role_ids) - selected_ids:
        role = interaction.guild.get_role(rid)
        if manageable(role):
            to_remove.append(role)  # type: ignore[arg-type]

    try:
        if to_add:
            await member.add_roles(*to_add, reason=f"Role menu {menu_id} select")
        if to_remove:
            await member.remove_roles(*to_remove, reason=f"Role menu {menu_id} select")
    except discord.Forbidden:
        await interaction.response.send_message(
            view=red_view(
                description=f"{bot.no} I don't have permission to change your roles."
            ),
            ephemeral=True,
        )
        return
    except discord.HTTPException:
        await interaction.response.send_message(
            view=red_view(
                description=f"{bot.no} Something went wrong updating your roles."
            ),
            ephemeral=True,
        )
        return

    parts = []
    if to_add:
        parts.append("**+** " + ", ".join(r.mention for r in to_add))
    if to_remove:
        parts.append("**−** " + ", ".join(r.mention for r in to_remove))
    summary = f"{bot.yes} " + ("\n".join(parts) if parts else "No changes.")
    await interaction.response.send_message(
        view=green_view(description=summary), ephemeral=True
    )
