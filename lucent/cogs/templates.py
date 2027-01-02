"""Embed template commands.

Contains the ``@Lucent template`` command group for creating, editing, previewing,
listing, and linking reusable embed templates.
"""

from __future__ import annotations

import json
from typing import Optional

from discord import ui
from discord.ext import commands
from discord.ext.commands import Context

from core.bot import Lucent
from core.cog import Cog
from core.entitlements import Limit, Tier, limit_for_tier, quota_message
from utils.config import UPGRADE_URL
from utils.container import (
    build_render_vars,
    container_from_data,
    container_view,
    green_view,
    normal_view,
    orange_view,
    red_view,
)


def _strip_codeblock(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.lstrip("`")
        if text.startswith("json"):
            text = text[4:]
        text = text.rstrip("`").strip()
    return text


class Templates(Cog, emoji=1497265635183431770):
    """Embed templates — store reusable rich embeds and link them to any module."""

    def __init__(self, bot: Lucent):
        self.bot = bot

    @commands.hybrid_group(name="template", fallback="list", with_app_command=False)
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def template(self, ctx: Context):
        """List all embed templates for this server."""
        if not ctx.guild or not self.bot.db:
            return

        rows = await self.bot.db.fetch(
            "SELECT id, name, created_at FROM embed_templates WHERE guild_id=$1 ORDER BY id",
            ctx.guild.id,
        )

        if not rows:
            return await ctx.send(
                view=orange_view(
                    description=(
                        f"{self.bot.no} No embed templates yet.\n\n"
                        f"**Create one:**\n"
                        f'`@Lucent template create "My Template" {{"title":"Hello","description":"World","color":5793266}}`\n\n'
                        f"**Supported fields:** `title` `description` `color` (int or `#hex`) "
                        f"`url` `footer` `author` `image` `thumbnail` `fields`\n\n"
                        f"**Template variables:** `{{user}}` `{{user.mention}}` `{{user.name}}` `{{user.id}}` `{{server.name}}` `{{server.id}}` `{{guild}}` `{{guild.name}}` `{{guild.id}}` `{{channel.name}}` `{{channel.mention}}`\n\n"
                        f"**Link to a module:**\n"
                        f"`@Lucent template link rolemenu <menu_id> <template_id>`\n"
                        f"`@Lucent template link ticket <panel_id> <template_id>`"
                    )
                )
            )

        lines = [
            f"`#{r['id']}` **{r['name']}** — <t:{int(r['created_at'].timestamp())}:R>"
            for r in rows
        ]
        view = normal_view(
            title="📋  Embed Templates",
            description=(
                f"**{len(rows)}** template(s)\n\n"
                + "\n".join(lines)
                + f"\n\nUse `@Lucent template preview <id>` to preview."
            ),
        )
        await ctx.send(view=view)

    @template.command(name="create")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def template_create(self, ctx: Context, name: str, *, json_data: str):
        """Create an embed template from JSON. Wrap multi-word names in quotes.

        Example:
        template create "Welcome" {"title":"Hi {user}!","description":"Welcome to {guild}!","color":5793266}
        """
        if not ctx.guild or not self.bot.db:
            return

        name = name.strip()
        if not 1 <= len(name) <= 100:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Template name must be between 1 and 100 characters."
                )
            )
        json_data = _strip_codeblock(json_data)
        try:
            data = json.loads(json_data)
        except (json.JSONDecodeError, RecursionError) as e:
            return await ctx.send(
                view=red_view(description=f"{self.bot.no} Invalid JSON: `{e}`")
            )
        if not isinstance(data, dict):
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Template data must be a JSON object `{{}}`."
                )
            )
        service = getattr(self.bot, "entitlements", None)
        tier = (
            await service.tier_for(ctx.guild.id) if service is not None else Tier.FREE
        )
        if tier < Tier.PLUS:
            data.pop("thumbnail", None)
            data.pop("image", None)
        try:
            container_from_data(data)
        except Exception as e:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Couldn't build container from that data: `{e}`"
                )
            )

        limit = limit_for_tier(Limit.TEMPLATES_MAX, tier)
        try:
            if hasattr(self.bot.db, "acquire"):
                async with self.bot.db.acquire() as conn:
                    async with conn.transaction():
                        await conn.execute(
                            "SELECT pg_advisory_xact_lock($1)", ctx.guild.id
                        )
                        used = int(
                            await conn.fetchval(
                                "SELECT COUNT(*) FROM embed_templates WHERE guild_id=$1",
                                ctx.guild.id,
                            )
                            or 0
                        )
                        if limit is not None and used >= limit:
                            return await ctx.send(
                                view=orange_view(
                                    description=(
                                        f"{self.bot.no} {quota_message(Limit.TEMPLATES_MAX, tier, used=used)}\n"
                                        f"[Compare plans]({UPGRADE_URL})."
                                    )
                                )
                            )
                        row = await conn.fetchrow(
                            "INSERT INTO embed_templates (guild_id, name, data, created_by) "
                            "VALUES ($1,$2,$3::jsonb,$4) RETURNING id",
                            ctx.guild.id,
                            name,
                            json.dumps(data),
                            ctx.author.id,
                        )
            else:
                row = await self.bot.db.fetchrow(
                    "INSERT INTO embed_templates (guild_id, name, data, created_by) "
                    "VALUES ($1,$2,$3::jsonb,$4) RETURNING id",
                    ctx.guild.id,
                    name,
                    json.dumps(data),
                    ctx.author.id,
                )
        except Exception as e:
            if type(e).__name__ == "UniqueViolationError" or getattr(
                e, "sqlstate", None
            ) == "23505":
                return await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} A template named **{name}** already exists."
                    )
                )
            raise
        await ctx.send(
            view=green_view(
                description=(
                    f"{self.bot.yes} Template `#{row['id']}` **{name}** created!\n\n"
                    f"Preview: `@Lucent template preview {row['id']}`\n"
                    f"Link it: `@Lucent template link <module> ... {row['id']}`"
                )
            )
        )

    @template.command(name="edit")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def template_edit(self, ctx: Context, template_id: int, *, json_data: str):
        """Replace a template's data with new JSON."""
        if not ctx.guild or not self.bot.db:
            return

        json_data = _strip_codeblock(json_data)
        try:
            data = json.loads(json_data)
        except (json.JSONDecodeError, RecursionError) as e:
            return await ctx.send(
                view=red_view(description=f"{self.bot.no} Invalid JSON: `{e}`")
            )
        if not isinstance(data, dict):
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Template data must be a JSON object `{{}}`."
                )
            )
        service = getattr(self.bot, "entitlements", None)
        tier = (
            await service.tier_for(ctx.guild.id) if service is not None else Tier.FREE
        )
        if tier < Tier.PLUS:
            data.pop("thumbnail", None)
            data.pop("image", None)
        try:
            container_from_data(data)
        except Exception as e:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Couldn't build container from that data: `{e}`"
                )
            )

        result = await self.bot.db.execute(
            "UPDATE embed_templates SET data=$1::jsonb, updated_at=NOW() "
            "WHERE id=$2 AND guild_id=$3",
            json.dumps(data),
            template_id,
            ctx.guild.id,
        )
        if result == "UPDATE 0":
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Template `#{template_id}` not found."
                )
            )
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Template `#{template_id}` updated. Linked modules will use the new template immediately."
            )
        )

    @template.command(name="delete")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def template_delete(self, ctx: Context, template_id: int):
        """Delete a template. All linked modules fall back to their default embed automatically."""
        if not ctx.guild or not self.bot.db:
            return

        row = await self.bot.db.fetchrow(
            "DELETE FROM embed_templates WHERE id=$1 AND guild_id=$2 RETURNING name",
            template_id,
            ctx.guild.id,
        )
        if not row:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Template `#{template_id}` not found."
                )
            )
        await ctx.send(
            view=green_view(
                description=(
                    f"{self.bot.yes} Template `#{template_id}` (**{row['name']}**) deleted.\n"
                    f"Linked modules will fall back to their default containers."
                )
            )
        )

    @template.command(name="preview")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def template_preview(self, ctx: Context, template_id: int):
        """Preview a template container with sample variable values."""
        if not ctx.guild or not self.bot.db:
            return

        row = await self.bot.db.fetchrow(
            "SELECT name, data FROM embed_templates WHERE id=$1 AND guild_id=$2",
            template_id,
            ctx.guild.id,
        )
        if not row or not row["data"]:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Template `#{template_id}` not found."
                )
            )

        preview_vars = build_render_vars(
            guild=ctx.guild, user=ctx.author, channel=ctx.channel
        )
        raw_data = row["data"]
        for _ in range(2):
            if isinstance(raw_data, (str, bytes, bytearray)):
                try:
                    raw_data = json.loads(raw_data)
                except (TypeError, ValueError):
                    raw_data = None
                    break
        if not isinstance(raw_data, dict):
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Template `#{template_id}` contains invalid data."
                )
            )
        try:
            container = container_from_data(raw_data, render_vars=preview_vars)
        except Exception as e:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Failed to render template: `{e}`"
                )
            )

        await ctx.send(
            view=container_view(
                ui.TextDisplay(
                    f"Preview of template `#{template_id}` **{row['name']}** (vars filled with your info):"
                ),
                container,
            )
        )

    @template.group(name="link", fallback="list")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def template_link(self, ctx: Context):
        """Link a template to a module. Run a subcommand for the target module."""
        await ctx.send(
            view=normal_view(
                title="📋  Template Linking",
                description=(
                    f"`@Lucent template link rolemenu <menu_id> [template_id]`\n"
                    f"`@Lucent template link ticket <panel_id> [template_id]`\n\n"
                    f"Omit `template_id` to unlink."
                ),
            )
        )

    async def _validate_template(self, ctx: Context, template_id: int) -> bool:
        """Returns True if template_id belongs to this guild."""
        if not self.bot.db or not ctx.guild:
            return False
        exists = await self.bot.db.fetchval(
            "SELECT 1 FROM embed_templates WHERE id=$1 AND guild_id=$2",
            template_id,
            ctx.guild.id,
        )
        if not exists:
            await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Template `#{template_id}` not found."
                )
            )
        return bool(exists)

    @template_link.command(name="rolemenu")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def link_rolemenu(
        self, ctx: Context, menu_id: int, template_id: Optional[int] = None
    ):
        """Link (or unlink) an embed template to a role menu panel."""
        if not ctx.guild or not self.bot.db:
            return
        if template_id and not await self._validate_template(ctx, template_id):
            return

        result = await self.bot.db.execute(
            "UPDATE role_menus SET template_id=$1 WHERE id=$2 AND guild_id=$3",
            template_id,
            menu_id,
            ctx.guild.id,
        )
        if result == "UPDATE 0":
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Role menu `#{menu_id}` not found."
                )
            )
        from utils.ui import refresh_menu

        await refresh_menu(self.bot, menu_id, ctx.guild.id)
        verb = (
            f"linked template `#{template_id}`" if template_id else "unlinked template"
        )
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Role menu `#{menu_id}` {verb}. Panel refreshed."
            )
        )

    @template_link.command(name="ticket")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def link_ticket(
        self, ctx: Context, panel_id: int, template_id: Optional[int] = None
    ):
        """Link (or unlink) an embed template to a ticket panel (shown when a ticket opens)."""
        if not ctx.guild or not self.bot.db:
            return
        if template_id and not await self._validate_template(ctx, template_id):
            return

        result = await self.bot.db.execute(
            "UPDATE ticket_panels SET template_id=$1 WHERE id=$2 AND guild_id=$3",
            template_id,
            panel_id,
            ctx.guild.id,
        )
        if result == "UPDATE 0":
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Ticket panel `#{panel_id}` not found."
                )
            )
        verb = (
            f"linked template `#{template_id}`" if template_id else "unlinked template"
        )
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Ticket panel `#{panel_id}` {verb}."
            )
        )


async def setup(bot: Lucent) -> None:
    await bot.add_cog(Templates(bot))
