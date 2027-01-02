"""Discord Components V2 container construction helpers.

Provides ``discord.ui.Container`` and ``discord.ui.LayoutView`` builders for
consistent, embed-free message rendering across the bot, including stored
template rendering.
"""

from __future__ import annotations

import datetime
import json
from typing import Any, Iterable, Optional, Sequence
from urllib.parse import urlparse

import discord
from discord import ui

BRAND_COLOR = 0x456DD4
GREEN_COLOR = 0x57F287
RED_COLOR = 0xED4245
ORANGE_COLOR = 0xFAA61A
GOLD_COLOR = 0xFFD700


def sub_vars(text: Optional[str], render_vars: dict[str, str]) -> Optional[str]:
    if not text or not render_vars:
        return text
    for k, v in render_vars.items():
        text = text.replace(f"{{{k}}}", v)
    return text


_sub_vars = sub_vars


def build_render_vars(
    *,
    guild: Optional[discord.Guild] = None,
    user: Optional[discord.abc.User] = None,
    channel: Optional[Any] = None,
) -> dict[str, str]:
    """Build standard template variables for tags, embed templates, tickets, and role menus."""
    rv: dict[str, str] = {}
    if guild is not None:
        rv.update(
            {
                "guild": guild.name,
                "guild.name": guild.name,
                "guild.id": str(guild.id),
                "server.name": guild.name,
                "server.id": str(guild.id),
            }
        )
    if user is not None:
        rv.update(
            {
                "user": str(user),
                "user.mention": user.mention,
                "user.name": user.name,
                "user.id": str(user.id),
            }
        )
    if channel is not None:
        mention = getattr(channel, "mention", str(channel))
        name = getattr(channel, "name", str(channel))
        rv.update(
            {
                "channel": mention,
                "channel.mention": mention,
                "channel.name": name,
                "channel.id": str(getattr(channel, "id", "")),
            }
        )
    return rv


def _chunk_text(parts: Sequence[str], limit: int = 3800) -> list[str]:
    """Group markdown blocks into chunks under Discord's TextDisplay limit."""
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for part in parts:
        sep = 2 if current else 0
        if current and current_len + sep + len(part) > limit:
            chunks.append("\n\n".join(current))
            current = [part]
            current_len = len(part)
        else:
            current.append(part)
            current_len += sep + len(part)
    if current:
        chunks.append("\n\n".join(current))
    return chunks


def make_container(
    title: Optional[str] = None,
    description: Optional[str] = None,
    *,
    color: Optional[int] = BRAND_COLOR,
    fields: Optional[Iterable[tuple[str, str]]] = None,
    thumbnail_url: Optional[str] = None,
    image_url: Optional[str] = None,
    footer: Optional[str] = None,
    timestamp: Optional[bool] = None,
    header: Optional[str] = None,
    spoiler: bool = False,
) -> ui.Container:
    """Build a ``discord.ui.Container`` with optional title, body, fields, media, and footer."""
    children: list[ui.Item[Any]] = []

    if header:
        children.append(ui.TextDisplay(header))

    heading = None
    if title:
        heading = title if title.lstrip().startswith("#") else f"## {title}"

    if heading and description:
        main_text: Optional[str] = f"{heading}\n{description}"
    elif heading:
        main_text = heading
    else:
        main_text = description

    if main_text:
        if thumbnail_url:
            children.append(
                ui.Section(
                    ui.TextDisplay(main_text),
                    accessory=ui.Thumbnail(thumbnail_url),
                )
            )
        else:
            children.append(ui.TextDisplay(main_text))
    elif thumbnail_url:
        children.append(ui.MediaGallery(discord.MediaGalleryItem(media=thumbnail_url)))

    if fields:
        field_blocks = [f"**{name}**\n{value}" for name, value in fields]
        if field_blocks:
            if main_text or header:
                children.append(ui.Separator(visible=True))
            for chunk in _chunk_text(field_blocks):
                children.append(ui.TextDisplay(chunk))

    if image_url:
        children.append(ui.MediaGallery(discord.MediaGalleryItem(media=image_url)))

    footer_parts: list[str] = []
    if footer:
        footer_parts.append(footer)
    if timestamp:
        now = datetime.datetime.now(datetime.timezone.utc)
        footer_parts.append(f"<t:{int(now.timestamp())}:f>")
    if footer_parts:
        children.append(ui.TextDisplay(f"-# {'  •  '.join(footer_parts)}"))

    return ui.Container(
        *children,
        accent_color=BRAND_COLOR if color is None else color,
        spoiler=spoiler,
    )


def container_view(
    *items: ui.Item[Any],
    timeout: Optional[float] = 180.0,
) -> ui.LayoutView:
    """Wrap one or more ``Container`` / ``Item`` instances in a ``LayoutView``."""
    view = ui.LayoutView(timeout=timeout)
    for item in items:
        view.add_item(item)
    return view


def green_container(
    title: Optional[str] = None,
    description: Optional[str] = None,
    **kwargs: Any,
) -> ui.Container:
    return make_container(title, description, color=GREEN_COLOR, **kwargs)


def red_container(
    title: Optional[str] = None,
    description: Optional[str] = None,
    **kwargs: Any,
) -> ui.Container:
    return make_container(title, description, color=RED_COLOR, **kwargs)


def orange_container(
    title: Optional[str] = None,
    description: Optional[str] = None,
    **kwargs: Any,
) -> ui.Container:
    return make_container(title, description, color=ORANGE_COLOR, **kwargs)


def golden_container(
    title: Optional[str] = None,
    description: Optional[str] = None,
    **kwargs: Any,
) -> ui.Container:
    return make_container(title, description, color=GOLD_COLOR, **kwargs)


def normal_container(
    title: Optional[str] = None,
    description: Optional[str] = None,
    *,
    color: Optional[int] = None,
    **kwargs: Any,
) -> ui.Container:
    return make_container(
        title,
        description,
        color=BRAND_COLOR if color is None else color,
        **kwargs,
    )


def green_view(
    title: Optional[str] = None,
    description: Optional[str] = None,
    *,
    timeout: Optional[float] = 180.0,
    **kwargs: Any,
) -> ui.LayoutView:
    return container_view(
        green_container(title, description, **kwargs), timeout=timeout
    )


def red_view(
    title: Optional[str] = None,
    description: Optional[str] = None,
    *,
    timeout: Optional[float] = 180.0,
    **kwargs: Any,
) -> ui.LayoutView:
    return container_view(red_container(title, description, **kwargs), timeout=timeout)


def orange_view(
    title: Optional[str] = None,
    description: Optional[str] = None,
    *,
    timeout: Optional[float] = 180.0,
    **kwargs: Any,
) -> ui.LayoutView:
    return container_view(
        orange_container(title, description, **kwargs), timeout=timeout
    )


def golden_view(
    title: Optional[str] = None,
    description: Optional[str] = None,
    *,
    timeout: Optional[float] = 180.0,
    **kwargs: Any,
) -> ui.LayoutView:
    return container_view(
        golden_container(title, description, **kwargs), timeout=timeout
    )


def normal_view(
    title: Optional[str] = None,
    description: Optional[str] = None,
    *,
    color: Optional[int] = None,
    timeout: Optional[float] = 180.0,
    **kwargs: Any,
) -> ui.LayoutView:
    return container_view(
        normal_container(title, description, color=color, **kwargs),
        timeout=timeout,
    )


def _safe_http_url(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or len(raw) > 2048:
        return None
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return raw


def container_from_data(
    data: dict[str, Any],
    *,
    render_vars: Optional[dict[str, str]] = None,
) -> ui.Container:
    """Build a ``discord.ui.Container`` from stored template JSONB data."""
    rv = render_vars or {}
    raw_color = data.get("color")
    color = BRAND_COLOR
    if isinstance(raw_color, str) and raw_color.startswith("#"):
        try:
            parsed_color = int(raw_color.lstrip("#"), 16)
            if 0 <= parsed_color <= 0xFFFFFF:
                color = parsed_color
        except ValueError:
            color = BRAND_COLOR
    elif isinstance(raw_color, (int, float)) and not isinstance(raw_color, bool):
        parsed_color = int(raw_color)
        if 0 <= parsed_color <= 0xFFFFFF:
            color = parsed_color

    title = _sub_vars(data.get("title"), rv)
    url = _safe_http_url(data.get("url"))
    if title and url:
        title = f"[{title}]({url})"
    description = _sub_vars(data.get("description"), rv)

    header: Optional[str] = None
    if author := data.get("author"):
        author_name = (
            author.get("name", "") if isinstance(author, dict) else str(author)
        )
        author_name = _sub_vars(author_name, rv) or ""
        author_url = (
            _safe_http_url(author.get("url")) if isinstance(author, dict) else None
        )
        if author_name:
            header = (
                f"-# [{author_name}]({author_url})"
                if author_url
                else f"-# {author_name}"
            )

    footer_text: Optional[str] = None
    if footer := data.get("footer"):
        raw_footer = footer.get("text") if isinstance(footer, dict) else str(footer)
        footer_text = _sub_vars(raw_footer, rv)

    image_url: Optional[str] = None
    if image := data.get("image"):
        image_url = _safe_http_url(image.get("url") if isinstance(image, dict) else image)

    thumbnail_url: Optional[str] = None
    if thumbnail := data.get("thumbnail"):
        thumbnail_url = _safe_http_url(
            thumbnail.get("url") if isinstance(thumbnail, dict) else thumbnail
        )

    fields: list[tuple[str, str]] = []
    for field in data.get("fields", []):
        if not isinstance(field, dict):
            continue
        name = _sub_vars(field.get("name", ""), rv) or ""
        value = _sub_vars(field.get("value", ""), rv) or ""
        fields.append((name, value))

    return make_container(
        title=title,
        description=description,
        color=color,
        fields=fields or None,
        thumbnail_url=thumbnail_url,
        image_url=image_url,
        footer=footer_text,
        header=header,
    )


def _decode_template_data(raw: Any) -> Optional[dict[str, Any]]:
    current = raw
    for _ in range(2):
        if isinstance(current, (str, bytes, bytearray)):
            try:
                current = json.loads(current)
            except (TypeError, ValueError):
                return None
    return dict(current) if isinstance(current, dict) else None


async def resolve_template_container(
    pool: Any,
    template_id: Optional[int],
    fallback: ui.Container,
    *,
    guild_id: Optional[int] = None,
    **render_vars: str,
) -> ui.Container:
    """Return a built Container from an embed_templates row, or *fallback* if unavailable."""
    if not pool or not template_id:
        return fallback
    if guild_id is not None:
        row = await pool.fetchrow(
            "SELECT data FROM embed_templates WHERE id=$1 AND guild_id=$2",
            template_id,
            guild_id,
        )
    else:
        row = await pool.fetchrow(
            "SELECT data FROM embed_templates WHERE id=$1", template_id
        )
    if not row or not row["data"]:
        return fallback
    data = _decode_template_data(row["data"])
    if data is None:
        return fallback
    return container_from_data(data, render_vars=render_vars or None)


async def resolve_template_container_or_none(
    pool: Any,
    template_id: Optional[int],
    *,
    guild_id: Optional[int] = None,
    **render_vars: str,
) -> Optional[ui.Container]:
    """Return a built Container from an embed_templates row, or None if unavailable."""
    if not pool or not template_id:
        return None
    if guild_id is not None:
        row = await pool.fetchrow(
            "SELECT data FROM embed_templates WHERE id=$1 AND guild_id=$2",
            template_id,
            guild_id,
        )
    else:
        row = await pool.fetchrow(
            "SELECT data FROM embed_templates WHERE id=$1", template_id
        )
    if not row or not row["data"]:
        return None
    data = _decode_template_data(row["data"])
    if data is None:
        return None
    return container_from_data(data, render_vars=render_vars or None)
