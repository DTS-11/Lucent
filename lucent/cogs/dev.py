"""Owner-only development commands.

These are *prefix-only* commands and are never registered in the application
command tree. They provide SQL execution, an unrestricted evaluator,
extension reloading and bot log access for the bot owner.
"""

from __future__ import annotations

import asyncio
import builtins
import io
import textwrap
import time
import traceback
from contextlib import redirect_stdout
from pathlib import Path
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands
from discord.ext.commands import Context

from core.bot import Lucent
from core.cog import Cog
from utils.container import green_view, normal_view, orange_view, red_view
from utils.formats import TabularData, plural

if TYPE_CHECKING:
    from asyncpg import Record


def _cleanup_code(content: str) -> str:
    """Remove surrounding Markdown code fences."""
    content = content.strip()
    if content.startswith("```") and content.endswith("```"):
        lines = content.splitlines()
        return "\n".join(lines[1:-1])
    return content


def _paginate(text: str, size: int = 1900) -> list[str]:
    """Split text into Discord-safe chunks."""
    return [text[i : i + size] for i in range(0, len(text), size)] or [""]


def _code_block(text: str, language: str = "py") -> str:
    """Render text as a code block, neutralising embedded fences."""
    safe = text.replace("```", "\u200b``")
    return f"```{language}\n{safe}\n```"


class Dev(Cog, emoji=1268856867585658981):
    """Developer commands (owner only, prefix only)."""

    def __init__(self, bot: Lucent):
        self.bot: Lucent = bot

    @commands.command(name="updatecodebase", hidden=True)
    @commands.is_owner()
    async def _updatecodebase(self, ctx: Context):
        """Update the bot."""
        process = await asyncio.create_subprocess_exec(
            "git",
            "pull",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        output = ((stdout or b"") + (stderr or b"")).decode(errors="replace").strip()

        if process.returncode != 0:
            details = output or "git pull exited without reporting an error."
            for page in _paginate(
                f"Update failed (exit {process.returncode}):\n{details}\nThe bot is still running.",
                1900,
            ):
                await ctx.send(
                    view=red_view(
                        description=f"{self.bot.no} {_code_block(page, language='text')}"
                    )
                )
            return

        details = output or "Update complete."
        for page in _paginate(details, 1900):
            await ctx.send(
                view=normal_view(description=_code_block(page, language="text"))
            )
        await ctx.send(
            view=orange_view(description=f"{self.bot.yes} Restarting the bot…")
        )
        await self.bot.close()

    @commands.command(name="eval", hidden=True)
    @commands.is_owner()
    async def _eval(self, ctx: Context, *, body: str):
        """Execute arbitrary Python as the bot owner (no sandbox)."""
        body = _cleanup_code(body)
        env: dict[str, Any] = {
            # Full builtins: imports, file access, nested eval/exec and dunder
            # traversal are all available for debugging. Access is restricted
            # solely by the owner-only check on this command.
            "__builtins__": builtins,
            "ctx": ctx,
            "bot": self.bot,
            "client": self.bot,
            "channel": ctx.channel,
            "author": ctx.author,
            "guild": ctx.guild,
            "message": ctx.message,
        }

        try:
            exec(
                compile(
                    f"async def _dev_eval():\n{textwrap.indent(body, '    ')}",
                    "<owner-eval>",
                    "exec",
                ),
                env,
            )
        except Exception as exc:
            return await ctx.send(
                view=red_view(
                    title=f"{self.bot.no} Error",
                    description=_code_block(f"{type(exc).__name__}: {exc}"),
                )
            )

        stdout = io.StringIO()
        try:
            with redirect_stdout(stdout):
                result = await env["_dev_eval"]()
        except Exception:
            return await ctx.send(
                view=red_view(
                    title=f"{self.bot.no} Error",
                    description=_code_block(stdout.getvalue() + traceback.format_exc()),
                )
            )

        output = stdout.getvalue()
        if result is not None:
            output = f"{output}{result!r}"
        if not output:
            return await ctx.send(
                view=green_view(
                    description=f"{self.bot.yes} Evaluated successfully (no output)."
                )
            )

        for page in _paginate(output):
            await ctx.send(view=normal_view(description=_code_block(page)))

    @commands.command(name="sql", hidden=True)
    @commands.is_owner()
    async def sql(self, ctx: Context, *, query: str):
        """Run a SQL query against the database."""
        query = _cleanup_code(query)

        if not self.bot.db:
            return await ctx.send(
                view=red_view(description=f"{self.bot.no} Database unavailable.")
            )

        try:
            start = time.perf_counter()
            results: list[Record] = await self.bot.db.fetch(query)
            elapsed = (time.perf_counter() - start) * 1000.0
        except Exception:
            try:
                start = time.perf_counter()
                status = await self.bot.db.execute(query)
                elapsed = (time.perf_counter() - start) * 1000.0
                return await ctx.send(
                    view=green_view(
                        description=f"{self.bot.yes} `{elapsed:.2f}ms: {status}`"
                    )
                )
            except Exception:
                return await ctx.send(
                    view=red_view(
                        title=f"{self.bot.no} SQL Error",
                        description=_code_block(traceback.format_exc()),
                    )
                )

        if not results:
            return await ctx.send(
                view=normal_view(description=f"`{elapsed:.2f}ms: no rows returned`")
            )

        table = TabularData()
        table.set_columns(list(results[0].keys()))
        table.add_rows(list(record.values()) for record in results)
        rendered_table = table.render()
        rendered = (
            f"```\n{rendered_table}\n```\n"
            f"*Returned {plural(len(results)):row} in {elapsed:.2f}ms*"
        )
        if len(rendered) > 2000:
            await ctx.send(
                view=normal_view(
                    description=f"*Returned {plural(len(results)):row} in {elapsed:.2f}ms*"
                ),
                file=discord.File(
                    io.BytesIO(rendered_table.encode("utf-8")),
                    filename="results.txt",
                ),
            )
        else:
            await ctx.send(view=normal_view(description=rendered))

    @commands.command(name="botlogs", hidden=True)
    @commands.is_owner()
    async def botlogs(self, ctx: Context):
        """Send bot.log."""
        try:
            contents = Path("bot.log").read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return await ctx.send(
                view=red_view(
                    description=f"{self.bot.no} Could not read bot.log: {exc}"
                )
            )

        for page in _paginate(contents, 1900):
            await ctx.send(
                view=normal_view(description=_code_block(page, language="text"))
            )

    @commands.command(name="reloadall", hidden=True)
    @commands.is_owner()
    async def reloadall(self, ctx: Context):
        """Reload all cogs (owner only)."""
        failed: list[str] = []
        # Use the live registry instead of the startup constants. This also
        # includes optional or manually loaded extensions and avoids keeping a
        # stale copy of the extension list in this cog.
        extensions = tuple(self.bot.extensions)
        if not extensions:
            return await ctx.send(
                view=orange_view(
                    description=f"{self.bot.no} No extensions are currently loaded."
                )
            )

        for extension in extensions:
            try:
                await self.bot.reload_extension(extension)
            except commands.ExtensionError as exc:
                failed.append(f"{extension}: {exc}")

        synced = await self.bot.sync_commands()
        if failed or not synced:
            details = "\n".join(failed) if failed else "Command sync failed."
            header = (
                f"{self.bot.no} Reloaded {len(extensions) - len(failed)}/{len(extensions)} extensions, "
                "with issues:\n"
            )
            for page in _paginate(header + details, 1900):
                await ctx.send(
                    view=red_view(description=_code_block(page, language="text"))
                )
            return
        await ctx.send(
            view=green_view(
                description=f"{self.bot.yes} Reloaded {len(extensions)} extensions."
            )
        )


async def setup(bot: Lucent) -> None:
    await bot.add_cog(Dev(bot))
