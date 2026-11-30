"""
Media Downloader Telegram Bot.

Supported:
  - URL-based: YouTube, TikTok, X/Twitter, Facebook, Instagram, Twitch
  - Username-based: Snapchat (type: snapchat <username>)
"""

import os
import time
import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from datetime import datetime, tzinfo
from importlib.metadata import version, PackageNotFoundError
from typing import AsyncIterator

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    CallbackQuery,
    Message,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)
from telegram.constants import ParseMode
from telegram.error import TelegramError

from config import (
    ConfigError,
    Settings,
    DEFAULT_MAX_CONCURRENT_DOWNLOADS,
    load_settings,
    setup_logging,
)
from downloader import (
    fetch_formats,
    download_media,
    needs_quality_picker,
    UnsupportedMediaError,
)
from snapchat import (
    fetch_snapchat_stories,
    download_story_media,
    download_one_snap,
    build_story_grid,
    GRID_PAGE_SIZE,
)
from utils import (
    detect_platform,
    sizeof_fmt,
    cleanup_files,
    escape_markdown,
    truncate_text,
)

# ── Version (single source of truth: pyproject.toml) ─────────────────────────

try:
    __version__ = version("media-dl-bot")
except PackageNotFoundError:
    # Package not installed (e.g. running from source without `pip install .`)
    __version__ = "0.0.0+unknown"

logger = logging.getLogger(__name__)

LOG_DIR = Path("/app/logs")

# ── Config ────────────────────────────────────────────────────────────────────

# Replaced in main() by load_settings(). The placeholder lets the module be
# imported (by tests) without any environment configured.
SETTINGS: Settings = Settings(bot_token="")

PLATFORM_LABELS = {
    "youtube": "YouTube",
    "tiktok": "TikTok",
    "twitter": "X (Twitter)",
    "facebook": "Facebook",
    "instagram": "Instagram",
    "twitch": "Twitch",
    "snapchat": "Snapchat",
}

# Longest message handle_message will consider. Supported URLs are well
# under this; anything longer is junk that would otherwise flow into
# yt-dlp, Playwright, and log lines. (Telegram's own cap is 4096.)
MAX_INPUT_LENGTH = 1024

# Telegram's media caption limit (UTF-16 code units). A longer caption
# makes the whole upload fail *after* the download already finished.
TELEGRAM_CAPTION_LIMIT = 1024

# Titles shown in status/picker messages are shortened to this many units
# (before Markdown escaping) so a huge title can't push a message past
# Telegram's 4096 limit or bury the buttons.
TITLE_DISPLAY_LIMIT = 200

# ── Upload timeout scaling ────────────────────────────────────────────────────
# The self-hosted Bot API relays the entire file to Telegram's datacenter
# before it responds, so the response wait grows with file size. PTB's
# default read_timeout (5s) is only enough for small files — a 144MB
# video reproducibly hit "Timed out" while the upload itself succeeded
# seconds later. Scale the per-call read_timeout with the file being
# sent: small files still fail fast, large files get a proportional
# allowance, clamped to sane bounds either way.
UPLOAD_TIMEOUT_MIN_SECONDS = 30
UPLOAD_TIMEOUT_MAX_SECONDS = 300
# Conservative sustained uplink assumption for the relay leg
# (VM 200 → Telegram DC): ~20 Mbit/s.
ASSUMED_UPLOAD_BYTES_PER_SEC = 2.5 * 1024 * 1024


def _upload_read_timeout(file_size_bytes: int) -> float:
    """
    Per-call read_timeout for media uploads, scaled to file size.

    Expected relay time at the assumed uplink speed, doubled for
    headroom (Telegram-side processing, bandwidth variance), clamped to
    [UPLOAD_TIMEOUT_MIN_SECONDS, UPLOAD_TIMEOUT_MAX_SECONDS].
    """
    expected = file_size_bytes / ASSUMED_UPLOAD_BYTES_PER_SEC
    return max(
        UPLOAD_TIMEOUT_MIN_SECONDS,
        min(UPLOAD_TIMEOUT_MAX_SECONDS, expected * 2),
    )

# How long a Snapchat picker session is kept alive (in memory and as a
# chat message) before it expires and the grid is auto-deleted. Refreshed
# on each successful pick, so it's measured from last activity.
SNAPCHAT_PICKER_TTL_SECONDS = 120

# How long an untouched quality picker stays valid. Abandoned pickers were
# previously kept in memory forever.
QUALITY_PICKER_TTL_SECONDS = 600

BUSY_TEXT = "⏳ You already have a download in progress — please wait for it to finish."
QUEUED_TEXT = "⏳ Waiting for a free download slot..."

HELP_TEXT = """
👋 *Media Downloader Bot*

*URL-based platforms* — just paste the link:
• YouTube (videos & Shorts)
• TikTok (no watermark)
• X / Twitter
• Facebook
• Instagram (posts & reels)
• Twitch (clips & VODs)

*Username-based:*
• `snapchat <username>` — preview all stories in a grid, then pick which to download (or grab them all)

For YouTube, Facebook, Twitch, and X you'll be asked to pick a quality.
"""


# ── Concurrency limits ────────────────────────────────────────────────────────

class UserBusyError(Exception):
    """The user already has a job running."""


class JobLimiter:
    """
    Bounds heavy work (downloads, Chromium scrapes, uploads).

    Updates are processed concurrently so one user's multi-GB download no
    longer blocks everyone else. To keep that inside the container's
    memory/CPU caps: each user may run one job at a time, and at most
    `max_concurrent` jobs run globally (the rest wait their turn).
    """

    def __init__(self, max_concurrent: int):
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._active_users: set[int] = set()

    def is_busy(self, user_id: int) -> bool:
        return user_id in self._active_users

    @asynccontextmanager
    async def slot(
        self,
        user_id: int,
        status_msg: Message | None = None,
        resume_text: str | None = None,
    ) -> AsyncIterator[None]:
        """
        Hold a job slot for `user_id`. Raises UserBusyError if the user
        already holds one. If all global slots are taken, `status_msg`
        (when given) is edited to say the job is queued, then back to
        `resume_text` once the job actually starts.
        """
        if user_id in self._active_users:
            raise UserBusyError
        self._active_users.add(user_id)
        try:
            queued = self._semaphore.locked() and status_msg is not None
            if queued:
                await _safe_edit(status_msg, QUEUED_TEXT)
            async with self._semaphore:
                if queued and resume_text:
                    await _safe_edit(status_msg, resume_text)
                yield
        finally:
            self._active_users.discard(user_id)


# Rebuilt in main() with the configured limit.
LIMITER = JobLimiter(DEFAULT_MAX_CONCURRENT_DOWNLOADS)


# ── Small helpers ─────────────────────────────────────────────────────────────

async def _safe_edit(msg: Message | None, text: str, **kwargs) -> None:
    """Edit a message, ignoring Telegram errors (deleted, unchanged, ...)."""
    if msg is None:
        return
    try:
        await msg.edit_text(text, **kwargs)
    except TelegramError as e:
        logger.debug(f"Could not edit message: {e}")


async def _safe_answer(
    query: CallbackQuery, text: str | None = None, show_alert: bool = False
) -> None:
    """
    Answer a callback query exactly once per handler path. Telegram
    rejects a second answer, which previously swallowed error alerts.
    """
    try:
        await query.answer(text, show_alert=show_alert)
    except TelegramError as e:
        logger.debug(f"Could not answer callback query: {e}")


def _display_title(title: str) -> str:
    """Shortened, Markdown-escaped title for status/picker messages."""
    return escape_markdown(truncate_text(title or "Unknown", TITLE_DISPLAY_LIMIT))


def _video_caption(title: str) -> str:
    """Upload caption, kept within Telegram's caption limit."""
    return truncate_text(f"🎬 {title}", TELEGRAM_CAPTION_LIMIT)


# ── Auth guard ────────────────────────────────────────────────────────────────

def is_allowed(user_id: int) -> bool:
    if not SETTINGS.allowed_users:
        return True
    return user_id in SETTINGS.allowed_users


# ── Handlers ──────────────────────────────────────────────────────────────────

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if update.message is None or user is None or not is_allowed(user.id):
        return
    await update.message.reply_text(HELP_TEXT, parse_mode=ParseMode.MARKDOWN)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await cmd_start(update, context)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Main message handler — routes to correct downloader."""
    user = update.effective_user
    message = update.message
    # Handlers are registered for new messages only, but stay defensive:
    # edited messages and channel posts have no `message` / `effective_user`.
    if message is None or user is None or not message.text:
        return
    if not is_allowed(user.id):
        await message.reply_text("⛔ You are not authorized to use this bot.")
        return

    text = message.text.strip()

    # Length guard before any pattern matching: no legitimate supported
    # URL or username command comes close to this. Keeps oversized junk
    # out of yt-dlp, Playwright navigation, and log lines.
    if len(text) > MAX_INPUT_LENGTH:
        await message.reply_text(
            "❌ Message too long to be a supported URL or command."
        )
        return

    platform, target = detect_platform(text)

    if not platform:
        await message.reply_text(
            "❓ Unrecognized input.\n\n"
            "Paste a supported URL or type `snapchat <username>`.",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    # Fast path: tell the user right away instead of creating a status
    # message that would immediately be replaced by the busy notice.
    if LIMITER.is_busy(user.id):
        await message.reply_text(BUSY_TEXT)
        return

    label = PLATFORM_LABELS.get(platform, platform.capitalize())
    logger.info(f"User {user.id} requested {label}: {target}")

    # ── Snapchat (username-based) ─────────────────────────────────────────────
    if platform == "snapchat":
        await handle_snapchat(update, context, target)
        return

    # ── Quality picker platforms ──────────────────────────────────────────────
    if needs_quality_picker(platform):
        await handle_quality_picker(update, context, platform, target)
        return

    # ── Auto-best (TikTok, Instagram) ─────────────────────────────────────────
    await handle_auto_download(update, context, platform, target)


def _build_snap_caption(
    username: str,
    index: int,
    total: int,
    timestamp: int,
    tz: tzinfo | None = None,
) -> str:
    """
    Build the three-line caption attached to each Snapchat story item.

    Format:
        👻 @username
        N of M
        YYYY-MM-DD HH:MMam/pm

    `index` is the snap's `snapIndex` from Snapchat (0-based), shown to
    the user as `index+1` so gaps (failed downloads) are visible —
    matches what they would see in the Snapchat app.

    `timestamp` is Unix seconds when the snap was posted. Rendered in
    `tz` (default: the configured display timezone, TZ env var). If 0
    (Snapchat didn't return a timestamp), the date line is omitted rather
    than showing a bogus 1970-01-01 value.
    """
    lines = [f"👻 @{username}", f"{index + 1} of {total}"]
    if timestamp > 0:
        when = datetime.fromtimestamp(timestamp, tz=tz or SETTINGS.display_tz)
        # 12-hour clock with lowercase am/pm suffix:
        #   "2026-04-25 01:56pm"
        date_part = when.strftime("%Y-%m-%d %I:%M")
        ampm = when.strftime("%p").lower()
        lines.append(f"{date_part}{ampm}")
    return "\n".join(lines)


def _snapchat_grid_caption(username: str, total: int) -> str:
    return (
        f"👻 *@{escape_markdown(username)}* — {total} snap(s)\n"
        f"Tap a number to download, or ⭐ for all."
    )


async def handle_snapchat(
    update: Update, context: ContextTypes.DEFAULT_TYPE, username: str
) -> None:
    """
    v0.1.8: instead of auto-downloading every snap, fetch the story
    listing and present a numbered grid + inline buttons. The user
    picks which snap(s) to download.

    Flow:
      1. Scrape story metadata (URLs + thumbnails) — no media downloaded yet.
      2. Build the page-0 grid PNG from Snapchat's `mediaPreviewUrl` thumbs.
      3. Send the grid as a photo with inline buttons numbered 1..N for
         this page, plus pagination (if >1 page) and "Download all".
      4. The CallbackQuery handler `handle_snapchat_callback` reacts to
         taps and either re-renders a different page or downloads.

    Session state lives in `context.bot_data["snapchat_sessions"][key]`
    keyed by user_id + message_id so concurrent users don't collide.
    """
    user_id = update.effective_user.id
    status = None
    try:
        status = await update.message.reply_text(
            f"👻 Fetching stories for *@{escape_markdown(username)}*...",
            parse_mode=ParseMode.MARKDOWN,
        )

        # The scrape launches Chromium — the heaviest job the bot runs.
        async with LIMITER.slot(
            user_id, status, resume_text=f"👻 Fetching stories for @{username}..."
        ):
            media_items = await fetch_snapchat_stories(username)
            total = len(media_items)
            await status.edit_text(
                f"🖼 Building preview grid for {total} snap(s)..."
            )

            # Build page 0 of the grid.
            png, page_count, _ = await build_story_grid(media_items, page=0)

        # Store session. Same `bot_data` pattern as the quality picker,
        # but keyed under its own namespace so the two don't clash.
        sessions = context.bot_data.setdefault("snapchat_sessions", {})
        # Purge stale sessions opportunistically (no background task).
        _purge_expired_snapchat_sessions(sessions)

        key = f"sc_{user_id}_{update.message.message_id}"
        sessions[key] = {
            "username": username,
            "owner_id": user_id,
            "media_items": media_items,
            "created_at": time.time(),
            # True while a download from this picker is running, so the
            # expiry watchdog doesn't delete the grid mid-download.
            "busy": False,
            # Tracks which snap indices (0-based) the user has already
            # downloaded in this session. Used to mark them with ✅ in
            # the keyboard so it's obvious what's been grabbed.
            "picked": set(),
        }

        markup = _build_grid_keyboard(
            key=key, page=0, page_count=page_count, total=total
        )

        # Send the grid as a photo. The status "Building..." message is
        # deleted on success to keep the chat tidy.
        grid_msg = await update.message.reply_photo(
            photo=png,
            caption=_snapchat_grid_caption(username, total),
            reply_markup=markup,
            parse_mode=ParseMode.MARKDOWN,
        )
        await status.delete()

        # Track the grid message so the expiry watchdog can delete it,
        # then start the watchdog for this session.
        sessions[key]["grid_message"] = grid_msg
        context.application.create_task(
            _expire_snapchat_session(context, key)
        )

    except UserBusyError:
        await _safe_edit(status, BUSY_TEXT)
    except (ValueError, RuntimeError) as e:
        if status is not None:
            await _safe_edit(status, f"❌ {e}")
        else:
            await update.message.reply_text(f"❌ {e}")
    except Exception:
        logger.exception(f"Unexpected error in handle_snapchat for @{username}")
        msg = "❌ An unexpected error occurred. Please try again."
        try:
            if status is not None:
                await status.edit_text(msg)
            else:
                await update.message.reply_text(msg)
        except TelegramError:
            pass


def _purge_expired_snapchat_sessions(sessions: dict) -> None:
    """Drop idle sessions older than the TTL. Mutates the dict in place."""
    now = time.time()
    expired = [
        k for k, v in sessions.items()
        if not v.get("busy")
        and now - v.get("created_at", 0) > SNAPCHAT_PICKER_TTL_SECONDS
    ]
    for k in expired:
        sessions.pop(k, None)


async def _expire_snapchat_session(
    context: ContextTypes.DEFAULT_TYPE, key: str
) -> None:
    """
    Delete a picker grid once its TTL fully elapses.

    Sleeps until the session's deadline. Because each successful pick
    refreshes `created_at`, on waking we recompute the remaining time and
    re-sleep if the user has been active (or a download is still running).
    When the deadline has genuinely passed, drop the session and delete
    the grid message from the chat. Exits quietly if the session is
    already gone (Close / Download-all).
    """
    sessions = context.bot_data.get("snapchat_sessions", {})
    while True:
        session = sessions.get(key)
        if session is None:
            return  # closed / completed elsewhere
        if session.get("busy"):
            await asyncio.sleep(SNAPCHAT_PICKER_TTL_SECONDS)
            continue
        elapsed = time.time() - session.get("created_at", 0)
        remaining = SNAPCHAT_PICKER_TTL_SECONDS - elapsed
        if remaining <= 0:
            break
        await asyncio.sleep(remaining)

    session = sessions.pop(key, None)
    if session is None:
        return
    grid_msg = session.get("grid_message")
    if grid_msg is not None:
        try:
            await grid_msg.delete()
        except TelegramError:
            pass  # already deleted, or too old for the bot to delete


def _build_grid_keyboard(
    key: str,
    page: int,
    page_count: int,
    total: int,
    picked: set[int] | None = None,
) -> InlineKeyboardMarkup:
    """
    Build the inline keyboard for a grid page.

    Layout:
        [1] [2] [3] [4]
        [5] [6] [7] [8]
        [9] [10] [11] [12]
        [⬅️ Prev]  [N/M]  [Next ➡️]    (only if page_count > 1)
        [⭐ Download all]
        [❌ Close]

    Number buttons are 4-per-row. Already-downloaded snaps (in `picked`)
    get a ✅ prefix so the user can see at a glance what's been grabbed
    in this session — useful since the grid stays open after each
    single-snap pick (v0.1.9). Pagination omitted for single-page stories.
    """
    if picked is None:
        picked = set()

    start = page * GRID_PAGE_SIZE
    end = min(start + GRID_PAGE_SIZE, total)

    rows: list[list[InlineKeyboardButton]] = []
    # Number buttons, 4 per row.
    current_row: list[InlineKeyboardButton] = []
    for n in range(start + 1, end + 1):  # 1-based for display
        snap_idx = n - 1
        label = f"✅ {n}" if snap_idx in picked else str(n)
        current_row.append(
            InlineKeyboardButton(
                text=label,
                callback_data=f"sc|{key}|dl|{snap_idx}",  # 0-based snapIndex
            )
        )
        if len(current_row) == 4:
            rows.append(current_row)
            current_row = []
    if current_row:
        rows.append(current_row)

    # Pagination row.
    if page_count > 1:
        prev_data = (
            f"sc|{key}|page|{page - 1}" if page > 0 else "sc|noop"
        )
        next_data = (
            f"sc|{key}|page|{page + 1}" if page < page_count - 1 else "sc|noop"
        )
        rows.append([
            InlineKeyboardButton(
                "⬅️ Prev" if page > 0 else "·",
                callback_data=prev_data,
            ),
            InlineKeyboardButton(
                f"{page + 1}/{page_count}",
                callback_data="sc|noop",
            ),
            InlineKeyboardButton(
                "Next ➡️" if page < page_count - 1 else "·",
                callback_data=next_data,
            ),
        ])

    # Action rows.
    rows.append([
        InlineKeyboardButton(
            "⭐ Download all", callback_data=f"sc|{key}|all|"
        )
    ])
    rows.append([
        InlineKeyboardButton("❌ Close", callback_data=f"sc|{key}|cancel|")
    ])

    return InlineKeyboardMarkup(rows)


async def handle_snapchat_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    Handle taps on the Snapchat grid picker keyboard.

    Every path answers the callback query exactly once (Telegram rejects
    a second answer), so error alerts actually reach the user.
    """
    query = update.callback_query
    user = update.effective_user
    # Auth guard on every entry point: unauthorized users never receive
    # picker keyboards, but callback queries are still an independent
    # update type (e.g. in a group chat where an allowed user opened a
    # picker) and must be checked like any other handler.
    if user is None or not is_allowed(user.id):
        await _safe_answer(query, "Not authorized")
        return

    data = query.data or ""
    # "sc|noop" — disabled pagination edges, ignore silently.
    if data == "sc|noop":
        await _safe_answer(query)
        return

    try:
        _, key, action, arg = data.split("|", 3)
    except ValueError:
        await _safe_answer(query, "Invalid button")
        return

    sessions = context.bot_data.get("snapchat_sessions", {})
    _purge_expired_snapchat_sessions(sessions)
    session = sessions.get(key)

    if not session:
        # Session purged (timed out, restart, or already cancelled).
        await _safe_answer(query)
        try:
            await query.edit_message_caption(
                caption="⌛ Session expired. Send the username again.",
                reply_markup=None,
            )
        except TelegramError:
            pass
        return

    # Only the user who opened the picker may drive it (matters in groups).
    if session.get("owner_id") != user.id:
        await _safe_answer(
            query, "This menu belongs to another user.", show_alert=True
        )
        return

    username = session["username"]
    media_items = session["media_items"]
    total = len(media_items)

    if action == "cancel":
        if session.get("busy"):
            # Deleting the grid mid-download would orphan the progress
            # notices; the watchdog removes it once the job finishes.
            await _safe_answer(query, "Please wait for the current download to finish.")
            return
        await _safe_answer(query)
        sessions.pop(key, None)
        try:
            # Delete the grid message entirely on Close.
            await query.message.delete()
        except TelegramError:
            pass
        return

    if action == "page":
        try:
            new_page = int(arg)
        except ValueError:
            await _safe_answer(query, "Invalid button")
            return
        try:
            png, page_count, _ = await build_story_grid(media_items, page=new_page)
        except Exception:
            logger.exception("Failed to rebuild grid for page change")
            await _safe_answer(query, "Couldn't load that page", show_alert=True)
            return
        await _safe_answer(query)
        markup = _build_grid_keyboard(
            key=key,
            page=new_page,
            page_count=page_count,
            total=total,
            picked=session.get("picked", set()),
        )
        # `edit_message_media` replaces both the image and the keyboard.
        try:
            await query.edit_message_media(
                media=InputMediaPhoto(
                    media=png,
                    caption=_snapchat_grid_caption(username, total),
                    parse_mode=ParseMode.MARKDOWN,
                ),
                reply_markup=markup,
            )
        except TelegramError as e:
            logger.error(f"Failed to edit grid message: {e}")
        return

    if action not in ("dl", "all"):
        await _safe_answer(query, "Invalid button")
        return

    snap_idx = 0
    if action == "dl":
        try:
            snap_idx = int(arg)
        except ValueError:
            await _safe_answer(query, "Invalid button")
            return
        if not (0 <= snap_idx < total):
            await _safe_answer(query, "Out of range", show_alert=True)
            return

    if LIMITER.is_busy(user.id):
        await _safe_answer(query, BUSY_TEXT, show_alert=True)
        return
    await _safe_answer(query)

    session["busy"] = True
    try:
        async with LIMITER.slot(user.id):
            if action == "dl":
                success = await _download_and_send_single(
                    update, context, session, snap_idx
                )
            else:
                success = await _download_and_send_all(update, context, session)
    except UserBusyError:
        # Lost a race with another tap between the check and the slot.
        try:
            await query.message.reply_text(BUSY_TEXT)
        except TelegramError:
            pass
        return
    finally:
        session["busy"] = False
        # Activity (or a long download) restarts the idle TTL.
        session["created_at"] = time.time()

    if action == "dl":
        # v0.1.9: keep the picker open after a single-snap download so
        # the user can grab more snaps without re-requesting the story.
        # Mark the picked snap with ✅ in the keyboard if download
        # succeeded. The grid image itself doesn't change — only the
        # button labels — so we use edit_message_reply_markup (lighter
        # than edit_message_media, and avoids re-uploading the PNG).
        if success:
            session.setdefault("picked", set()).add(snap_idx)

            # Figure out which page the picked snap is on so we re-render
            # the keyboard for the current view (not page 0).
            current_page = snap_idx // GRID_PAGE_SIZE
            page_count = (total + GRID_PAGE_SIZE - 1) // GRID_PAGE_SIZE
            markup = _build_grid_keyboard(
                key=key,
                page=current_page,
                page_count=page_count,
                total=total,
                picked=session["picked"],
            )
            try:
                await query.edit_message_reply_markup(reply_markup=markup)
            except TelegramError as e:
                # Non-fatal: the download already worked, the user just
                # won't see the ✅ marker. Log and move on.
                logger.warning(f"Could not refresh picker keyboard: {e}")
        return

    # action == "all"
    if success:
        # "Download all" ends the session — delete the grid message
        # outright, same as Close. Editing the caption instead would
        # orphan the message: popping the session makes the expiry
        # watchdog bail early, and dropping the keyboard removes the
        # only manual delete path.
        sessions.pop(key, None)
        try:
            await query.message.delete()
        except TelegramError:
            pass
    # On failure the picker stays alive (TTL refreshed above) so the user
    # can retry or fall back to picking snaps individually.


async def _download_and_send_single(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict,
    snap_idx: int,
) -> bool:
    """
    Download one snap from the picker and send it as a follow-up message.

    Returns True on success (snap sent, or oversized-skipped), False on
    failure (download error or Telegram error). The caller uses the
    return value to decide whether to mark the snap with ✅ in the
    keyboard.
    """
    query = update.callback_query
    username = session["username"]
    media_items = session["media_items"]
    total = len(media_items)
    item = media_items[snap_idx]

    notice = await query.message.reply_text(
        f"⬇️ Downloading snap {snap_idx + 1} of {total}..."
    )

    file_path: str | None = None
    try:
        result = await download_one_snap(item, username, total)
        if not result:
            await notice.edit_text(f"❌ Failed to download snap {snap_idx + 1}.")
            return False
        file_path, media_type, index, total_out, timestamp = result

        file_size = os.path.getsize(file_path)
        if file_size > SETTINGS.max_file_size_bytes:
            await notice.edit_text(
                f"⚠️ Snap {snap_idx + 1} too large ({sizeof_fmt(file_size)}). "
                f"Max: {SETTINGS.max_file_size_mb}MB."
            )
            # Mark as "picked" anyway — the user got an answer about
            # this snap, even if it was "too big". Saves them from
            # tapping it again expecting different behaviour.
            return True

        caption = _build_snap_caption(username, index, total_out, timestamp)
        upload_timeout = _upload_read_timeout(file_size)
        with open(file_path, "rb") as f:
            if media_type == "video":
                await query.message.reply_video(
                    f, caption=caption, read_timeout=upload_timeout
                )
            else:
                await query.message.reply_photo(
                    f, caption=caption, read_timeout=upload_timeout
                )
        await notice.delete()
        return True

    except Exception:
        logger.exception(f"Failed to download single snap {snap_idx}")
        try:
            await notice.edit_text(
                f"❌ Failed to download snap {snap_idx + 1}."
            )
        except TelegramError:
            pass
        return False
    finally:
        if file_path:
            await cleanup_files(file_path)


async def _download_and_send_all(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict,
) -> bool:
    """
    Bulk download every snap in the story (mirrors pre-v0.1.8 behaviour).

    Returns True if the batch ran (even if individual items were skipped
    as oversized or failed to send), False only if nothing could be
    downloaded at all. The caller uses this to decide whether to tear the
    picker down or leave it up for a retry.
    """
    query = update.callback_query
    username = session["username"]
    media_items = session["media_items"]

    notice = await query.message.reply_text(
        f"⬇️ Downloading all {len(media_items)} snap(s)..."
    )
    downloaded: list[tuple[str, str, int, int, int]] = []
    try:
        downloaded = await download_story_media(media_items, username)
        if not downloaded:
            await notice.edit_text("❌ Could not download any story items.")
            return False

        await notice.edit_text(f"📤 Sending {len(downloaded)} item(s)...")

        for file_path, media_type, index, total, timestamp in downloaded:
            file_size = os.path.getsize(file_path)
            if file_size > SETTINGS.max_file_size_bytes:
                await query.message.reply_text(
                    f"⚠️ Skipped one item — too large ({sizeof_fmt(file_size)})."
                )
                continue
            caption = _build_snap_caption(username, index, total, timestamp)
            upload_timeout = _upload_read_timeout(file_size)
            try:
                with open(file_path, "rb") as f:
                    if media_type == "video":
                        await query.message.reply_video(
                            f, caption=caption, read_timeout=upload_timeout
                        )
                    else:
                        await query.message.reply_photo(
                            f, caption=caption, read_timeout=upload_timeout
                        )
            except TelegramError as e:
                logger.error(f"Failed to send story item: {e}")
                await query.message.reply_text("❌ Failed to send one item.")

        await notice.delete()
        return True
    except Exception:
        logger.exception("Failed bulk Snapchat download")
        try:
            await notice.edit_text("❌ An unexpected error occurred.")
        except TelegramError:
            pass
        return False
    finally:
        await cleanup_files(*[t[0] for t in downloaded])


def _purge_expired_pending(pending: dict) -> None:
    """Drop quality-picker entries untouched for longer than the TTL."""
    now = time.time()
    expired = [
        k for k, v in pending.items()
        if now - v.get("created_at", 0) > QUALITY_PICKER_TTL_SECONDS
    ]
    for k in expired:
        pending.pop(k, None)


async def handle_quality_picker(
    update: Update, context: ContextTypes.DEFAULT_TYPE, platform: str, url: str
) -> None:
    user_id = update.effective_user.id
    label = PLATFORM_LABELS[platform]
    status = await update.message.reply_text(
        f"🔍 Fetching available qualities from *{label}*...",
        parse_mode=ParseMode.MARKDOWN,
    )

    try:
        async with LIMITER.slot(
            user_id, status, resume_text=f"🔍 Fetching available qualities from {label}..."
        ):
            try:
                quality_options, title, duration = await fetch_formats(url)
            except UnsupportedMediaError as e:
                await _safe_edit(status, f"❌ {e}")
                return
            except Exception:
                logger.exception(f"Failed to fetch formats for {url}")
                await _safe_edit(
                    status,
                    "❌ Could not fetch video info. The URL may be invalid or unsupported.",
                )
                return

            if not quality_options:
                # No quality info — fall back to auto-best
                await _safe_edit(
                    status, "⬇️ No quality info found, downloading best available..."
                )
                try:
                    file_path, title = await download_media(url)
                    await _send_video(update, file_path, title, status)
                except UnsupportedMediaError as e:
                    await _safe_edit(status, f"❌ {e}")
                except Exception:
                    # Full details are in the log; don't echo internals
                    # (paths, URLs, extractor output) into the chat.
                    logger.exception(f"Fallback download failed for {url}")
                    await _safe_edit(
                        status, "❌ Download failed. Check bot logs for details."
                    )
                return
    except UserBusyError:
        await _safe_edit(status, BUSY_TEXT)
        return

    # Telegram callback_data has a 64-byte limit, so we can't fit the URL.
    # Store URL + title in bot_data keyed by user+message ID, and put just the
    # short key in callback_data.
    key = f"dl_{user_id}_{update.message.message_id}"
    pending = context.bot_data.setdefault("pending_downloads", {})
    _purge_expired_pending(pending)
    pending[key] = {
        "url": url,
        "title": title,
        "owner_id": user_id,
        # Callback data can be forged by a modified client, so the
        # callback only accepts format ids that were actually offered.
        "format_ids": {opt["format_id"] for opt in quality_options},
        "created_at": time.time(),
    }

    # Build inline keyboard
    buttons = []
    for opt in quality_options:
        size_str = sizeof_fmt(opt["filesize"])
        btn_label = f"{opt['label']} • {size_str}"
        callback_data = f"dl|{key}|{opt['format_id']}"
        buttons.append([InlineKeyboardButton(btn_label, callback_data=callback_data)])

    # Add "Best" option
    buttons.append([InlineKeyboardButton("⭐ Best available", callback_data=f"dl|{key}|best")])

    markup = InlineKeyboardMarkup(buttons)
    mins, secs = divmod(int(duration or 0), 60)
    duration_str = f"{mins}:{secs:02d}" if duration else "?"

    await status.edit_text(
        f"🎬 *{_display_title(title)}*\n⏱ Duration: `{duration_str}`\n\nSelect quality:",
        reply_markup=markup,
        parse_mode=ParseMode.MARKDOWN,
    )


async def handle_auto_download(
    update: Update, context: ContextTypes.DEFAULT_TYPE, platform: str, url: str
) -> None:
    label = PLATFORM_LABELS[platform]
    status = await update.message.reply_text(
        f"⬇️ Downloading from *{label}*...", parse_mode=ParseMode.MARKDOWN
    )

    try:
        async with LIMITER.slot(
            update.effective_user.id, status, resume_text=f"⬇️ Downloading from {label}..."
        ):
            file_path, title = await download_media(url)
            await _send_video(update, file_path, title, status)
    except UserBusyError:
        await _safe_edit(status, BUSY_TEXT)
    except UnsupportedMediaError as e:
        await _safe_edit(status, f"❌ {e}")
    except Exception:
        logger.exception(f"Auto download failed for {url}")
        await _safe_edit(status, "❌ Download failed. Check bot logs for details.")


async def handle_quality_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle quality picker button press."""
    query = update.callback_query
    user = update.effective_user
    # Auth guard on every entry point (see handle_snapchat_callback).
    if user is None or not is_allowed(user.id):
        await _safe_answer(query, "Not authorized")
        return

    try:
        _, key, format_id = (query.data or "").split("|", 2)
    except ValueError:
        await _safe_answer(query, "Invalid selection")
        return

    pending_all = context.bot_data.setdefault("pending_downloads", {})
    _purge_expired_pending(pending_all)
    pending = pending_all.get(key)
    if not pending:
        await _safe_answer(query)
        await _safe_edit(query.message, "❌ Session expired. Please send the link again.")
        return

    if pending.get("owner_id") != user.id:
        await _safe_answer(
            query, "This menu belongs to another user.", show_alert=True
        )
        return

    if format_id != "best" and format_id not in pending.get("format_ids", set()):
        logger.warning(f"User {user.id} sent an unknown format id: {format_id[:40]!r}")
        await _safe_answer(query, "Invalid selection", show_alert=True)
        return

    if LIMITER.is_busy(user.id):
        # Leave the menu in place so they can pick again once it's free.
        await _safe_answer(query, BUSY_TEXT, show_alert=True)
        return

    # Claim the entry before downloading so a double tap can't start a
    # second identical download.
    pending_all.pop(key, None)
    await _safe_answer(query)

    url = pending["url"]
    title = pending["title"]
    actual_format = None if format_id == "best" else format_id

    await _safe_edit(
        query.message,
        f"⬇️ Downloading *{_display_title(title)}*...",
        parse_mode=ParseMode.MARKDOWN,
    )

    try:
        async with LIMITER.slot(
            user.id,
            query.message,
            resume_text=f"⬇️ Downloading {truncate_text(title, TITLE_DISPLAY_LIMIT)}...",
        ):
            file_path, title = await download_media(url, actual_format)
            await _send_video(update, file_path, title, query.message)
    except UserBusyError:
        await _safe_edit(query.message, BUSY_TEXT)
    except UnsupportedMediaError as e:
        await _safe_edit(query.message, f"❌ {e}")
    except Exception:
        logger.exception(f"Quality download failed for {url}")
        await _safe_edit(query.message, "❌ Download failed. Check bot logs for details.")


async def _send_video(
    update: Update, file_path: str, title: str, status_msg: Message
) -> None:
    """Send downloaded video to user and clean up."""
    try:
        file_size = os.path.getsize(file_path)

        if file_size > SETTINGS.max_file_size_bytes:
            await _safe_edit(
                status_msg,
                f"⚠️ File too large to send ({sizeof_fmt(file_size)}). "
                f"Max allowed: {SETTINGS.max_file_size_mb}MB.",
            )
            return

        await _safe_edit(
            status_msg,
            f"📤 Uploading *{_display_title(title)}*...",
            parse_mode=ParseMode.MARKDOWN,
        )

        # Reply to the original message if available
        target = update.message or update.callback_query.message
        with open(file_path, "rb") as f:
            await target.reply_video(
                f,
                caption=_video_caption(title),
                supports_streaming=True,
                read_timeout=_upload_read_timeout(file_size),
            )

        try:
            await status_msg.delete()
        except TelegramError:
            pass

    except TelegramError as e:
        logger.error(f"Failed to send video: {e}")
        await _safe_edit(status_msg, "❌ Upload failed. Check bot logs for details.")
    finally:
        await cleanup_files(file_path)


# ── Global error handler ──────────────────────────────────────────────────────

async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Catch-all for exceptions that escape individual handlers.

    Without this, ptb's default behaviour is to log the exception under its
    own logger name (`telegram.ext.Application`) at ERROR level — but only
    a one-line summary, not the full traceback. We saw exactly that gap in
    v0.1.4: a Snapchat handler exception produced an error message in the
    user's Telegram client but left NO usable trace in `docker compose
    logs bot`. This handler ensures every unhandled exception is logged
    with full traceback under the `__main__` logger.
    """
    logger.exception("Unhandled exception in handler", exc_info=context.error)


# ── App bootstrap ─────────────────────────────────────────────────────────────

# New messages only: edited messages and channel posts carry no
# `update.message` / `effective_user` and used to crash the handlers.
NEW_MESSAGES = filters.UpdateType.MESSAGE
NEW_TEXT_MESSAGES = NEW_MESSAGES & filters.TEXT & ~filters.COMMAND

def main() -> None:
    global SETTINGS, LIMITER

    setup_logging(LOG_DIR)
    try:
        SETTINGS = load_settings()
    except ConfigError as e:
        logger.error(f"Configuration error: {e}")
        raise SystemExit(1)

    LIMITER = JobLimiter(SETTINGS.max_concurrent_downloads)
    logger.info(f"Display timezone: {SETTINGS.display_tz}")
    logger.info(f"Max concurrent downloads: {SETTINGS.max_concurrent_downloads}")
    if not SETTINGS.allowed_users:
        logger.warning(
            "ALLOWED_USERS is empty — the bot is open to every Telegram user."
        )

    # Updates are handled concurrently; JobLimiter bounds the heavy work.
    builder = (
        Application.builder()
        .token(SETTINGS.bot_token)
        .concurrent_updates(True)
    )

    if SETTINGS.local_api_url:
        builder = builder.base_url(f"{SETTINGS.local_api_url}/bot")
        builder = builder.base_file_url(f"{SETTINGS.local_api_url}/file/bot")
        logger.info(f"Using local Bot API: {SETTINGS.local_api_url}")

    app = builder.build()

    app.add_handler(CommandHandler("start", cmd_start, filters=NEW_MESSAGES))
    app.add_handler(CommandHandler("help", cmd_help, filters=NEW_MESSAGES))
    app.add_handler(CallbackQueryHandler(handle_quality_callback, pattern=r"^dl\|"))
    app.add_handler(CallbackQueryHandler(handle_snapchat_callback, pattern=r"^sc\|"))
    app.add_handler(MessageHandler(NEW_TEXT_MESSAGES, handle_message))
    app.add_error_handler(on_error)

    logger.info(f"Bot started (media-dl-bot v{__version__}).")
    app.run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY])


if __name__ == "__main__":
    main()
