"""Role menu commands.

Provides mention-prefix commands for creating, configuring, publishing, and
refreshing button/select role menus with tier limits.
"""

from __future__ import annotations

from typing import Optional

import discord
from discord.ext import commands
from discord.ext.commands import Context

from core.bot import Lucent
from core.cog import Cog
from core.entitlements import (
    Feature,
    Limit,
    Tier,
    limit_for_tier,
    plan,
    quota_message,
)
from utils.config import UPGRADE_URL
from utils.container import green_view, normal_view, orange_view, red_view
from utils.custom_checks import premium
from utils.ui import (
    DISCORD_MAX_ITEMS,
    _fetch_items,
    _fetch_menu,
    publish_menu,
    refresh_menu,
)

# Backwards-compatible view of the central quota table; do not hardcode values.
TIER_LIMITS: dict[Tier, int] = {
    tier: limit_for_tier(Limit.ROLEMENUS_MAX, tier) or 0 for tier in Tier
}

VALID_TYPES = {"button", "select"}
_TYPE_ALIASES = {"dropdown": "select"}
VALID_MODES = {"single", "multi"}


def _rowcount(status: str) -> int:
    """Return the affected-row count from an asyncpg command tag."""
    try:
        return int(status.rsplit(" ", 1)[-1])
    except (AttributeError, ValueError):
        return 0


async def _guild_tier(bot: Lucent, guild_id: int) -> Tier:
    service = getattr(bot, "entitlements", None)
    if service is not None:
        return await service.tier_for(guild_id)
    return Tier.FREE


_UPDATE_ITEM_QUERIES: dict[str, str] = {
    "emoji": (
        "UPDATE role_menu_items SET emoji=$1 WHERE menu_id=$2 AND role_id=$3 "
        "AND EXISTS (SELECT 1 FROM role_menus WHERE id=$2 AND guild_id=$4)"
    ),
    "label": (
        "UPDATE role_menu_items SET label=$1 WHERE menu_id=$2 AND role_id=$3 "
        "AND EXISTS (SELECT 1 FROM role_menus WHERE id=$2 AND guild_id=$4)"
    ),
    "description": (
        "UPDATE role_menu_items SET description=$1 WHERE menu_id=$2 AND role_id=$3 "
        "AND EXISTS (SELECT 1 FROM role_menus WHERE id=$2 AND guild_id=$4)"
    ),
}
_UPDATE_MENU_QUERIES: dict[str, str] = {
    "mode": (
        "UPDATE role_menus SET mode=$1, updated_at=NOW() WHERE id=$2 AND guild_id=$3"
    ),
    "title": (
        "UPDATE role_menus SET title=$1, updated_at=NOW() WHERE id=$2 AND guild_id=$3"
    ),
    "description": (
        "UPDATE role_menus SET description=$1, updated_at=NOW() "
        "WHERE id=$2 AND guild_id=$3"
    ),
    "max_selections": (
        "UPDATE role_menus SET max_selections=$1, updated_at=NOW() "
        "WHERE id=$2 AND guild_id=$3"
    ),
    "required_role_id": (
        "UPDATE role_menus SET required_role_id=$1, updated_at=NOW() "
        "WHERE id=$2 AND guild_id=$3"
    ),
}


async def _update_item(
    bot: Lucent, guild_id: int, menu_id: int, role_id: int, field: str, value: object
) -> bool:
    """Update one role-menu item, scoped to the caller's guild."""
    query = _UPDATE_ITEM_QUERIES.get(field)
    if not query or not bot.db:
        return False
    status = await bot.db.execute(query, value, menu_id, role_id, guild_id)
    return _rowcount(status) > 0


async def _update_menu(
    bot: Lucent, guild_id: int, menu_id: int, field: str, value: object
) -> bool:
    """Update one role-menu setting, scoped to the caller's guild."""
    query = _UPDATE_MENU_QUERIES.get(field)
    if not query or not bot.db:
        return False
    status = await bot.db.execute(query, value, menu_id, guild_id)
    return _rowcount(status) > 0


async def _resolve_menu(ctx: Context, menu_id: int) -> Optional[dict]:
    if not ctx.guild or not ctx.bot.db:
        return None
    menu = await _fetch_menu(ctx.bot, menu_id, ctx.guild.id)
    if not menu:
        await ctx.send(
            view=red_view(description=f"{ctx.bot.no} Role menu `#{menu_id}` not found.")
        )
        return None
    return menu


class RoleMenus(Cog, emoji=1268853457855709255):
    """Self-assignable role menus — buttons and selects."""

    def __init__(self, bot: Lucent):
        self.bot = bot

    @commands.hybrid_group(name="rolemenu", fallback="list", with_app_command=False)
    @commands.guild_only()
    @commands.has_permissions(manage_roles=True)
    async def rolemenu(self, ctx: Context):
        """Role menu management."""

        if not ctx.guild or not self.bot.db:
            return

        rows = await self.bot.db.fetch(
            "SELECT id, name, type, mode, enabled, message_id, "
            "(SELECT COUNT(*) FROM role_menu_items WHERE menu_id=role_menus.id) AS item_count "
            "FROM role_menus WHERE guild_id=$1 ORDER BY id",
            ctx.guild.id,
        )
        tier = await _guild_tier(self.bot, ctx.guild.id)
        limit = TIER_LIMITS[tier]

        if not rows:
            return await ctx.send(
                view=orange_view(
                    description=(
                        f"{self.bot.no} No role menus yet.\n\n"
                        f"**Create one:** `@Lucent rolemenu create <name> [button|select]`\n"
                        f'Example: `@Lucent rolemenu create "Game Roles" button`'
                    )
                )
            )

        lines: list[str] = []
        for r in rows:
            status = "✅" if r["enabled"] else "❌"
            posted = "📤" if r["message_id"] else "📝"
            lines.append(
                f"{status} {posted} `#{r['id']}` **{r['name']}** · "
                f"`{r['type']}` / `{r['mode']}` · {r['item_count']} role(s)"
            )

        await ctx.send(
            view=normal_view(
                title="🎭  Role Menus",
                description=(
                    f"**{len(rows)}** / **{limit}** · {plan(tier).name} tier\n"
                    f"📤 posted · 📝 draft\n\n" + "\n".join(lines)
                ),
            )
        )

    @rolemenu.command(name="create")
    @commands.guild_only()
    @commands.has_permissions(manage_roles=True)
    async def rm_create(
        self, ctx: Context, name: str, type_: str = "button", mode: str = "multi"
    ):
        """Create a new role menu. Type: `button` or `select`. Mode: `single` or `multi`."""

        if not ctx.guild or not self.bot.db:
            return

        name = name.strip()
        if not name or len(name) > 100:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Menu name must be between 1 and 100 characters."
                )
            )

        type_ = type_.lower()
        type_ = _TYPE_ALIASES.get(type_, type_)
        mode = mode.lower()
        if type_ not in VALID_TYPES:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Type must be `button` or `select`."
                )
            )
        if mode not in VALID_MODES:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Mode must be `single` or `multi`."
                )
            )

        tier = await _guild_tier(self.bot, ctx.guild.id)
        limit = TIER_LIMITS[tier]
        async with self.bot.db.acquire() as connection:
            async with connection.transaction():
                await connection.execute(
                    "SELECT pg_advisory_xact_lock($1)", ctx.guild.id
                )
                count = int(
                    await connection.fetchval(
                        "SELECT COUNT(*) FROM role_menus WHERE guild_id=$1",
                        ctx.guild.id,
                    )
                    or 0
                )
                if count >= limit:
                    row = None
                else:
                    row = await connection.fetchrow(
                        "INSERT INTO role_menus (guild_id, name, type, mode, created_by) "
                        "VALUES ($1,$2,$3,$4,$5) ON CONFLICT (guild_id,name) DO NOTHING RETURNING id",
                        ctx.guild.id,
                        name,
                        type_,
                        mode,
                        ctx.author.id,
                    )
        if count >= limit:
            return await ctx.send(
                view=red_view(
                    description=(
                        f"{self.bot.no} {quota_message(Limit.ROLEMENUS_MAX, tier, used=count)}\n"
                        f"[Compare plans and upgrade]({UPGRADE_URL})."
                    )
                )
            )
        if row is None:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} A role menu with that name already exists."
                )
            )
        await ctx.send(
            view=green_view(
                description=(
                    f"{self.bot.yes} Created role menu `#{row['id']}` — **{name}**\n"
                    f"Type: `{type_}` · Mode: `{mode}`\n\n"
                    f"Next:\n"
                    f"• `@Lucent rolemenu add {row['id']} @role` — add roles\n"
                    f"• `@Lucent rolemenu post {row['id']} #channel` — post it"
                )
            )
        )

    @rolemenu.command(name="delete")
    @commands.guild_only()
    @commands.has_permissions(manage_roles=True)
    async def rm_delete(self, ctx: Context, menu_id: int):
        """Delete a role menu and unposts its message."""

        if not ctx.guild or not self.bot.db:
            return

        menu = await _resolve_menu(ctx, menu_id)
        if not menu:
            return

        if menu["channel_id"] and menu["message_id"]:
            ch = ctx.guild.get_channel(menu["channel_id"])
            if isinstance(ch, (discord.TextChannel, discord.Thread)):
                try:
                    msg = await ch.fetch_message(menu["message_id"])
                    await msg.delete()
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass

        deleted = await self.bot.db.fetchrow(
            "DELETE FROM role_menus WHERE id=$1 AND guild_id=$2 RETURNING id",
            menu_id,
            ctx.guild.id,
        )
        if deleted is None:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Role menu `#{menu_id}` not found."
                )
            )
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Role menu `#{menu_id}` (`{menu['name']}`) deleted."
            )
        )

    @rolemenu.command(name="toggle")
    @commands.guild_only()
    @commands.has_permissions(manage_roles=True)
    async def rm_toggle(self, ctx: Context, menu_id: int):
        """Toggle a role menu on or off."""

        if not ctx.guild or not self.bot.db:
            return

        menu = await _resolve_menu(ctx, menu_id)
        if not menu:
            return

        row = await self.bot.db.fetchrow(
            "UPDATE role_menus SET enabled=NOT enabled, updated_at=NOW() "
            "WHERE id=$1 AND guild_id=$2 RETURNING enabled",
            menu_id,
            ctx.guild.id,
        )
        if row is None:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Role menu `#{menu_id}` not found."
                )
            )
        await refresh_menu(self.bot, menu_id, ctx.guild.id)
        status = "✅ enabled" if row["enabled"] else "❌ disabled"
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Role menu `#{menu_id}` {status}."
            )
        )

    @rolemenu.command(name="show")
    @commands.guild_only()
    @commands.has_permissions(manage_roles=True)
    async def rm_show(self, ctx: Context, menu_id: int):
        """Show full details of a role menu."""

        if not ctx.guild or not self.bot.db:
            return

        menu = await _resolve_menu(ctx, menu_id)
        if not menu:
            return

        items = await _fetch_items(self.bot, menu_id, ctx.guild.id)

        fields: list[tuple[str, str]] = [
            ("Status", "✅ Enabled" if menu["enabled"] else "❌ Disabled"),
            ("Type", f"`{menu['type']}`"),
            ("Mode", f"`{menu['mode']}`"),
        ]

        if menu["message_id"] and menu["channel_id"]:
            fields.append(
                (
                    "Posted in",
                    f"<#{menu['channel_id']}> ([jump](https://discord.com/channels/"
                    f"{ctx.guild.id}/{menu['channel_id']}/{menu['message_id']}))",
                )
            )
        else:
            fields.append(("Posted in", "Not posted yet"))

        if menu.get("title"):
            fields.append(("Container title", menu["title"]))
        if menu.get("description"):
            fields.append(("Container description", menu["description"][:200]))
        if menu.get("max_selections"):
            fields.append(("Max selections", str(menu["max_selections"])))
        if menu.get("required_role_id"):
            fields.append(("Required role", f"<@&{menu['required_role_id']}>"))

        if items:
            item_lines = [
                f"• {(it.get('emoji') or '')} <@&{it['role_id']}> "
                f"— `{it.get('label') or '(default)'}`"
                for it in items
            ]
            fields.append((f"Roles ({len(items)})", "\n".join(item_lines)[:1024]))
        else:
            fields.append(("Roles", "None yet"))

        await ctx.send(
            view=normal_view(
                title=f"🎭  Role Menu: {menu['name']}",
                fields=fields,
            )
        )

    @rolemenu.command(name="add")
    @commands.guild_only()
    @commands.has_permissions(manage_roles=True)
    @commands.bot_has_permissions(manage_roles=True)
    async def rm_add(
        self, ctx: Context, menu_id: int, role: discord.Role, *, label: str = ""
    ):
        """Add a role to a menu. Optional label overrides the role name."""

        if not ctx.guild or not self.bot.db:
            return

        menu = await _resolve_menu(ctx, menu_id)
        if not menu:
            return

        if role.is_default() or role.managed:
            return await ctx.send(
                view=red_view(
                    description=(
                        f"{self.bot.no} {role.mention} cannot be assigned by a role menu."
                    )
                )
            )

        if (
            ctx.author != ctx.guild.owner
            and isinstance(ctx.author, discord.Member)
            and role >= ctx.author.top_role
        ):
            return await ctx.send(
                view=red_view(
                    description=(
                        f"{self.bot.no} {role.mention} is at or above your top role."
                    )
                )
            )

        if role >= ctx.guild.me.top_role:
            return await ctx.send(
                view=red_view(
                    description=(
                        f"{self.bot.no} {role.mention} is at or above my top role — "
                        f"I won't be able to assign it. Move my role above it first."
                    )
                )
            )

        clean_label = label.strip()[:80] or None
        async with self.bot.db.acquire() as connection:
            async with connection.transaction():
                await connection.execute("SELECT pg_advisory_xact_lock(1, $1)", menu_id)
                count = (
                    await connection.fetchval(
                        "SELECT COUNT(*) FROM role_menu_items WHERE menu_id=$1 "
                        "AND EXISTS (SELECT 1 FROM role_menus WHERE id=$1 AND guild_id=$2)",
                        menu_id,
                        ctx.guild.id,
                    )
                    or 0
                )
                if count >= DISCORD_MAX_ITEMS:
                    result = None
                else:
                    result = await connection.execute(
                        "INSERT INTO role_menu_items (menu_id, role_id, label, position) "
                        "VALUES ($1,$2,$3,$4) ON CONFLICT (menu_id, role_id) DO NOTHING",
                        menu_id,
                        role.id,
                        clean_label,
                        count,
                    )

        if count >= DISCORD_MAX_ITEMS:
            return await ctx.send(
                view=red_view(
                    description=(
                        f"{self.bot.no} Discord limits role menus to **{DISCORD_MAX_ITEMS}** roles."
                    )
                )
            )

        if result is None or _rowcount(result) == 0:
            return await ctx.send(
                view=orange_view(
                    description=f"{self.bot.no} {role.mention} is already in menu `#{menu_id}`."
                )
            )

        await refresh_menu(self.bot, menu_id, ctx.guild.id)
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Added {role.mention} to `#{menu_id}`."
            )
        )

    @rolemenu.command(name="rmrole")
    @commands.guild_only()
    @commands.has_permissions(manage_roles=True)
    async def rm_rmrole(self, ctx: Context, menu_id: int, role: discord.Role):
        """Remove a role from a menu."""

        if not ctx.guild or not self.bot.db:
            return

        menu = await _resolve_menu(ctx, menu_id)
        if not menu:
            return

        result = await self.bot.db.execute(
            "DELETE FROM role_menu_items WHERE menu_id=$1 AND role_id=$2 "
            "AND EXISTS (SELECT 1 FROM role_menus WHERE id=$1 AND guild_id=$3)",
            menu_id,
            role.id,
            ctx.guild.id,
        )
        if _rowcount(result) == 0:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} {role.mention} isn't in `#{menu_id}`."
                )
            )

        await refresh_menu(self.bot, menu_id, ctx.guild.id)
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Removed {role.mention} from `#{menu_id}`."
            )
        )

    @rolemenu.command(name="emoji")
    @commands.guild_only()
    @commands.has_permissions(manage_roles=True)
    @premium(Feature.ROLEMENUS_ADVANCED_CONFIGURATION)
    async def rm_emoji(
        self, ctx: Context, menu_id: int, role: discord.Role, emoji: str
    ):
        """Set the emoji for a role in a menu. (Plus+)"""

        if not ctx.guild or not self.bot.db:
            return

        emoji = emoji.strip()
        if not emoji:
            return await ctx.send(
                view=red_view(description=f"{self.bot.no} Emoji cannot be empty.")
            )

        menu = await _resolve_menu(ctx, menu_id)
        if not menu:
            return

        if not await _update_item(
            self.bot, ctx.guild.id, menu_id, role.id, "emoji", emoji
        ):
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} {role.mention} isn't in `#{menu_id}`."
                )
            )

        await refresh_menu(self.bot, menu_id, ctx.guild.id)
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Emoji for {role.mention} set to {emoji}."
            )
        )

    @rolemenu.command(name="label")
    @commands.guild_only()
    @commands.has_permissions(manage_roles=True)
    @premium(Feature.ROLEMENUS_ADVANCED_CONFIGURATION)
    async def rm_label(
        self, ctx: Context, menu_id: int, role: discord.Role, *, label: str
    ):
        """Set a custom label for a role in the menu. (Plus+)"""

        if not ctx.guild or not self.bot.db:
            return

        menu = await _resolve_menu(ctx, menu_id)
        if not menu:
            return

        if not await _update_item(
            self.bot, ctx.guild.id, menu_id, role.id, "label", label[:80]
        ):
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} {role.mention} isn't in `#{menu_id}`."
                )
            )

        await refresh_menu(self.bot, menu_id, ctx.guild.id)
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Label for {role.mention} set to `{label[:80]}`."
            )
        )

    @rolemenu.command(name="desc")
    @commands.guild_only()
    @commands.has_permissions(manage_roles=True)
    @premium(Feature.ROLEMENUS_ADVANCED_CONFIGURATION)
    async def rm_desc(
        self, ctx: Context, menu_id: int, role: discord.Role, *, description: str
    ):
        """Set a per-role description (shown in dropdowns). (Plus+)"""

        if not ctx.guild or not self.bot.db:
            return

        menu = await _resolve_menu(ctx, menu_id)
        if not menu:
            return

        if not await _update_item(
            self.bot, ctx.guild.id, menu_id, role.id, "description", description[:100]
        ):
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} {role.mention} isn't in `#{menu_id}`."
                )
            )

        await refresh_menu(self.bot, menu_id, ctx.guild.id)
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Description set for {role.mention}."
            )
        )

    @rolemenu.command(name="mode")
    @commands.guild_only()
    @commands.has_permissions(manage_roles=True)
    async def rm_mode(self, ctx: Context, menu_id: int, mode: str):
        """Set selection mode: `single` (one role only) or `multi`."""

        if not ctx.guild or not self.bot.db:
            return

        mode = mode.lower()
        if mode not in VALID_MODES:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Mode must be `single` or `multi`."
                )
            )

        menu = await _resolve_menu(ctx, menu_id)
        if not menu:
            return

        if not await _update_menu(self.bot, ctx.guild.id, menu_id, "mode", mode):
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Role menu `#{menu_id}` not found."
                )
            )
        await refresh_menu(self.bot, menu_id, ctx.guild.id)
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Menu `#{menu_id}` mode set to `{mode}`."
            )
        )

    @rolemenu.command(name="title")
    @commands.guild_only()
    @commands.has_permissions(manage_roles=True)
    @premium(Feature.ROLEMENUS_ADVANCED_CONFIGURATION)
    async def rm_title(self, ctx: Context, menu_id: int, *, title: str):
        """Set the container title for a menu. (Plus+)"""

        if not ctx.guild or not self.bot.db:
            return

        menu = await _resolve_menu(ctx, menu_id)
        if not menu:
            return

        if not await _update_menu(
            self.bot, ctx.guild.id, menu_id, "title", title[:256]
        ):
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Role menu `#{menu_id}` not found."
                )
            )
        await refresh_menu(self.bot, menu_id, ctx.guild.id)
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Title updated for `#{menu_id}`."
            )
        )

    @rolemenu.command(name="description")
    @commands.guild_only()
    @commands.has_permissions(manage_roles=True)
    @premium(Feature.ROLEMENUS_ADVANCED_CONFIGURATION)
    async def rm_description(self, ctx: Context, menu_id: int, *, description: str):
        """Set the container description body for a menu. (Plus+)"""

        if not ctx.guild or not self.bot.db:
            return

        menu = await _resolve_menu(ctx, menu_id)
        if not menu:
            return

        if not await _update_menu(
            self.bot, ctx.guild.id, menu_id, "description", description[:4000]
        ):
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Role menu `#{menu_id}` not found."
                )
            )
        await refresh_menu(self.bot, menu_id, ctx.guild.id)
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Description updated for `#{menu_id}`."
            )
        )

    @rolemenu.command(name="max")
    @commands.guild_only()
    @commands.has_permissions(manage_roles=True)
    @premium(Feature.ROLEMENUS_SELECTION_LIMITS)
    async def rm_max(self, ctx: Context, menu_id: int, limit: int):
        """Set the max number of roles a user can pick from this menu. `0` to clear. (Pro)"""

        if not ctx.guild or not self.bot.db:
            return

        if limit < 0 or limit > DISCORD_MAX_ITEMS:
            return await ctx.send(
                view=red_view(
                    description=(
                        f"{self.bot.no} Limit must be between `0` and `{DISCORD_MAX_ITEMS}`."
                    )
                )
            )

        menu = await _resolve_menu(ctx, menu_id)
        if not menu:
            return

        if not await _update_menu(
            self.bot, ctx.guild.id, menu_id, "max_selections", (limit or None)
        ):
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Role menu `#{menu_id}` not found."
                )
            )
        await refresh_menu(self.bot, menu_id, ctx.guild.id)
        msg = (
            f"Max selections for `#{menu_id}` set to `{limit}`."
            if limit
            else f"Cleared selection limit on `#{menu_id}`."
        )
        await ctx.send(view=green_view(description=f"{self.bot.yes} {msg}"))

    @rolemenu.command(name="required")
    @commands.guild_only()
    @commands.has_permissions(manage_roles=True)
    @premium(Feature.ROLEMENUS_SELECTION_LIMITS)
    async def rm_required(
        self, ctx: Context, menu_id: int, role: Optional[discord.Role] = None
    ):
        """Require members to already have a role before using a menu. Pass no role to clear. (Pro)"""

        if not ctx.guild or not self.bot.db:
            return

        menu = await _resolve_menu(ctx, menu_id)
        if not menu:
            return

        if not await _update_menu(
            self.bot,
            ctx.guild.id,
            menu_id,
            "required_role_id",
            role.id if role else None,
        ):
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Role menu `#{menu_id}` not found."
                )
            )
        await refresh_menu(self.bot, menu_id, ctx.guild.id)
        if role:
            msg = f"Members now need {role.mention} to use `#{menu_id}`."
        else:
            msg = f"Cleared required role on `#{menu_id}`."
        await ctx.send(view=green_view(description=f"{self.bot.yes} {msg}"))

    @rolemenu.command(name="post")
    @commands.guild_only()
    @commands.has_permissions(manage_roles=True)
    @commands.bot_has_permissions(
        send_messages=True, embed_links=True, manage_roles=True
    )
    async def rm_post(self, ctx: Context, menu_id: int, channel: discord.TextChannel):
        """Post (or repost) a role menu into a channel."""

        if not ctx.guild or not self.bot.db:
            return

        if channel.guild.id != ctx.guild.id:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Channel must be in this server."
                )
            )

        menu = await _resolve_menu(ctx, menu_id)
        if not menu:
            return

        items = await _fetch_items(self.bot, menu_id, ctx.guild.id)
        if not items:
            return await ctx.send(
                view=red_view(
                    description=(
                        f"{self.bot.no} Add at least one role first: "
                        f"`@Lucent rolemenu add {menu_id} @role`"
                    )
                )
            )

        if menu["channel_id"] and menu["message_id"]:
            old_ch = ctx.guild.get_channel(menu["channel_id"])
            if isinstance(old_ch, (discord.TextChannel, discord.Thread)):
                try:
                    old_msg = await old_ch.fetch_message(menu["message_id"])
                    await old_msg.delete()
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass

        try:
            message = await publish_menu(self.bot, menu, items, channel)
        except discord.Forbidden:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} I can't post in {channel.mention}."
                )
            )

        await ctx.send(
            view=green_view(
                description=(
                    f"{self.bot.yes} Posted `#{menu_id}` in {channel.mention} "
                    f"([jump]({message.jump_url}))."
                )
            )
        )

    @rolemenu.command(name="refresh")
    @commands.guild_only()
    @commands.has_permissions(manage_roles=True)
    async def rm_refresh(self, ctx: Context, menu_id: int):
        """Re-render the posted message (after manual edits to roles/labels)."""

        if not ctx.guild or not self.bot.db:
            return

        menu = await _resolve_menu(ctx, menu_id)
        if not menu:
            return

        ok = await refresh_menu(self.bot, menu_id, ctx.guild.id)
        if not ok:
            return await ctx.send(
                view=orange_view(
                    description=(
                        f"{self.bot.no} Couldn't refresh `#{menu_id}` — has it been posted yet? "
                        f"Use `@Lucent rolemenu post {menu_id} #channel`."
                    )
                )
            )
        await ctx.send(
            view=green_view(description=f"{self.bot.yes} Refreshed `#{menu_id}`.")
        )


async def setup(bot: Lucent) -> None:
    await bot.add_cog(RoleMenus(bot))
