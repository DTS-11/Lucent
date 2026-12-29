"""Bot bootstrap and shared application state.

Defines :class:`Lucent`, its intents/session setup, extension lists, database
lifecycle, and command error handling. Structural concerns such as logging and
entitlements live in dedicated modules.
"""

from __future__ import annotations

import asyncio
import datetime
import os
import random
from typing import Any

import aiohttp
import discord
from discord.ext import commands
from discord.ext.commands import CommandError, Context

from core.database import (
    TRANSIENT_DB_ERRORS,
    connect_db_with_retry,
    create_db_pool,
    log_db_error,
    run_migrations,
)
from core.entitlements import EntitlementService, Tier
from core.logging import get_logger
from core.startup import print_startup_summary
from utils.config import REPO_LINK
from utils.container import (
    container_view,
    golden_view,
    orange_view,
    red_view,
)

logger = get_logger("bot")

__all__ = ["Lucent", "Tier", "INITIAL_EXTENSIONS", "SUB_EXTENSIONS"]

INITIAL_EXTENSIONS = [
    "cogs.dev",
    "cogs.mod",
    "cogs.role_menus",
    "cogs.safety",
    "cogs.help",
    "cogs.setup",
    "cogs.tags",
    "cogs.templates",
    "cogs.tickets",
    "cogs.utility",
    "cogs.workflows",
]


SUB_EXTENSIONS = [
    "cogs_hidden.events",
    "cogs_hidden.guild_logs",
    "cogs_hidden.interactions",
    "cogs_hidden.safety_hooks",
    "cogs_hidden.workflow_runner",
]

description = f"""
Your server, on autopilot.

Automate the boring parts of Discord with custom rules, welcome flows, and
built-in anti-alt & automod protection. Fast, reliable, and zero bloat.

Source: [GitHub]({REPO_LINK})
"""


class Lucent(commands.Bot):
    db: Any = None
    session: Any = None
    entitlements: EntitlementService  # type: ignore[assignment]  # pyright: ignore[reportIncompatibleMethodOverride]

    def __init__(self):
        # Voice-state logging does not need PyNaCl or davey.
        discord.VoiceClient.warn_nacl = False
        discord.VoiceClient.warn_dave = False

        allowed_mentions = discord.AllowedMentions(
            roles=False, everyone=False, users=True, replied_user=True
        )
        intents = discord.Intents(
            guilds=True,
            invites=True,
            members=True,
            messages=True,
            message_content=True,
            reactions=True,
            moderation=True,
            integrations=True,
            voice_states=True,
            auto_moderation=True,
            emojis_and_stickers=True,
        )

        super().__init__(
            command_prefix=commands.when_mentioned,
            description=description,
            intents=intents,
            allowed_mentions=allowed_mentions,
            case_insensitive=True,
            status=discord.Status.online,
            activity=discord.CustomActivity(name="🔗 lucentbot.app"),
        )

        self._BotBase__cogs = commands.core._CaseInsensitiveDict()
        self.yes = "<:yes:1268859625105784865>"
        self.no = "<:no:1268859614129295514>"
        self.color = 0x456DD4
        self.logging_webhooks: dict[int, discord.Webhook] = {}

        self.can_read_message_content = intents.message_content
        self._extensions_loaded = 0
        self._extensions_total = 0
        self._extensions_failed = 0
        self._startup_summary_shown = False
        self._db_reconnect_task: asyncio.Task[Any] | None = None
        self.tree.on_error = self.on_app_command_error

    async def sync_commands(self) -> bool:
        """Sync the tree, scoped to DEV_GUILD_ID when set to avoid dev global syncs."""
        if os.getenv("SYNC_COMMANDS", "1") == "0":
            logger.info("Command sync skipped (SYNC_COMMANDS=0).")
            return True

        raw_guild_id = os.getenv("DEV_GUILD_ID")
        guild = (
            discord.Object(id=int(raw_guild_id))
            if raw_guild_id and raw_guild_id.isdigit()
            else None
        )
        try:
            # Global sync replaces the global command registry and prunes stale
            # app commands. A development guild sync alone leaves old globals
            # visible in Discord's picker indefinitely.
            await self.tree.sync()
            if guild is not None:
                self.tree.copy_global_to(guild=guild)
                await self.tree.sync(guild=guild)
        except discord.DiscordException as exc:
            logger.warning("Slash command sync failed: %s", exc)
            return False
        return True

    async def on_ready(self) -> None:
        """Print a compact startup summary the first time the gateway is ready."""

        if self._startup_summary_shown:
            logger.info("Reconnected to Discord as %s", self.user)
            return

        self._startup_summary_shown = True

        shards = getattr(self, "shards", None) or {}
        shards_total = len(shards) if shards else (self.shard_count or 1)
        shards_ready = (
            sum(not shard.is_closed() for shard in shards.values())
            if shards
            else shards_total
        )

        print_startup_summary(
            user=self.user,
            modules_loaded=self._extensions_loaded,
            modules_total=self._extensions_total,
            modules_failed=self._extensions_failed,
            guild_count=len(self.guilds),
            latency_seconds=self.latency,
            database_ready=self.db is not None,
            shards_ready=shards_ready,
            shards_total=shards_total,
        )

    async def on_tree_error(
        self,
        interaction: discord.Interaction,
        error: discord.app_commands.AppCommandError,
    ) -> None:
        """Give clear, ephemeral feedback for failed application commands."""
        if isinstance(error, discord.app_commands.NoPrivateMessage):
            message = "This command can only be used in a server."
        elif isinstance(error, discord.app_commands.MissingPermissions):
            missing = ", ".join(p.replace("_", " ") for p in error.missing_permissions)
            message = f"You need **{missing}** permission to use this command."
        elif isinstance(error, discord.app_commands.BotMissingPermissions):
            missing = ", ".join(p.replace("_", " ") for p in error.missing_permissions)
            message = f"I'm missing the **{missing}** permission to do that."
        elif isinstance(error, discord.app_commands.CommandOnCooldown):
            message = (
                f"That command is on cooldown. Try again in `{error.retry_after:.0f}s`."
            )
        elif isinstance(error, discord.app_commands.CommandInvokeError):
            logger.error(
                "Application command /%s failed",
                interaction.command.name if interaction.command else "unknown",
                exc_info=(
                    type(error.original),
                    error.original,
                    error.original.__traceback__,
                ),
            )
            message = "Something went wrong while running that command."
        elif isinstance(error, commands.CheckFailure):
            message = str(error) or "You cannot use this command here."
        else:
            message = str(error) or "That command could not be completed."

        view = orange_view(description=f"{self.no} {message}")
        try:
            if interaction.response.is_done():
                await interaction.followup.send(view=view)
            else:
                await interaction.response.send_message(view=view)
        except discord.HTTPException:
            pass

    def _attach_db(self, pool: Any) -> None:
        """Attach a newly connected DB pool to the bot and existing services/cogs."""
        self.db = pool
        if getattr(self, "entitlements", None) is not None:
            self.entitlements.pool = pool

        for attr in (
            "_lucent_moderation",
            "_lucent_logs",
            "_lucent_tickets",
            "_lucent_scheduler",
        ):
            service = getattr(self, attr, None)
            if service is not None:
                service.db = pool
                moderation = getattr(service, "moderation", None)
                if moderation is not None:
                    moderation.db = pool

        protection = getattr(self, "_lucent_protection", None)
        if protection is not None:
            protection.db = pool
            protection.entitlements = self.entitlements

        workflow_runner = self.get_cog("WorkflowRunner")
        if workflow_runner is not None:
            repo = getattr(workflow_runner, "repo", None)
            if repo is not None:
                repo.pool = pool
            engine = getattr(workflow_runner, "engine", None)
            if engine is not None and getattr(engine, "repo", None) is not None:
                engine.repo.pool = pool

    async def _reconnect_db_loop(self) -> None:
        """Retry DB connection in the background when startup entered degraded mode."""
        delay = 5.0
        while not self.is_closed() and self.db is None:
            await asyncio.sleep(delay + random.uniform(0.0, 2.0))
            if self.is_closed() or self.db is not None:
                return
            pool: Any = None
            try:
                pool = await create_db_pool()
                await run_migrations(pool)
            except TRANSIENT_DB_ERRORS as exc:
                if pool is not None:
                    try:
                        await pool.close()
                    except Exception:
                        pass
                log_db_error(
                    logger,
                    "Background DB reconnect failed; will retry",
                    exc,
                )
                delay = min(60.0, delay * 1.5)
                continue
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if pool is not None:
                    try:
                        await pool.close()
                    except Exception:
                        pass
                logger.exception("Unexpected error during DB reconnect: %r", exc)
                delay = min(60.0, delay * 1.5)
                continue

            self._attach_db(pool)
            logger.info("Database connection restored; resuming normal DB operations")
            return

    async def setup_hook(self) -> None:
        if not hasattr(self, "uptime"):
            self.uptime = datetime.datetime.now(datetime.timezone.utc)

        self.db = await connect_db_with_retry()
        self.entitlements = EntitlementService(self.db)  # pyright: ignore[reportIncompatibleMethodOverride]

        self.session = aiohttp.ClientSession()

        extensions = list(INITIAL_EXTENSIONS) + list(SUB_EXTENSIONS)
        # jishaku is bundled with Lucent and loaded by default. Set
        # ENABLE_JISHAKU=0 to opt out of the developer tooling.
        if os.getenv("ENABLE_JISHAKU", "1") != "0":
            extensions.append("jishaku")

        success = fail = 0
        for ext in extensions:
            try:
                await self.load_extension(ext)
                success += 1
            except Exception as exc:
                logger.exception("Failed to load extension %s: %s", ext, exc)
                fail += 1

        await self.sync_commands()

        self._extensions_loaded = success
        self._extensions_total = len(extensions)
        self._extensions_failed = fail

        logger.info(
            "Extensions loaded: %s/%s (failed: %s)", success, len(extensions), fail
        )
        if fail:
            logger.warning("Startup completed with %s failed extension(s)", fail)
        if self.db is None and (
            self._db_reconnect_task is None or self._db_reconnect_task.done()
        ):
            self._db_reconnect_task = asyncio.create_task(self._reconnect_db_loop())

    async def close(self) -> None:
        """Unload cogs/loops first, then close HTTP and database pools."""

        if self._db_reconnect_task is not None and not self._db_reconnect_task.done():
            self._db_reconnect_task.cancel()
        self.logging_webhooks.clear()
        await super().close()
        if getattr(self, "session", None) is not None and not self.session.closed:
            await self.session.close()
        if getattr(self, "db", None) is not None:
            await self.db.close()

    async def get_logging_webhook(
        self, channel: discord.TextChannel
    ) -> discord.Webhook | None:
        cached_webhook = self.logging_webhooks.get(channel.id)
        if cached_webhook is not None:
            return cached_webhook

        if self.user is None:
            return None

        webhook_name = f"{self.user.name} Logging"

        try:
            webhooks = await channel.webhooks()
        except discord.Forbidden:
            return None

        for webhook in webhooks:
            if (
                webhook.name == webhook_name
                and webhook.user
                and webhook.user.id == self.user.id
            ):
                self.logging_webhooks[channel.id] = webhook
                return webhook

        try:
            webhook = await channel.create_webhook(name=webhook_name)
        except discord.Forbidden:
            return None

        self.logging_webhooks[channel.id] = webhook
        return webhook

    async def send_log(
        self,
        channel: discord.TextChannel,
        *,
        view: discord.ui.LayoutView | None = None,
        container: discord.ui.Container | None = None,
        content: str | None = None,
    ) -> None:
        if view is None:
            items: list[discord.ui.Item] = []
            if content:
                items.append(discord.ui.TextDisplay(content))
            if container is not None:
                items.append(container)
            view = container_view(*items, timeout=None)

        no_pings = discord.AllowedMentions(
            everyone=False, roles=False, users=False, replied_user=False
        )
        webhook = await self.get_logging_webhook(channel)
        if webhook is None or self.user is None:
            await channel.send(view=view, allowed_mentions=no_pings)
            return

        try:
            await webhook.send(
                view=view,
                username=f"{self.user.name} Logging",
                avatar_url=self.user.display_avatar.url,
                allowed_mentions=no_pings,
                wait=False,
            )
        except (discord.Forbidden, discord.HTTPException):
            self.logging_webhooks.pop(channel.id, None)
            await channel.send(view=view, allowed_mentions=no_pings)

    async def on_command_error(self, ctx: Context, error: CommandError) -> None:
        if isinstance(error, commands.CommandNotFound):
            invoked = getattr(ctx, "invoked_with", "") or "command"
            await ctx.send(
                view=red_view(
                    description=(
                        f"{self.no} Unknown command `{invoked}`. "
                        "Use `@Lucent help` to see what I can do."
                    )
                ),
                delete_after=10,
            )

        elif isinstance(error, commands.NotOwner):
            pass

        elif isinstance(error, commands.NoPrivateMessage):
            try:
                await ctx.author.send(
                    view=red_view(
                        description=f"{self.no} This command cannot be used in direct messages."
                    )
                )
            except discord.HTTPException:
                pass

        elif isinstance(error, commands.DisabledCommand):
            await ctx.send(
                view=orange_view(
                    description=f"{self.no} This command is currently disabled."
                )
            )

        elif isinstance(error, commands.BotMissingPermissions):
            if (
                error.missing_permissions[0] == "send_messages"
                and ctx.interaction is None
            ):
                try:
                    return await ctx.message.add_reaction(self.no)
                except discord.HTTPException:
                    return None

            perm_name = " ".join(error.missing_permissions[0].split("_")).title()
            await ctx.send(
                view=red_view(
                    description=f"{self.no} I'm missing the **{perm_name}** permission to do that."
                )
            )

        elif isinstance(error, commands.MissingPermissions):
            perm_name = " ".join(error.missing_permissions[0].split("_")).title()
            await ctx.send(
                view=red_view(
                    description=f"{self.no} You need the **{perm_name}** permission to use this command."
                )
            )

        elif isinstance(error, commands.MaxConcurrencyReached):
            await ctx.send(
                view=orange_view(
                    description=f"{self.no} This command is already running. You can only have `{error.number}` instance(s) active at once."
                )
            )

        elif isinstance(
            error, (commands.ArgumentParsingError, commands.UserInputError)
        ):
            await ctx.send(view=red_view(description=f"{self.no} {error}"))

        elif isinstance(error, commands.CommandInvokeError):
            original = error.original
            if isinstance(original, discord.Forbidden):
                await ctx.send(
                    view=red_view(
                        description=f"{self.no} I don't have permission to complete that action."
                    )
                )
                return
            if not isinstance(original, discord.HTTPException):
                logger.error(
                    "Prefix command %s failed",
                    ctx.command.qualified_name if ctx.command else "unknown",
                    exc_info=(
                        type(original),
                        original,
                        original.__traceback__,
                    ),
                )
            await ctx.send(
                view=red_view(
                    description=f"{self.no} Something went wrong running that command. Please try again."
                )
            )

        elif isinstance(error, commands.MissingRequiredArgument):
            if ctx.command is not None:
                view = orange_view(
                    title=f"{self.no} Missing Argument — {ctx.command.name}",
                    description=(
                        f"```\n{ctx.command.name} {ctx.command.signature}\n```\n"
                        + (ctx.command.help or "No description available.")
                        + "\n\n```\n<> Required  |  [] Optional\n```"
                    ),
                )

                ctx.command.reset_cooldown(ctx)
                await ctx.send(view=view)

        elif isinstance(error, commands.CommandOnCooldown):
            await ctx.send(
                view=orange_view(
                    description=f"{self.no} This command is on cooldown. Try again in `{error.retry_after:.0f}s`."
                ),
                delete_after=5,
            )

        elif isinstance(error, commands.CheckFailure):
            from utils.custom_checks import PremiumCheck

            if isinstance(error, PremiumCheck):
                await ctx.send(
                    view=golden_view(
                        "Premium Required",
                        str(error),
                        timestamp=True,
                        thumbnail_url="https://cdn3.emoji.gg/emojis/321814-cool-diamond.png",
                    )
                )

    async def on_app_command_error(
        self,
        interaction: discord.Interaction,
        error: discord.app_commands.AppCommandError,
    ) -> None:
        from utils.custom_checks import PremiumCheck

        view: discord.ui.LayoutView
        if isinstance(error, discord.app_commands.MissingPermissions):
            perm_name = " ".join(error.missing_permissions[0].split("_")).title()
            view = red_view(
                description=f"{self.no} You need the **{perm_name}** permission to use this command."
            )
        elif isinstance(error, discord.app_commands.BotMissingPermissions):
            perm_name = " ".join(error.missing_permissions[0].split("_")).title()
            view = red_view(
                description=f"{self.no} I'm missing the **{perm_name}** permission to do that."
            )
        elif isinstance(error, discord.app_commands.CommandOnCooldown):
            view = orange_view(
                description=f"{self.no} This command is on cooldown. Try again in `{error.retry_after:.0f}s`."
            )
        elif isinstance(error, PremiumCheck):
            view = golden_view(
                "Premium Required",
                str(error),
                timestamp=True,
                thumbnail_url="https://cdn3.emoji.gg/emojis/321814-cool-diamond.png",
            )
        elif isinstance(error, discord.app_commands.CheckFailure):
            view = red_view(description=f"{self.no} {error}")
        else:
            original = getattr(error, "original", error)
            if isinstance(original, discord.Forbidden):
                view = red_view(
                    description=f"{self.no} I don't have permission to complete that action."
                )
            else:
                logger.error(
                    "Slash command %s failed",
                    interaction.command.qualified_name
                    if interaction.command
                    else "unknown",
                    exc_info=(type(original), original, original.__traceback__),
                )
                view = red_view(
                    description=f"{self.no} Something went wrong running that command. Please try again."
                )

        try:
            if interaction.response.is_done():
                await interaction.followup.send(view=view, ephemeral=True)
            else:
                await interaction.response.send_message(view=view, ephemeral=True)
        except discord.HTTPException:
            pass
