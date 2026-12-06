"""Human-friendly startup summary printed to the terminal.

The regular logging stack keeps its structured output for files and log
shipping. This module only formats the short "bot is online" snapshot that is
useful while starting the process locally.
"""

from __future__ import annotations

import math
import os
import sys
from typing import Any

_ACCENT = "\x1b[38;5;69m"
_BOLD = "\x1b[1m"
_MUTED = "\x1b[38;5;244m"
_OK = "\x1b[38;5;42m"
_WARN = "\x1b[38;5;214m"
_RESET = "\x1b[0m"


def _use_color() -> bool:
    if os.getenv("NO_COLOR"):
        return False
    if os.getenv("FORCE_COLOR"):
        return True
    return sys.stdout.isatty()


def _paint(text: str, style: str, color: bool) -> str:
    return f"{style}{text}{_RESET}" if color else text


def build_startup_summary(
    *,
    user: Any,
    modules_loaded: int,
    modules_total: int,
    modules_failed: int,
    guild_count: int,
    latency_seconds: float,
    database_ready: bool,
    shards_ready: int | None = None,
    shards_total: int | None = None,
) -> str:
    """Build the multiline startup block shown after the gateway is ready."""

    color = _use_color()
    width = 13
    separator = _paint("─" * 52, _MUTED, color)

    def row(label: str, value: str) -> str:
        painted_label = _paint(label.ljust(width), _MUTED, color)
        return f"  {painted_label}{value}"

    name = getattr(user, "name", None) or str(user)
    user_id = getattr(user, "id", None)
    identity = f"{name} ({user_id})" if user_id is not None else name

    modules = f"{modules_loaded}/{modules_total} loaded"
    if modules_failed:
        modules += _paint(f"  ·  {modules_failed} failed", _WARN, color)
        modules_style = _WARN
    else:
        modules_style = _OK

    if latency_seconds and not math.isnan(latency_seconds):
        latency = f"{latency_seconds * 1000:.0f} ms"
    else:
        latency = "—"

    total_shards = shards_total or 1
    ready_shards = shards_ready if shards_ready is not None else total_shards
    shard_text = f"{ready_shards}/{total_shards} ready"
    shard_style = _OK if ready_shards == total_shards else _WARN

    database = (
        _paint("connected", _OK, color)
        if database_ready
        else _paint("unavailable", _WARN, color)
    )

    lines = [
        "",
        separator,
        f"  {_paint(identity.capitalize(), _BOLD + _ACCENT, color)}  {_paint('online', _OK, color)}",
        row("Logged in as", identity),
        row("Modules", _paint(modules, modules_style, color)),
        row("Servers", f"{guild_count:,}"),
        row("Shards", _paint(shard_text, shard_style, color)),
        row("Latency", latency),
        row("Database", database),
        separator,
        "",
    ]
    return "\n".join(lines)


def print_startup_summary(**kwargs: Any) -> None:
    """Print the startup summary without adding logging prefixes."""

    print(build_startup_summary(**kwargs), flush=True)
