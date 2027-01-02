"""Persistent interaction registration.

Adds internal cogs that re-register role-menu and ticket views on startup so
buttons and selects keep working after a restart.
"""

from __future__ import annotations

import datetime
import logging

from discord.ext import tasks

from core.bot import Lucent
from core.cog import Cog
from core.database import TRANSIENT_DB_ERRORS, log_db_error, run_with_db_retry
from utils.ui import (
    RoleMenuView,
    TicketSettings,
    TicketView,
    _fetch_items,
    refresh_menu,
)

logger = logging.getLogger("bot")


class RoleMenuEvents(Cog):
    """Persistent view registration and automatic refresh sync for role menus."""

    def __init__(self, bot: Lucent):
        self.bot = bot
        self._last_sync_at: datetime.datetime | None = None

    async def register_persistent_views(self) -> None:
        if not self.bot.db:
            return
        if self._last_sync_at is None:
            now_db = await run_with_db_retry(
                lambda: self.bot.db.fetchval("SELECT NOW()"),
                pool=self.bot.db,
                log=logger,
                label="Role menu sync clock init",
                default=None,
            )
            self._last_sync_at = now_db or datetime.datetime.now(datetime.timezone.utc)
        rows = await run_with_db_retry(
            lambda: self.bot.db.fetch(
                "SELECT * FROM role_menus WHERE enabled=TRUE AND message_id IS NOT NULL"
            ),
            pool=self.bot.db,
            log=logger,
            label="Role menu startup registration",
            default=[],
        )
        for row in rows:
            menu = dict(row)
            items = await run_with_db_retry(
                lambda m_id=menu["id"]: _fetch_items(self.bot, m_id),
                pool=self.bot.db,
                log=logger,
                label=f"Role menu items lookup ({menu['id']})",
                default=[],
            )
            guild = self.bot.get_guild(menu["guild_id"])
            try:
                view = RoleMenuView(menu, items, guild)
                self.bot.add_view(view, message_id=menu["message_id"])
            except Exception as e:
                logger.warning(
                    "Failed to register role menu %s: %r",
                    menu["id"],
                    e,
                    exc_info=e,
                )

    async def cog_load(self) -> None:
        if self.bot.db:
            await self.register_persistent_views()
        if not self._sync_updated_menus.is_running():
            self._sync_updated_menus.start()

    async def cog_unload(self) -> None:
        if self._sync_updated_menus.is_running():
            self._sync_updated_menus.cancel()

    async def sync_updated_menus_once(self) -> int:
        """Refresh any posted role menus updated in the DB since the last check."""
        if not self.bot.db:
            return 0
        if self._last_sync_at is None:
            now_db = await run_with_db_retry(
                lambda: self.bot.db.fetchval("SELECT NOW()"),
                pool=self.bot.db,
                log=logger,
                label="Role menu sync clock init",
                default=None,
            )
            self._last_sync_at = now_db or datetime.datetime.now(datetime.timezone.utc)
            return 0

        rows = await run_with_db_retry(
            lambda: self.bot.db.fetch(
                "SELECT id, guild_id, updated_at FROM role_menus "
                "WHERE message_id IS NOT NULL AND updated_at > $1 "
                "ORDER BY updated_at ASC",
                self._last_sync_at,
            ),
            pool=self.bot.db,
            log=logger,
            label="Role menu sync loop query",
            default=None,
        )
        if not rows:
            return 0
        refreshed = 0
        for row in rows:
            ok = False
            try:
                ok = await refresh_menu(self.bot, row["id"], row["guild_id"])
                if ok:
                    refreshed += 1
            except Exception as exc:
                logger.warning(
                    "Failed to auto-refresh role menu %s: %r",
                    row["id"],
                    exc,
                    exc_info=exc,
                )
            if ok and row["updated_at"] > self._last_sync_at:
                self._last_sync_at = row["updated_at"]
            elif not ok and row["updated_at"] > self._last_sync_at:
                # Advance past deleted/inaccessible menu messages so the sync loop
                # does not retry the same dead message every 10 seconds forever.
                self._last_sync_at = row["updated_at"]
        return refreshed

    @tasks.loop(seconds=10)
    async def _sync_updated_menus(self) -> None:
        try:
            await self.sync_updated_menus_once()
        except TRANSIENT_DB_ERRORS as exc:
            log_db_error(logger, "Role menu sync loop error", exc)
        except Exception as exc:
            logger.warning("Role menu sync loop error: %r", exc, exc_info=exc)

    @_sync_updated_menus.before_loop
    async def _before_sync_updated_menus(self) -> None:
        await self.bot.wait_until_ready()


class TicketInteractions(Cog):
    """Reattach persistent ticket button views after a restart."""

    def __init__(self, bot: Lucent):
        self.bot = bot

    async def register_persistent_views(self) -> None:
        self.bot.add_view(TicketView(self.bot))
        # TicketSettings resolves the target thread from interaction.channel_id,
        # so a single persistent registration handles all open ticket threads.
        self.bot.add_view(TicketSettings(0, self.bot))
        if not self.bot.db:
            return

        try:
            panels = await run_with_db_retry(
                lambda: self.bot.db.fetch(
                    "SELECT message_id, button_label, button_emoji FROM ticket_panels "
                    "WHERE enabled=TRUE AND message_id IS NOT NULL"
                ),
                pool=self.bot.db,
                log=logger,
                label="Ticket panel startup registration",
                default=[],
            )
            for panel in panels:
                view = TicketView(
                    self.bot,
                    panel["button_label"] or "Open Ticket",
                    panel["button_emoji"] or "\N{ADMISSION TICKETS}",
                )
                self.bot.add_view(view, message_id=panel["message_id"])
        except Exception as exc:
            logger.warning(
                "Failed to restore ticket views: %r",
                exc,
                exc_info=exc,
            )

    async def cog_load(self) -> None:
        await self.register_persistent_views()


async def setup(bot: Lucent) -> None:
    await bot.add_cog(RoleMenuEvents(bot))
    await bot.add_cog(TicketInteractions(bot))
