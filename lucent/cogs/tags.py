"""Tag commands.

Provides creation, lookup, editing, deletion, and listing of reusable guild tags,
with per-tier tag limits.
"""

from __future__ import annotations

from typing import Optional

import discord
from discord.ext import commands
from discord.ext.commands import Context

from core.bot import Lucent
from core.cog import Cog
from core.entitlements import Limit, Tier, limit_for_tier, quota_message
from utils.config import UPGRADE_URL
from utils.container import (
    build_render_vars,
    container_view,
    green_view,
    make_container,
    normal_view,
    orange_view,
    red_view,
    sub_vars,
)
from utils.ui import Paginator

# Backwards-compatible view of the central quota table; do not hardcode values.
TAG_LIMITS = {tier: limit_for_tier(Limit.TAGS_MAX, tier) or 0 for tier in Tier}


def _rowcount(status: str) -> int:
    """Return the affected-row count from an asyncpg command tag."""
    try:
        return int(status.rsplit(" ", 1)[-1])
    except (AttributeError, ValueError):
        return 0


class Tags(Cog, emoji=1268850578415681546):
    """Organize and streamline your server's content."""

    def __init__(self, bot: Lucent):
        self.bot: Lucent = bot

    @staticmethod
    def _chunk_text(content: str, limit: int) -> list[str]:
        chunks = []
        remaining = content

        while remaining:
            if len(remaining) <= limit:
                chunks.append(remaining)
                break

            split_at = remaining.rfind("\n", 0, limit)
            if split_at <= 0:
                split_at = limit

            chunks.append(remaining[:split_at])
            remaining = remaining[split_at:].lstrip("\n")

        return chunks or [""]

    async def _fetch_tag_content(
        self, ctx: Context, tag_name: str, full_info: bool = False
    ):
        """Fetch and display tag content. If full_info=True, show creator and timestamp."""
        if self.bot.db and ctx.guild is not None:
            data = await self.bot.db.fetchrow(
                "SELECT tag_name, content, creator, uses FROM tags WHERE guild_id=$1 AND tag_name=$2",
                ctx.guild.id,
                tag_name,
            )

            if not data:
                await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} Tag `{tag_name}` not found."
                    )
                )
                return

            raw_content = data["content"]
            render_vars = build_render_vars(
                guild=ctx.guild, user=ctx.author, channel=ctx.channel
            )
            content = sub_vars(raw_content, render_vars) or ""

            if full_info:
                creator = self.bot.get_user(data["creator"])
                if data["creator"] is not None and creator is None:
                    try:
                        creator = await self.bot.fetch_user(data["creator"])
                    except discord.HTTPException:
                        creator = None

                content_chunks = self._chunk_text(content, 3500)
                containers = []

                for index, chunk in enumerate(content_chunks):
                    fields: list[tuple[str, str]] | None = None
                    header: str | None = None
                    if index == 0:
                        header = f"-# {ctx.author.display_name}"
                        if data["creator"] is None:
                            owner_value = "Unknown"
                        else:
                            owner_value = f"<@{data['creator']}>"
                            if creator is not None:
                                owner_value += f" `[{creator}]`"
                        fields = [
                            ("Owner", owner_value),
                            ("Uses", str(data["uses"])),
                        ]

                    containers.append(
                        make_container(
                            title=tag_name if index == 0 else f"{tag_name} (cont.)",
                            description=chunk,
                            fields=fields,
                            header=header,
                            timestamp=index == 0,
                        )
                    )

                if len(containers) == 1:
                    await ctx.send(view=container_view(containers[0]))
                else:
                    paginator = Paginator(ctx, containers)
                    await ctx.send(view=paginator)
            else:
                await self.bot.db.execute(
                    "UPDATE tags SET uses = uses + 1 WHERE guild_id=$1 AND tag_name=$2",
                    ctx.guild.id,
                    tag_name,
                )
                for chunk in self._chunk_text(content, 3800):
                    await ctx.send(view=normal_view(description=chunk))

    @commands.hybrid_group(fallback="get", with_app_command=False)
    @commands.guild_only()
    async def tag(self, ctx: Context, *, tag_name: Optional[str] = None):
        """Tag commands. Pass a tag name to fetch its content."""

        if ctx.invoked_subcommand is not None:
            return
        if tag_name is None:
            await ctx.send(
                view=orange_view(
                    description=f"{self.bot.no} Provide a tag name, or use `@Lucent help tag` to see all tag commands."
                )
            )
        else:
            await self._fetch_tag_content(ctx, tag_name)

    @tag.command(name="create")
    @commands.guild_only()
    @commands.cooldown(1, 5, commands.BucketType.user)
    @commands.has_permissions(manage_messages=True)
    async def tag_create(self, ctx: Context, name: str, *, content: str):
        """
        Creates a new tag.
        Put quotes around the name if you want it to have multiple words.
        """

        if self.bot.db and ctx.guild is not None:
            if len(name) > 50:
                return await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} Tag name length cannot exceed 50 characters!"
                    )
                )
            if not content.strip() or len(content) > 2000:
                return await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} Tag content must be between 1 and 2000 characters."
                    )
                )

            service = getattr(self.bot, "entitlements", None)
            tier = (
                await service.tier_for(ctx.guild.id)
                if service is not None
                else Tier.FREE
            )

            limit = limit_for_tier(Limit.TAGS_MAX, tier) or 0
            async with self.bot.db.acquire() as connection:
                async with connection.transaction():
                    await connection.execute(
                        "SELECT pg_advisory_xact_lock($1)", ctx.guild.id
                    )
                    current_tags = int(
                        await connection.fetchval(
                            "SELECT COUNT(*) FROM tags WHERE guild_id=$1", ctx.guild.id
                        )
                        or 0
                    )
                    if current_tags >= limit:
                        created = None
                        outcome = "limit"
                    else:
                        created = await connection.fetchval(
                            "INSERT INTO tags (guild_id, tag_name, content, creator) VALUES ($1,$2,$3,$4) ON CONFLICT DO NOTHING RETURNING tag_name",
                            ctx.guild.id,
                            name,
                            content,
                            ctx.author.id,
                        )
                        outcome = "created" if created else "duplicate"
            if outcome == "limit":
                return await ctx.send(
                    view=red_view(
                        description=(
                            f"{self.bot.no} {quota_message(Limit.TAGS_MAX, tier, used=current_tags)}\n"
                            f"[Compare plans and upgrade]({UPGRADE_URL})."
                        )
                    )
                )
            if created:
                await ctx.send(
                    view=green_view(
                        description=f"{self.bot.yes} Tag created successfully!"
                    )
                )
            else:
                await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} Tag with this name already exists!"
                    )
                )

    @tag.command(name="delete")
    @commands.guild_only()
    @commands.cooldown(1, 5, commands.BucketType.user)
    @commands.has_permissions(manage_messages=True)
    async def tag_delete(self, ctx: Context, tag: str):
        """Delete an existing tag."""

        if self.bot.db and ctx.guild is not None:
            deleted = await self.bot.db.execute(
                "DELETE FROM tags WHERE guild_id=$1 AND tag_name=$2",
                ctx.guild.id,
                tag,
            )

            if _rowcount(deleted) == 0:
                await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} Tag with name `{tag}` does not exist."
                    )
                )
            else:
                await ctx.send(
                    view=green_view(description=f"{self.bot.yes} Tag deleted!")
                )

    @tag.command(name="list")
    @commands.guild_only()
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def tag_list(self, ctx: Context):
        """Retrieve all tags"""

        if self.bot.db and ctx.guild is not None:
            data = await self.bot.db.fetch(
                "SELECT tag_name FROM tags WHERE guild_id=$1 ORDER BY tag_name ASC",
                ctx.guild.id,
            )

            if data:
                if len(data) > 10:
                    containers = []
                    chunks = [data[i : i + 10] for i in range(0, len(data), 10)]

                    for chunk in chunks:
                        desc = "\n".join(f"➤ {i[0]}" for i in chunk)
                        containers.append(make_container(description=desc))

                    paginator = Paginator(ctx, containers)
                    await ctx.send(view=paginator)

                else:
                    desc = "\n".join(f"➤ {i[0]}" for i in data)
                    await ctx.send(view=normal_view(description=desc))

            else:
                await ctx.send(
                    view=orange_view(
                        description=f"{self.bot.no} No tags found for this server."
                    )
                )

    @tag.command(name="info")
    @commands.guild_only()
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def tag_info(self, ctx: Context, *, tag: Optional[str] = None):
        """Get info on a particular tag."""

        if tag is None:
            await ctx.send(
                view=orange_view(
                    description=f"{self.bot.no} Provide a tag name, or use `/help tag info` for details."
                )
            )
            return

        await self._fetch_tag_content(ctx, tag, full_info=True)

    @tag.command(name="edit")
    @commands.guild_only()
    @commands.cooldown(1, 5, commands.BucketType.user)
    @commands.has_permissions(manage_messages=True)
    async def tag_edit(self, ctx: Context, tag: str, *, content: str):
        """Edit the content of an existing tag."""

        if self.bot.db and ctx.guild:
            if not content.strip() or len(content) > 2000:
                return await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} Tag content must be between 1 and 2000 characters."
                    )
                )
            updated = await self.bot.db.execute(
                "UPDATE tags SET content=$1, updated_at=NOW() WHERE guild_id=$2 AND tag_name=$3",
                content,
                ctx.guild.id,
                tag,
            )

            if _rowcount(updated) == 0:
                await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} Tag with name `{tag}` does not exist."
                    )
                )
            else:
                await ctx.send(
                    view=green_view(description=f"{self.bot.yes} Tag updated!")
                )


async def setup(bot: Lucent) -> None:
    await bot.add_cog(Tags(bot))
