"""Structured logging configuration for the Lucent runtime.

Logging is configured explicitly from the entry point rather than at import
time. The file handler appends and rotates so restarts do not destroy history.
"""

from __future__ import annotations

import logging
import os
import re
import traceback
from logging.config import dictConfig
from pathlib import Path
from typing import Any

_RATE_LIMIT_MESSAGE = re.compile(
    r"WebSocket in shard ID (?P<shard>\S+) is ratelimited, waiting "
    r"(?P<seconds>[\d.]+) seconds"
)

_SECRET_ENV_KEYS = (
    "TOKEN",
    "TEST_BOT",
    "CLIENT_SECRET",
    "PG_URL",
    "TEST_PG_URL",
    "DATABASE_URL",
    "POLAR_ACCESS_TOKEN",
    "POLAR_WEBHOOK_SECRET",
    "AUTH_SECRET",
    "BOT_TOKEN",
    "WEBHOOK_SECRET",
)

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Discord bot/user tokens (base64.6chars.27-38chars)
    (
        re.compile(r"\b[MN][A-Za-z0-9_-]{23,28}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,40}\b"),
        "[REDACTED_TOKEN]",
    ),
    # PostgreSQL DSNs with embedded credentials
    (
        re.compile(r"(postgres(?:ql)?://[^:/\s@]+:)[^@\s/]+(@)", re.IGNORECASE),
        r"\1[REDACTED]\2",
    ),
    # Discord webhook URLs
    (
        re.compile(
            r"(https://(?:canary\.|ptb\.)?discord(?:app)?\.com/api/webhooks/\d+/)[A-Za-z0-9_-]+",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    # Polar tokens & standard webhook secrets
    (
        re.compile(r"\b(?:polar_(?:oat|whs)_[A-Za-z0-9_-]+|whsec_[A-Za-z0-9+/=_-]{8,})"),
        "[REDACTED_SECRET]",
    ),
    # Authorization headers (Bot / Bearer / Basic)
    (
        re.compile(
            r"((?:authorization|x-api-key)\s*[:=]\s*(?:['\"]?)(?:(?:Bot|Bearer|Basic)\s+)?)[^\s'\",}]+",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    # Key-value secrets in dict reprs, URLs, or log messages
    (
        re.compile(
            r"(['\"]?(?:client_secret|access_token|refresh_token|bot_token|auth_secret|"
            r"webhook_secret|polar_webhook_secret|polar_access_token|password|api_key)['\"]?"
            r"\s*[:=]\s*['\"]?)([^'\"\s,&}]+)",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
)


def redact_secrets(value: str) -> str:
    """Redact credentials, tokens, DSN passwords, and configured env secrets."""
    text = value
    for key in _SECRET_ENV_KEYS:
        secret = os.getenv(key)
        if secret and len(secret) >= 8 and secret in text:
            text = text.replace(secret, f"[REDACTED_{key}]")
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _redact_obj(obj: Any, _depth: int = 0) -> Any:
    if _depth > 6:
        return "[REDACTED_DEPTH]"
    if isinstance(obj, str):
        return redact_secrets(obj)
    if isinstance(obj, dict):
        redacted: dict[Any, Any] = {}
        for k, v in obj.items():
            key_lower = str(k).lower()
            if any(
                sensitive in key_lower
                for sensitive in (
                    "token",
                    "secret",
                    "password",
                    "authorization",
                    "cookie",
                    "api_key",
                    "pg_url",
                    "database_url",
                )
            ):
                redacted[k] = "[REDACTED]"
            else:
                redacted[k] = _redact_obj(v, _depth + 1)
        return redacted
    if isinstance(obj, (list, tuple)):
        items = [_redact_obj(item, _depth + 1) for item in obj]
        return tuple(items) if isinstance(obj, tuple) else items
    return obj


class SecretRedactionFilter(logging.Filter):
    """Scrub secrets from log messages, args, and formatted exception tracebacks."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_secrets(record.msg)
        else:
            record.msg = _redact_obj(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = _redact_obj(record.args)
            elif isinstance(record.args, tuple):
                record.args = tuple(_redact_obj(arg) for arg in record.args)
            else:
                record.args = _redact_obj(record.args)
        if record.exc_info and record.exc_info[0] is not None:
            record.exc_text = redact_secrets(
                "".join(traceback.format_exception(*record.exc_info)).rstrip()
            )
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = redact_secrets(record.exc_text)
        return True


class GatewayRateLimitFilter(logging.Filter):
    """Turn discord.py's raw gateway throttle warning into a readable line."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name != "discord.gateway":
            return True

        match = _RATE_LIMIT_MESSAGE.search(record.getMessage())
        if match is None:
            return True

        seconds = float(match.group("seconds"))
        record.msg = (
            "Discord gateway is rate-limited; pausing %.0fs before sending "
            "more events" % seconds
        )
        record.args = ()
        return True


def configure_logging() -> None:
    """Configure console and rotating file handlers once at process start."""

    level = os.getenv("LOG_LEVEL", "INFO").upper()
    if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        level = "INFO"

    log_path = Path(os.getenv("LOG_FILE", "bot.log")).resolve()
    log_path.parent.mkdir(parents=True, exist_ok=True)

    dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "filters": {
                "gateway_rate_limit": {
                    "()": "core.logging.GatewayRateLimitFilter",
                },
                "secret_redaction": {
                    "()": "core.logging.SecretRedactionFilter",
                },
            },
            "formatters": {
                "console": {
                    "format": "%(levelname)-8s %(name)s: %(message)s",
                },
                "file": {
                    "format": (
                        "%(asctime)s %(levelname)-8s %(name)s "
                        "[%(module)s:%(lineno)d] %(message)s"
                    ),
                },
            },
            "handlers": {
                "console": {
                    "class": "logging.StreamHandler",
                    "formatter": "console",
                    "level": level,
                    "filters": ["gateway_rate_limit", "secret_redaction"],
                },
                "file": {
                    "class": "logging.handlers.RotatingFileHandler",
                    "formatter": "file",
                    "level": level,
                    "filename": str(log_path),
                    "maxBytes": int(os.getenv("LOG_MAX_BYTES", "5242880")),
                    "backupCount": int(os.getenv("LOG_BACKUPS", "3")),
                    "encoding": "utf-8",
                    "filters": ["gateway_rate_limit", "secret_redaction"],
                },
            },
            "loggers": {
                "lucent": {
                    "handlers": ["console", "file"],
                    "level": level,
                    "propagate": False,
                },
                "bot": {
                    "handlers": ["console", "file"],
                    "level": level,
                    "propagate": False,
                },
                "discord": {
                    "handlers": ["console", "file"],
                    "level": "INFO",
                    "propagate": False,
                },
            },
            "root": {"handlers": ["console", "file"], "level": level},
        }
    )


def get_logger(name: str) -> logging.Logger:
    """Return a logger under the application namespace."""

    return logging.getLogger(
        f"lucent.{name}" if not name.startswith("lucent") else name
    )
