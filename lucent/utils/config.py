"""Environment-backed configuration.

Only deployment-level values live here.
"""

from __future__ import annotations

import os

from dotenv import load_dotenv

load_dotenv()


def _positive_env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except ValueError:
        return default


# TOKENS
TOKEN = os.getenv("TOKEN")  # production bot token
TEST_BOT = os.getenv("TEST_BOT")  # test bot token; takes precedence when set

# Setting TEST_BOT runs the test bot and points it at the test database.
# Otherwise the production token/database pair is used.
ACTIVE_TOKEN = TEST_BOT or TOKEN
PG_URL = os.getenv("TEST_PG_URL") if TEST_BOT else os.getenv("PG_URL")

WORKFLOW_HISTORY_RETENTION_DAYS = _positive_env_int(
    "WORKFLOW_HISTORY_RETENTION_DAYS", 90
)

# CHANNELS
LOGS_CHANNEL = 980151632199299092

# ROLES
STAFF_ROLE = 849669358316683284
PARTNER_ROLE = 972071921791410188
BOOSTER_ROLE = 782258520791449600
CONTRIBUTOR_ROLE = 950785470286163988

# LINKS
SUPPORT_SERVER = "https://discord.gg/WhNVDTF"
ADMIN_INVITE = "https://discord.com/oauth2/authorize?client_id=860889936914677770&permissions=8&scope=bot%20applications.commands"
REG_INVITE = "https://discord.com/oauth2/authorize?client_id=860889936914677770&permissions=10432416312438&scope=bot%20applications.commands"
REPO_LINK = "https://github.com/DTS-11/Lucent"
UPGRADE_URL = os.getenv("UPGRADE_URL", "https://trylucentbot.vercel.app/pricing")
TOPGG_VOTE = "https://top.gg/bot/860889936914677770/vote"
DLISTGG_VOTE = "https://discordlist.gg/bot/860889936914677770/vote"
WUMPUS_VOTE = "https://wumpus.store/bot/860889936914677770/vote"

# OTHERS
ANTIHOIST_CHARS = "!@#$%^&*()_+-=.,/?;:[]{}`~\"'\\|<>"
