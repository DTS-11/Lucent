"""Core guild and mention event listeners.

This internal cog owns no commands. It handles bot mentions, optional global
event logging, and cache cleanup when the bot leaves a guild.
"""

from __future__ import annotations

import inspect

import discord

from core.bot import Lucent
from core.cog import Cog
from services import get_logs, get_protection
from utils.config import LOGS_CHANNEL
from utils.container import green_container, normal_view, red_container


class Events(Cog):
    """Events cog"""

    def __init__(self, bot: Lucent):
        self.bot: Lucent = bot

    async def _get_bot_logs_channel(self) -> discord.TextChannel | None:
        """Resolve the optional deployment-wide log channel, if configured."""

        if not LOGS_CHANNEL:
            return None
        channel = self.bot.get_channel(LOGS_CHANNEL)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(LOGS_CHANNEL)
            except (discord.Forbidden, discord.HTTPException, discord.NotFound):
                return None
        return channel if isinstance(channel, discord.TextChannel) else None

    async def _send_bot_logs_container(self, container: discord.ui.Container) -> None:
        channel = await self._get_bot_logs_channel()
        if channel is not None:
            await self.bot.send_log(channel, container=container)

    @Cog.listener()
    async def on_message(self, msg: discord.Message) -> None:
        if self.bot.user is None or msg.author.bot or msg.author == self.bot.user:
            return

        bot_id = self.bot.user.id
        if msg.content not in {f"<@{bot_id}>", f"<@!{bot_id}>"}:
            return

        try:
            await msg.channel.send(
                view=normal_view(
                    title="Hello! <a:wave_animated:783393435242463324>",
                    description=(
                        f"I'm {self.bot.user.name} — your server, on autopilot. "
                        "Automate the boring parts of Discord with custom rules, welcome "
                        "flows, and built-in anti-alt & automod protection. Fast, reliable, "
                        "and zero bloat. Use `/help` to get started, or mention me for text commands."
                    ),
                )
            )
        except discord.HTTPException:
            pass

    @Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        fields: list[tuple[str, str]] = [
            ("Guild Name", guild.name),
            ("Members", str(guild.member_count or len(guild.members))),
        ]
        if guild.owner:
            fields.append(("Owner", f"{guild.owner} ({guild.owner.id})"))
        c = green_container(
            title="Guild Joined",
            header=f"-# {guild.name}",
            fields=fields,
            thumbnail_url=guild.icon.url if guild.icon else None,
            timestamp=True,
        )
        await self._send_bot_logs_container(c)

    @Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        # Service caches are guild-scoped; drop them as soon as the bot leaves.
        entitlements = getattr(self.bot, "entitlements", None)
        if entitlements is not None:
            entitlements.invalidate(guild.id)
        get_protection(self.bot).invalidate(guild.id)
        get_logs(self.bot).invalidate(guild.id)
        webhooks = getattr(self.bot, "logging_webhooks", None)
        if isinstance(webhooks, dict):
            for ch in getattr(guild, "channels", ()):
                webhooks.pop(ch.id, None)

        for cog_name in (
            "AntiAlts",
            "AntiAltsConfig",
            "WorkflowRunner",
            "AutoModeration",
            "AutoModConfig",
            "GuildLogs",
            "Mod",
        ):
            cog = self.bot.get_cog(cog_name)
            if cog is None:
                continue
            for attr in (
                "clear_config_cache",
                "clear_cache",
                "clear_log_config_cache",
                "invalidate",
            ):
                clear_cache = getattr(cog, attr, None)
                if callable(clear_cache):
                    try:
                        result = clear_cache(guild.id)
                        if inspect.isawaitable(result):
                            await result
                    except TypeError:
                        clear_cache()

        fields: list[tuple[str, str]] = [
            ("Guild Name", guild.name),
            ("Members", str(guild.member_count or len(guild.members))),
        ]
        if guild.owner:
            fields.append(("Owner", f"{guild.owner} ({guild.owner.id})"))
        fields.append(("Leave Type", "Removed / left"))
        c = red_container(
            title="Guild Left",
            header=f"-# {guild.name}",
            fields=fields,
            thumbnail_url=guild.icon.url if guild.icon else None,
            timestamp=True,
        )
        await self._send_bot_logs_container(c)


async def setup(bot: Lucent) -> None:
    await bot.add_cog(Events(bot))
