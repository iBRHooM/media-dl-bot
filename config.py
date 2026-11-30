"""
Runtime configuration and logging setup.

Everything here is side-effect free at import time: environment parsing
and logging configuration only happen when `load_settings()` /
`setup_logging()` are called from `main.main()`. This keeps the other
modules importable by the test suite without a BOT_TOKEN or /app paths.
"""

import os
import logging
from dataclasses import dataclass
from datetime import timezone, tzinfo
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

# The self-hosted Bot API server's upload ceiling. MAX_FILE_SIZE_MB above
# this can never succeed, so it is rejected at startup.
HARD_MAX_FILE_SIZE_MB = 2000
DEFAULT_MAX_FILE_SIZE_MB = 1900

# How many heavy jobs (yt-dlp downloads, Chromium scrapes, uploads) may run
# at once across all users. Each Chromium instance alone can take several
# hundred MB, and the bot container is capped at 2 GB.
DEFAULT_MAX_CONCURRENT_DOWNLOADS = 2
HARD_MAX_CONCURRENT_DOWNLOADS = 10

DEFAULT_TZ = "Asia/Riyadh"

# bot.log rotation: 3 backups x 10 MB keeps at most ~40 MB on disk.
LOG_FILE_MAX_BYTES = 10 * 1024 * 1024
LOG_FILE_BACKUP_COUNT = 3
MIN_REDACT_TOKEN_LENGTH = 10
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"


class ConfigError(ValueError):
    """Raised when an environment variable is missing or invalid."""


@dataclass(frozen=True)
class Settings:
    bot_token: str
    local_api_url: str = ""
    allowed_users: frozenset[int] = frozenset()
    max_file_size_mb: int = DEFAULT_MAX_FILE_SIZE_MB
    max_concurrent_downloads: int = DEFAULT_MAX_CONCURRENT_DOWNLOADS
    display_tz: tzinfo = timezone.utc

    @property
    def max_file_size_bytes(self) -> int:
        return self.max_file_size_mb * 1024 * 1024


def _parse_bounded_int(
    env: Mapping[str, str], name: str, default: int, low: int, high: int
) -> int:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a whole number, got {raw!r}.")
    if not low <= value <= high:
        raise ConfigError(f"{name} must be between {low} and {high}, got {value}.")
    return value


def parse_max_file_size_mb(env: Mapping[str, str] | None = None) -> int:
    """MAX_FILE_SIZE_MB, validated to 1..HARD_MAX_FILE_SIZE_MB."""
    return _parse_bounded_int(
        os.environ if env is None else env,
        "MAX_FILE_SIZE_MB",
        DEFAULT_MAX_FILE_SIZE_MB,
        1,
        HARD_MAX_FILE_SIZE_MB,
    )


def _parse_allowed_users(raw: str) -> frozenset[int]:
    users: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            uid = int(part)
        except ValueError:
            raise ConfigError(
                f"ALLOWED_USERS must be comma-separated numeric Telegram user "
                f"IDs, got {part!r}. Message @userinfobot to find your ID."
            )
        if uid <= 0:
            raise ConfigError(f"ALLOWED_USERS contains an invalid ID: {uid}.")
        users.add(uid)
    return frozenset(users)


def _parse_local_api_url(raw: str) -> str:
    url = raw.strip().rstrip("/")
    if url and not url.startswith(("http://", "https://")):
        raise ConfigError(
            f"LOCAL_API_URL must start with http:// or https://, got {url!r}."
        )
    return url


def _parse_tz(raw: str) -> tzinfo:
    name = raw.strip() or DEFAULT_TZ
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        # Not fatal: the timezone only affects caption timestamps.
        logger.warning(
            f"Unknown timezone {name!r} — falling back to UTC. "
            f"Use an IANA timezone name (e.g. Asia/Riyadh, America/New_York)."
        )
        return timezone.utc


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Parse and validate all settings. Raises ConfigError on bad input."""
    env = os.environ if env is None else env

    bot_token = (env.get("BOT_TOKEN") or "").strip()
    if not bot_token:
        raise ConfigError(
            "BOT_TOKEN environment variable is required. "
            "Set it in your .env file (see .env.example)."
        )

    return Settings(
        bot_token=bot_token,
        local_api_url=_parse_local_api_url(env.get("LOCAL_API_URL") or ""),
        allowed_users=_parse_allowed_users(env.get("ALLOWED_USERS") or ""),
        max_file_size_mb=parse_max_file_size_mb(env),
        max_concurrent_downloads=_parse_bounded_int(
            env,
            "MAX_CONCURRENT_DOWNLOADS",
            DEFAULT_MAX_CONCURRENT_DOWNLOADS,
            1,
            HARD_MAX_CONCURRENT_DOWNLOADS,
        ),
        display_tz=_parse_tz(env.get("TZ") or ""),
    )


class RedactingFormatter(logging.Formatter):
    """
    Redact the bot token from every formatted log record.

    Defense in depth for the v0.1.4 token-leak class: the httpx/httpcore
    silencing in setup_logging stops those loggers' own request lines, but
    it cannot cover an exception whose text embeds a request URL
    (`/bot<TOKEN>/...`) being logged with a traceback. This formatter runs
    on the final formatted string — message, args, and traceback text
    included — so the token never reaches bot.log or stdout regardless of
    which code path logged it.

    The token is looked up per record (not captured at construction) so
    it is redacted even if logging is configured before settings load.
    """

    def format(self, record: logging.LogRecord) -> str:
        formatted = super().format(record)
        # Stripped to match the token load_settings() actually uses — a
        # stray space in .env must not defeat redaction.
        token = (os.environ.get("BOT_TOKEN") or "").strip()
        # Real tokens are ~45 chars; a junk value of a few chars would
        # otherwise mangle every log line it happens to appear in.
        if len(token) >= MIN_REDACT_TOKEN_LENGTH:
            formatted = formatted.replace(token, "<BOT_TOKEN_REDACTED>")
        return formatted


def setup_logging(log_dir: Path) -> None:
    """
    Configure root logging to stdout plus a size-rotated bot.log.

    If the log dir is not writable (e.g. host volume owned by the wrong
    uid), fall back to stdout only instead of crashing at startup.
    """
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    file_error: OSError | None = None
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        handlers.append(
            RotatingFileHandler(
                log_dir / "bot.log",
                maxBytes=LOG_FILE_MAX_BYTES,
                backupCount=LOG_FILE_BACKUP_COUNT,
                encoding="utf-8",
            )
        )
    except OSError as e:
        file_error = e

    for handler in handlers:
        handler.setFormatter(RedactingFormatter(LOG_FORMAT))
    logging.basicConfig(level=logging.INFO, handlers=handlers, force=True)

    # httpx logs every request URL, and Bot API URLs embed the token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    if file_error is not None:
        logger.warning(
            f"File logging disabled — cannot write to {log_dir}: {file_error}. "
            f"Check the host directory is owned by uid 1001 (see README)."
        )
