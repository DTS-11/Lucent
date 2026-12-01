"""Dominant-color extraction for custom Discord emoji images.

Colors are cached per emoji ID so cog loads and repeated help renders never
fetch or decode the same image twice. Unicode emoji have no image URL and fall
back to the caller's default color.
"""

from __future__ import annotations

import asyncio
import io
from typing import Any

from colorthief import ColorThief

_CACHE: dict[str, int] = {}


def _rgb_to_int(rgb: tuple[int, int, int]) -> int:
    return (rgb[0] << 16) | (rgb[1] << 8) | rgb[2]


def _dominant_color(data: bytes) -> int:
    """Decode an emoji image and return its dominant color as ``0xRRGGBB``."""
    thief = ColorThief(io.BytesIO(data))
    return _rgb_to_int(thief.get_color(quality=5))


async def emoji_color(emoji: Any, session: Any, *, default: int) -> int:
    """Return the cached dominant color of a custom emoji, or ``default``.

    ``session`` is the bot's ``aiohttp.ClientSession``. Image decoding runs in a
    worker thread because ColorThief is synchronous and CPU-bound.
    """
    url = getattr(emoji, "url", "") or ""
    if session is None or not isinstance(url, str) or not url:
        return default

    emoji_id = getattr(emoji, "id", None)
    cache_key = str(emoji_id) if emoji_id is not None else url
    cached = _CACHE.get(cache_key)
    if cached is not None:
        return cached

    try:
        async with session.get(url) as response:
            if getattr(response, "status", 200) != 200:
                return default
            data = await response.read()
        color = await asyncio.to_thread(_dominant_color, data)
    except Exception:
        return default

    _CACHE[cache_key] = color
    return color
