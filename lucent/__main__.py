"""Bot process entry point.

Creates :class:`core.bot.Lucent`, configures logging, and runs the bot with the
configured Discord token.
"""

import sys

from core.bot import Lucent
from core.logging import configure_logging
from utils.config import ACTIVE_TOKEN

if __name__ == "__main__":
    configure_logging()
    if not ACTIVE_TOKEN or not ACTIVE_TOKEN.strip():
        print(
            "Error: No Discord bot token configured (set TEST_BOT or TOKEN).",
            file=sys.stderr,
        )
        raise SystemExit(1)
    Lucent().run(ACTIVE_TOKEN)
