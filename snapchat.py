"""
Snapchat public-profile story scraper (Playwright + aiohttp).

Snapchat moved away from `story.snapchat.com/<username>`. Public profiles
now live at `snapchat.com/@<username>` (and `snapchat.com/add/<username>`,
which redirects to the same page).

The page is a Next.js app. Since late 2026 it uses the App Router: the
data arrives as a React Server Components "flight" stream, pushed in
chunks through `self.__next_f.push([1, "<text>"])`. Joined, the stream is
newline-separated rows (`<hex id>:<payload>`), most of them JSON. The
active story is the dict holding an `entry` whose `playback.kind` is
"story" (verified against live profiles, 2026-12):

    {"entry": {"id": "...", "href": "/@user/...",
               "playback": {"kind": "story",
                            "sequence": {"items": [
                                {"kind": "video", "id": "...",
                                 "src": "https://cf-st.sc-cdn.net/...",   -- full mp4
                                 "posterSrc": "https://..."},             -- story cover, NOT this snap
                                ...]},
                            "title": "...", "dateMs": 1797173958998}},
     "openAtSnapId": ..., "profilePath": "/@user"}

Highlights and Spotlight appear under `panel` items with their own
`playback` (no `entry` wrapper) and are deliberately ignored. Snaps no
longer carry a per-snap timestamp, and every item observed so far is a
video (photo snaps are served as short mp4s). `activeStory.snapCount`
counts follower-only snaps too, so it can exceed the public item count.

Older pages embedded a `__NEXT_DATA__` JSON block instead (Pages Router).
That path is kept as a fallback in case Snapchat serves it again. Each
item in its `snapList` looks like:
    {
        "snapIndex": 0,
        "snapMediaType": 1,                       # integer enum: 0=IMAGE, 1=VIDEO
        "timestampInSec": {"value": "1729105273"},  # nested; sometimes int/absent
        "snapUrls": {
            "mediaUrl": "https://cf-st.sc-cdn.net/...",       -- real media file
            "mediaPreviewUrl": {"value": "https://..."},       -- 256px thumbnail
            "overlayUrl": null,
            "attachmentUrl": null
        }
    }
"""

import asyncio
import io
import json
import logging
import os
import re
import tempfile
import uuid
from contextlib import asynccontextmanager
from typing import AsyncIterator, NamedTuple
from urllib.parse import urljoin, urlparse
import aiohttp
import aiofiles
from PIL import Image, ImageDraw, ImageFont
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright

from utils import (
    get_downloads_dir,
    get_max_file_size_bytes,
    cleanup_stale_downloads,
)

logger = logging.getLogger(__name__)

# Try @username first (current canonical), fall back to /add/username (legacy
# but still valid as a redirect target).
PROFILE_URL_PATTERNS = (
    "https://www.snapchat.com/@{username}",
    "https://www.snapchat.com/add/{username}",
)
TIMEOUT_MS = 30_000


# Hosts Snapchat serves story media/thumbnails from, verified against live
# __NEXT_DATA__ on multiple profile types (2026-07): media and preview URLs
# all point at *.sc-cdn.net (bolt-gcdn, cf-st). snapchat.com is included as
# a safety margin for first-party-hosted assets. Anything else scraped out
# of the page JSON is refused — SSRF defense in case the schema is ever
# spoofed or changed to point at internal/metadata addresses.
_ALLOWED_MEDIA_HOST_SUFFIXES = (".sc-cdn.net", ".snapchat.com")
_ALLOWED_MEDIA_HOSTS = {"sc-cdn.net", "snapchat.com"}


def _is_allowed_media_url(url: str) -> bool:
    """True if the URL is https on a known Snapchat media host."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme != "https":
        return False
    host = parsed.hostname or ""
    return host in _ALLOWED_MEDIA_HOSTS or host.endswith(
        _ALLOWED_MEDIA_HOST_SUFFIXES
    )


# Redirects are followed manually so every hop is re-checked against the
# allowlist above — aiohttp's automatic redirect handling would happily
# follow an allowlisted CDN URL to an internal address (SSRF bypass).
MAX_REDIRECTS = 5
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}

# Grid thumbnails are ~256px images, normally tens of KB. Anything far
# beyond these limits is not a real thumbnail: the byte cap bounds memory
# for the download, the pixel cap blocks decompression bombs (a tiny file
# that declares enormous dimensions) before Pillow decodes it.
MAX_THUMBNAIL_BYTES = 5 * 1024 * 1024
MAX_THUMBNAIL_PIXELS = 4096 * 4096

# Most snaps no longer come with a poster image, so the grid thumbnail is
# taken from the first frame of the snap's own video (ffmpeg). Snap videos
# observed are 0.05–1.1 MB; the cap only stops a pathological download.
# Temp files live on the container's tmpfs /tmp (RAM, counted against the
# memory limit), hence the small concurrency.
MAX_PREVIEW_VIDEO_BYTES = 25 * 1024 * 1024
FFMPEG_TIMEOUT_SECONDS = 20
PREVIEW_FRAME_CONCURRENCY = 3


def _resolve_redirect(current_url: str, location: str | None) -> str | None:
    """
    Resolve a redirect Location against the current URL and return it
    only if the target is itself an allowlisted media URL; else None.
    """
    if not location:
        return None
    target = urljoin(current_url, location)
    return target if _is_allowed_media_url(target) else None


class MediaFetchError(Exception):
    """A media/thumbnail URL could not be fetched safely."""


@asynccontextmanager
async def _open_media(
    session: "aiohttp.ClientSession", url: str, timeout_seconds: float
) -> AsyncIterator["aiohttp.ClientResponse"]:
    """
    GET an allowlisted media URL, following redirects manually so each
    hop is validated. Yields the final response (any status except a
    redirect). Raises MediaFetchError for a disallowed URL or hop, or
    too many redirects.
    """
    if not _is_allowed_media_url(url):
        raise MediaFetchError(f"refusing non-allowlisted URL {url[:100]}")
    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    for _ in range(MAX_REDIRECTS + 1):
        async with session.get(url, timeout=timeout, allow_redirects=False) as resp:
            if resp.status not in _REDIRECT_STATUSES:
                yield resp
                return
            next_url = _resolve_redirect(url, resp.headers.get("Location"))
        if next_url is None:
            raise MediaFetchError(
                f"refusing redirect from {url[:100]} to a non-allowlisted host"
            )
        url = next_url
    raise MediaFetchError(f"too many redirects for {url[:100]}")


def _classify_snap(snap: dict) -> str:
    """
    Determine if a snap is video or photo from `snapMediaType`.

    Verified enum (against snapchat.com/@<username> __NEXT_DATA__ on
    multiple profile types):
      0 = IMAGE / photo
      1 = VIDEO

    Unknown enum values fall back to "video" since most modern stories
    are video — and we log so the mapping can be extended if Snapchat
    introduces new types.
    """
    media_type = snap.get("snapMediaType")
    if media_type == 0:
        return "photo"
    if media_type == 1:
        return "video"
    logger.warning(
        f"Unknown snapMediaType={media_type!r} — defaulting to video"
    )
    return "video"


def _extract_stories_from_next_data(data: dict) -> list[dict]:
    """
    Read the active 24-hour story list from Snapchat's __NEXT_DATA__.

    Verified path (v0.1.6):
        data["props"]["pageProps"]["story"]["snapList"]

    Each item:
        {
            "snapIndex": 0,
            "snapMediaType": 1,                  # 0=IMAGE, 1=VIDEO
            "snapUrls": {
                "mediaUrl": "https://cf-st.sc-cdn.net/...",
                "mediaPreviewUrl": {"value": "..."},  # 256px thumbnail
                "overlayUrl": null,
                "attachmentUrl": null
            },
            ...
        }

    Returns items shaped for download_story_media:
        [{ "url": str, "type": "video"|"photo", "index": int }, ...]

    Notes on what we deliberately skip:
      - `pageProps.curatedHighlights[*].snapList` and
        `pageProps.spotlightHighlights[*].snapList` — these are durable
        saved content, not 24-hour stories. Out of scope.
      - `mediaPreviewUrl` — that's a 256px thumbnail; we want the full
        media URL.
    """
    page_props = data.get("props", {}).get("pageProps", {})
    story = page_props.get("story")

    if not isinstance(story, dict):
        logger.warning(
            f"Snapchat: pageProps.story is missing or wrong type "
            f"({type(story).__name__}). Schema may have changed."
        )
        return []

    snap_list = story.get("snapList")
    if not isinstance(snap_list, list):
        logger.warning(
            f"Snapchat: pageProps.story.snapList is missing or wrong type "
            f"({type(snap_list).__name__}). Schema may have changed."
        )
        return []

    logger.info(f"Snapchat: pageProps.story.snapList has {len(snap_list)} items")

    items: list[dict] = []
    for snap in snap_list:
        if not isinstance(snap, dict):
            continue

        snap_urls = snap.get("snapUrls")
        if not isinstance(snap_urls, dict):
            continue

        media_url = snap_urls.get("mediaUrl")
        if not isinstance(media_url, str):
            continue
        if not _is_allowed_media_url(media_url):
            # Log it — either the schema changed (new CDN host to add to
            # the allowlist) or something is feeding us hostile URLs.
            logger.warning(
                f"Snapchat: refusing mediaUrl on non-allowlisted host: "
                f"{media_url[:100]}"
            )
            continue

        # `timestampInSec` is a nested {"value": "<unix_seconds_string>"}.
        # Defensive parse — Snapchat occasionally returns it as a plain
        # int or omits it entirely on older snaps.
        ts_raw = snap.get("timestampInSec")
        timestamp = 0
        if isinstance(ts_raw, dict):
            try:
                timestamp = int(ts_raw.get("value", 0))
            except (TypeError, ValueError):
                timestamp = 0
        elif isinstance(ts_raw, (int, str)):
            try:
                timestamp = int(ts_raw)
            except (TypeError, ValueError):
                timestamp = 0

        # 256px thumbnail used for the grid preview. Nested as
        # {"value": "https://..."} in the schema; missing on rare snaps
        # (we fall back to the full media URL if absent, which works but
        # downloads the entire video for one frame — acceptable as
        # a last resort).
        preview_node = snap_urls.get("mediaPreviewUrl")
        preview_url = ""
        if isinstance(preview_node, dict):
            value = preview_node.get("value")
            if isinstance(value, str) and _is_allowed_media_url(value):
                preview_url = value
        elif isinstance(preview_node, str) and _is_allowed_media_url(
            preview_node
        ):
            preview_url = preview_node

        # `snapIndex` flows into the download filename and captions, so
        # coerce it to int like every other scraped field gets validated —
        # a non-numeric value from a changed/hostile schema must not reach
        # a filesystem path. Fall back to the running position.
        try:
            index = int(snap.get("snapIndex"))
        except (TypeError, ValueError):
            index = len(items)

        items.append({
            "url": media_url,
            "preview_url": preview_url,
            "type": _classify_snap(snap),
            "index": index,
            "timestamp": timestamp,
        })

    return items


_FLIGHT_ROW_ID = re.compile(r"[0-9a-f]+")


def _flight_rows(chunks: list) -> list:
    """
    Parse the JSON rows of a Next.js App Router flight stream.

    `chunks` are the string payloads of the `self.__next_f.push([1, s])`
    calls, in order. A row can be split across pushes, so they are joined
    before splitting into `<hex id>:<payload>` lines. Non-JSON rows (module
    references, text chunks) are skipped — only JSON payloads carry data.
    """
    flight = "".join(c for c in chunks if isinstance(c, str))
    rows = []
    for line in flight.split("\n"):
        row_id, sep, payload = line.partition(":")
        if not sep or not _FLIGHT_ROW_ID.fullmatch(row_id):
            continue
        if payload[:1] not in ("[", "{"):
            continue
        try:
            rows.append(json.loads(payload))
        except json.JSONDecodeError:
            continue
    return rows


def _find_active_story_playback(rows: list) -> dict | None:
    """
    Find the active story's `playback` object in parsed flight rows.

    It's the `playback` under an `entry` key with `kind == "story"`.
    Highlight/Spotlight players sit directly on panel items (no `entry`
    wrapper), so they are never matched. Iterative walk: the rows are
    deeply nested React trees.
    """
    stack = list(rows)
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            entry = node.get("entry")
            if isinstance(entry, dict):
                playback = entry.get("playback")
                if isinstance(playback, dict) and playback.get("kind") == "story":
                    return playback
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return None


_SNAP_COUNT_RE = re.compile(
    r'"activeStory"\s*:\s*\{[^{}]*"snapCount"\s*:\s*(\d+)'
)


def _extract_stories_from_flight(chunks: list) -> list[dict] | None:
    """
    Read the active story from an App Router flight stream.

    Returns items shaped like `_extract_stories_from_next_data`'s:
        [{ url, preview_url, type, index, timestamp }, ...]
    `timestamp` is always 0 — the new payload has no per-snap time, and
    the caption builder omits the date line for 0.

    Returns None if the stream has no story player at all (profile with
    no active story, or the schema changed again) and [] if a player was
    found but none of its items were usable.
    """
    flight = "".join(c for c in chunks if isinstance(c, str))
    playback = _find_active_story_playback(_flight_rows(chunks))

    count_match = _SNAP_COUNT_RE.search(flight)
    page_snap_count = int(count_match.group(1)) if count_match else None

    if playback is None:
        logger.info(
            "Snapchat: flight data has no active story player "
            f"(page snapCount={page_snap_count})"
        )
        return None

    sequence = playback.get("sequence")
    raw_items = sequence.get("items") if isinstance(sequence, dict) else None
    if not isinstance(raw_items, list):
        logger.warning(
            "Snapchat: story player has no sequence.items list. Schema may "
            "have changed."
        )
        return []

    items: list[dict] = []
    for position, raw in enumerate(raw_items):
        if not isinstance(raw, dict):
            logger.warning(
                f"Snapchat: dropping story item {position}: not an object "
                f"({type(raw).__name__})"
            )
            continue
        src = raw.get("src")
        if not isinstance(src, str):
            logger.warning(
                f"Snapchat: dropping story item {position}: no src "
                f"(keys: {sorted(raw.keys())})"
            )
            continue
        if not _is_allowed_media_url(src):
            logger.warning(
                f"Snapchat: refusing src on non-allowlisted host: {src[:100]}"
            )
            continue

        # `posterSrc` is ignored: where present it's the story cover (the
        # newest snap, possibly follower-only), not this item's own frame.
        # Grid thumbnails come from each snap's first frame instead.
        kind = raw.get("kind")
        if kind == "video":
            media_type = "video"
        elif kind in ("image", "photo"):
            media_type = "photo"
        else:
            logger.warning(
                f"Snapchat: unknown story item kind={kind!r} — "
                f"treating as video"
            )
            media_type = "video"

        items.append({
            "url": src,
            "preview_url": "",
            "type": media_type,
            # Position in the public sequence. The old snapIndex is gone;
            # follower-only snaps are simply absent, not gaps.
            "index": position,
            "timestamp": 0,
        })

    logger.info(
        f"Snapchat: story player has {len(raw_items)} items, kept "
        f"{len(items)} (page snapCount={page_snap_count}; follower-only "
        f"snaps are not public)"
    )
    return items


# Each flight chunk is an inline `<script>self.__next_f.push([1,"..."])
# </script>` in the server HTML. Next.js escapes `</script` inside the
# payload, so the first `)</script>` closes the call.
_FLIGHT_PUSH_RE = re.compile(
    r"self\.__next_f\.push\((\[.*?\])\)</script>", re.S
)


def _flight_chunks_from_html(html: str) -> list[str]:
    """
    Extract the flight-stream text chunks from the server-rendered HTML.

    This is the primary source. The live `self.__next_f` array can't be
    trusted: once Next.js hydrates the page it consumes the array, so on a
    slow load it was already empty when we read it and every story came
    back as "no active stories" (the same profile worked on a fast load).
    The HTML as served never changes after the fact.
    """
    chunks: list[str] = []
    for match in _FLIGHT_PUSH_RE.finditer(html or ""):
        try:
            entry = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if (
            isinstance(entry, list)
            and len(entry) >= 2
            and entry[0] == 1
            and isinstance(entry[1], str)
        ):
            chunks.append(entry[1])
    return chunks


# Fallback: the flight chunks Next.js left in `self.__next_f`. Only type-1
# entries carry the stream text; the others are bootstrap markers. May be
# empty once the page has hydrated — see _flight_chunks_from_html.
_READ_FLIGHT_JS = """
() => (self.__next_f || [])
    .filter(e => Array.isArray(e) && e[0] === 1 && typeof e[1] === 'string')
    .map(e => e[1])
"""

_READ_NEXT_DATA_JS = """
() => {
    const el = document.getElementById('__NEXT_DATA__');
    return el ? el.textContent : null;
}
"""


class PageStories(NamedTuple):
    """What a profile page told us about its story."""

    # None: page format not recognised (worth trying the other URL pattern).
    # []: understood, but no usable story items.
    items: list[dict] | None
    # Snapchat's own `activeStory.snapCount`, which also counts
    # follower-only snaps. None when the page doesn't show it.
    snap_count: int | None = None
    # True when the page had a public story player, even if none of its
    # items could be used.
    player_found: bool = False


def _page_snap_count(chunks: list) -> int | None:
    """Snapchat's own snap count for the active story, if the page has one."""
    flight = "".join(c for c in chunks if isinstance(c, str))
    match = _SNAP_COUNT_RE.search(flight)
    return int(match.group(1)) if match else None


async def _read_page_stories(page, profile_url: str, response=None) -> PageStories:
    """
    Extract story items from a loaded profile page.

    Tries the App Router flight stream first — read from the server HTML
    (`response`), falling back to the live `self.__next_f` array — then the
    legacy `__NEXT_DATA__` block. `items` is None when neither format is
    present (unrecognised page — worth trying the other URL pattern), []
    when the page was understood but has no usable story items.
    """
    chunks: list[str] = []
    source = "page HTML"
    if response is not None:
        try:
            chunks = _flight_chunks_from_html(await response.text())
        except Exception as e:
            logger.warning(
                f"Snapchat: could not read page HTML at {profile_url}: {e}"
            )
    if not chunks:
        source = "live page"
        chunks = await page.evaluate(_READ_FLIGHT_JS) or []

    snap_count = _page_snap_count(chunks) if chunks else None
    if chunks:
        logger.info(
            f"Snapchat: {len(chunks)} flight chunks "
            f"({sum(len(c) for c in chunks)} chars, from {source}) at "
            f"{profile_url}"
        )
        items = _extract_stories_from_flight(chunks)
        if items is not None:
            return PageStories(items, snap_count, player_found=True)

    next_data_raw = await page.evaluate(_READ_NEXT_DATA_JS)
    if next_data_raw:
        logger.info(
            f"Snapchat: __NEXT_DATA__ size = {len(next_data_raw)} chars"
        )
        try:
            data = json.loads(next_data_raw)
        except json.JSONDecodeError as e:
            logger.warning(
                f"Snapchat: could not parse __NEXT_DATA__ at {profile_url}: {e}"
            )
            return PageStories(None)
        items = _extract_stories_from_next_data(data)
        return PageStories(items, None, player_found=bool(items))

    if chunks:
        # Flight data present but no story player: the profile exists and
        # has no public story right now (or only follower-only snaps).
        return PageStories([], snap_count, player_found=False)

    logger.warning(
        f"Snapchat: no flight data or __NEXT_DATA__ at {profile_url}. "
        f"Schema may have changed."
    )
    return PageStories(None)


def _stories_error(
    username: str,
    *,
    found_profile: bool,
    recognised: bool,
    items: list[dict],
    snap_count: int | None,
    player_found: bool,
) -> Exception | None:
    """
    The error to show when a scrape produced no snaps, or None if it did.

    ValueError for answers about the account (shown as-is to the user);
    RuntimeError when the bot couldn't read Snapchat's page.
    """
    if not found_profile:
        return ValueError(
            f"Snapchat account '{username}' not found. Check the spelling — "
            f"it may also have been deleted or renamed."
        )
    if not recognised:
        return RuntimeError(
            f"Couldn't read Snapchat's page for '{username}'. Snapchat may "
            f"have changed it, so the bot needs an update. Check bot logs."
        )
    if items:
        return None
    if player_found:
        # A public story was there, but none of its snaps could be used.
        return RuntimeError(
            f"Couldn't read the story of '{username}'. Snapchat may have "
            f"changed its page, so the bot needs an update. Check bot logs."
        )
    if snap_count:
        return ValueError(
            f"'{username}' has a story ({snap_count} snap(s)), but none of "
            f"it is public — it looks followers-only, so the bot can't see it."
        )
    return ValueError(
        f"'{username}' has no public story right now (nothing posted in the "
        f"last 24 hours)."
    )


async def _goto_with_retry(page, url: str):
    """
    Load `url`, retrying once if the load timed out or the network failed
    (`net::ERR_...`). Any other error, or a second failure, is raised.
    """
    for attempt in (1, 2):
        try:
            return await page.goto(
                url, timeout=TIMEOUT_MS, wait_until="domcontentloaded"
            )
        except Exception as e:
            transient = isinstance(e, PlaywrightTimeoutError) or "net::ERR_" in str(e)
            if attempt == 1 and transient:
                logger.warning(
                    f"Snapchat: loading {url} failed ({e}); retrying once"
                )
                await asyncio.sleep(2)
                continue
            raise


async def fetch_snapchat_stories(username: str) -> list[dict]:
    """
    Scrape active public stories for a Snapchat username.

    Returns a list of dicts, one per snap:
        { url, preview_url, type, index, timestamp }
    Raises ValueError for answers about the account (not found, no public
    story right now, followers-only story) and RuntimeError when the page
    couldn't be read or scraping failed. See _stories_error.
    """
    logger.info(f"Snapchat: starting scrape for @{username}")
    media_items: list[dict] = []
    found_profile = False
    recognised = False
    snap_count: int | None = None
    player_found = False

    try:
        async with async_playwright() as pw:
            # No --no-sandbox: the container runs as non-root (pwuser) and
            # docker-compose loads seccomp_profile.json, which permits the
            # user-namespace syscalls Chromium's own sandbox needs. Untrusted
            # page content is rendered here, so the sandbox must stay on.
            browser = await pw.chromium.launch(headless=True)
            try:
                context = await browser.new_context(
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/120.0.0.0 Safari/537.36"
                    ),
                    viewport={"width": 1280, "height": 1800},
                )
                page = await context.new_page()

                for pattern in PROFILE_URL_PATTERNS:
                    profile_url = pattern.format(username=username)
                    logger.info(f"Snapchat: trying {profile_url}")
                    try:
                        response = await _goto_with_retry(page, profile_url)
                    except Exception as e:
                        logger.warning(
                            f"Snapchat: page.goto failed for {profile_url}: {e}"
                        )
                        continue

                    status_code = response.status if response else None
                    logger.info(
                        f"Snapchat: {profile_url} returned HTTP {status_code}"
                    )

                    if response and response.status == 404:
                        # Profile doesn't exist on this URL pattern — try
                        # the next.
                        continue

                    found_profile = True

                    result = await _read_page_stories(
                        page, profile_url, response
                    )
                    if result.items is None:
                        # Page format not recognised — try the other URL
                        # pattern before giving up.
                        continue

                    recognised = True
                    media_items = result.items
                    snap_count = result.snap_count
                    player_found = result.player_found
                    if media_items:
                        logger.info(
                            f"Snapchat: found {len(media_items)} active "
                            f"stories for @{username}"
                        )
                        # Success — no need to try the other URL pattern.
                        break
                    # Page loaded but no snapList → user has no active
                    # stories. Don't try the fallback pattern; the answer
                    # is the same.
                    logger.info(
                        f"Snapchat: no stories extracted at {profile_url}; "
                        f"not falling through to other URL patterns"
                    )
                    break

            finally:
                await browser.close()
    except Exception:
        # Re-raise as RuntimeError so the caller's `except (ValueError,
        # RuntimeError)` branch catches it cleanly. Full traceback is
        # already logged by main.py's global error handler if this leaks.
        logger.exception(f"Snapchat: scraping crashed for @{username}")
        raise RuntimeError(
            f"Snapchat scraping failed for '{username}'. Check bot logs "
            f"for details."
        )

    error = _stories_error(
        username,
        found_profile=found_profile,
        recognised=recognised,
        items=media_items,
        snap_count=snap_count,
        player_found=player_found,
    )
    if error is not None:
        raise error

    return media_items


_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.snapchat.com/",
}


async def _download_single_snap(
    session: "aiohttp.ClientSession",
    item: dict,
    username: str,
    total: int,
) -> tuple[str, str, int, int, int] | None:
    """
    Download one snap. Returns the result tuple or None on failure.

    Extracted into its own function so the per-snap picker (v0.1.8) and
    the bulk "download all" path can share the same logic.
    """
    url = item["url"]
    media_type = item["type"]
    index = item["index"]
    timestamp = item.get("timestamp", 0)
    ext = "mp4" if media_type == "video" else "jpg"

    downloads_dir = get_downloads_dir()
    # Include media_type in filename: video and photo can share an index.
    # The uuid prefix makes the path unique per download (same pattern as
    # downloader.py): without it, concurrent requests for the same
    # username collide on one path, and cleanup_files() in one request's
    # `finally` can delete the file another request is still sending.
    unique = uuid.uuid4().hex[:8]
    filename = (
        downloads_dir / f"snap_{unique}_{username}_{media_type}_{index}.{ext}"
    )

    max_bytes = get_max_file_size_bytes()
    try:
        async with _open_media(session, url, timeout_seconds=60) as resp:
            if resp.status != 200:
                logger.warning(
                    f"Failed to download story item {index}: "
                    f"HTTP {resp.status}"
                )
                return None
            # Size cap, enforced twice: declared length up front, then
            # actual bytes while streaming (servers can omit or lie about
            # Content-Length). Disk-fill guard — oversized snaps could
            # never be sent to Telegram anyway.
            if resp.content_length and resp.content_length > max_bytes:
                logger.warning(
                    f"Skipping story item {index}: declared size "
                    f"{resp.content_length} exceeds cap {max_bytes}"
                )
                return None
            written = 0
            async with aiofiles.open(filename, "wb") as f:
                async for chunk in resp.content.iter_chunked(1024 * 64):
                    written += len(chunk)
                    if written > max_bytes:
                        logger.warning(
                            f"Aborting story item {index}: stream exceeded "
                            f"cap {max_bytes}"
                        )
                        try:
                            filename.unlink(missing_ok=True)
                        except OSError:
                            pass
                        return None
                    await f.write(chunk)
        logger.debug(f"Downloaded story item {index}: {filename}")
        return (str(filename), media_type, index, total, timestamp)
    except Exception as e:
        logger.warning(f"Failed to download story item {index}: {e}")
        # Don't leave a partial file behind for the stale sweep to find.
        try:
            filename.unlink(missing_ok=True)
        except OSError:
            pass
        return None


async def download_one_snap(
    item: dict, username: str, total: int
) -> tuple[str, str, int, int, int] | None:
    """
    Download a single snap. Used by the v0.1.8 grid picker after the
    user taps a number button.

    `total` is passed in (not derived from the single item) so the
    caption can read "3 of 7" using the original story length, not
    "3 of 1".
    """
    cleanup_stale_downloads()
    async with aiohttp.ClientSession(headers=_HTTP_HEADERS) as session:
        return await _download_single_snap(session, item, username, total)


async def download_story_media(
    media_items: list[dict], username: str
) -> list[tuple[str, str, int, int, int]]:
    """
    Download every snap in the story (bulk path, for "Download all").

    Returns a list of (file_path, media_type, index, total, timestamp)
    tuples. `index` is the snap's `snapIndex` (Snapchat's own 0-based
    numbering for the story), `total` is the total number of snaps in
    the story (so captions can read "3 of 7" honestly even if some
    snaps failed to download), and `timestamp` is the Unix-epoch
    seconds when the snap was posted (0 if Snapchat didn't return one).
    """
    cleanup_stale_downloads()
    downloaded: list[tuple[str, str, int, int, int]] = []
    total = len(media_items)

    async with aiohttp.ClientSession(headers=_HTTP_HEADERS) as session:
        for item in media_items:
            result = await _download_single_snap(session, item, username, total)
            if result is not None:
                downloaded.append(result)

    return downloaded


# ─── Grid builder (v0.1.8) ────────────────────────────────────────────────────

# Grid layout constants. 4 rows × 3 cols = 12 snaps per page, which keeps
# the rendered image under ~1 MB and the inline-keyboard button count below
# Telegram's per-message limit (~100). Cells use Snapchat's vertical
# 9:16 aspect ratio scaled to 256×456 — matches the native thumbnail size,
# so no upscaling.
GRID_COLS = 3
GRID_ROWS = 4
GRID_PAGE_SIZE = GRID_COLS * GRID_ROWS  # 12
CELL_W = 256
CELL_H = 456
CELL_GAP = 8
GRID_BG = (20, 20, 20)          # near-black, matches Telegram dark theme
NUMBER_FG = (255, 255, 255)
NUMBER_OUTLINE = (0, 0, 0)


async def _fetch_thumbnail_bytes(
    session: "aiohttp.ClientSession",
    url: str,
    max_bytes: int = MAX_THUMBNAIL_BYTES,
    timeout_seconds: float = 15,
) -> bytes | None:
    """Fetch a single thumbnail (or preview video). Returns bytes or None."""
    if not url:
        return None
    try:
        async with _open_media(session, url, timeout_seconds=timeout_seconds) as resp:
            if resp.status != 200:
                logger.warning(f"Thumbnail HTTP {resp.status} for {url[:80]}")
                return None
            if resp.content_length and resp.content_length > max_bytes:
                logger.warning(
                    f"Thumbnail too large ({resp.content_length} bytes) "
                    f"for {url[:80]}"
                )
                return None
            buf = bytearray()
            async for chunk in resp.content.iter_chunked(64 * 1024):
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    logger.warning(f"Thumbnail exceeded size cap for {url[:80]}")
                    return None
            return bytes(buf)
    except Exception as e:
        logger.warning(f"Thumbnail fetch failed for {url[:80]}: {e}")
        return None


async def _first_frame_jpeg(video_path: str) -> bytes | None:
    """
    Grab the first frame of an mp4 as JPEG bytes using ffmpeg.

    The file is untrusted, so ffmpeg is pinned to the mp4 demuxer (no
    format probing — e.g. an HLS playlist could make ffmpeg fetch other
    URLs) and to the `file` protocol, and runs under a timeout.
    """
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-protocol_whitelist", "file",
        "-f", "mp4", "-i", video_path,
        "-frames:v", "1", "-vf", "scale=512:-2",
        "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "4", "pipe:1",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=FFMPEG_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        logger.warning("Preview frame: ffmpeg timed out")
        return None
    if proc.returncode != 0 or not stdout:
        logger.warning(
            f"Preview frame: ffmpeg exit {proc.returncode}: "
            f"{stderr.decode(errors='replace').strip()[:200]}"
        )
        return None
    return stdout


async def _video_preview_bytes(
    session: "aiohttp.ClientSession", url: str
) -> bytes | None:
    """Download a snap video (allowlisted, capped) and return its first frame."""
    video = await _fetch_thumbnail_bytes(
        session, url, max_bytes=MAX_PREVIEW_VIDEO_BYTES, timeout_seconds=30
    )
    if not video:
        return None
    fd, path = tempfile.mkstemp(prefix="snap_preview_", suffix=".mp4")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(video)
        del video
        return await _first_frame_jpeg(path)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


async def _item_thumbnail(
    session: "aiohttp.ClientSession",
    item: dict,
    frame_slots: asyncio.Semaphore,
) -> bytes | None:
    """
    Thumbnail bytes for one grid cell, always taken from the snap itself:
    the first frame of a video, or the photo for a photo snap.

    Snapchat's own preview images are deliberately not used for videos.
    On current profile pages the only `posterSrc` is on the first item and
    is the story's cover image (`activeStory.thumbnailUrl`), which belongs
    to the newest snap — often a follower-only one that isn't even in the
    public list — so cell 1 showed a different snap than it downloads.
    """
    if item.get("type") == "photo":
        # A photo has no frames; its own preview (if any) or the photo.
        url = item.get("preview_url") or item.get("url") or ""
        return await _fetch_thumbnail_bytes(session, url)
    async with frame_slots:
        return await _video_preview_bytes(session, item.get("url") or "")


def _load_number_font(size: int) -> ImageFont.ImageFont:
    """
    Try a TrueType font for the number overlay; fall back to Pillow's
    default bitmap if not present. The Playwright Ubuntu base image
    ships DejaVu so the TTF path normally hits.
    """
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size=size)
        except (OSError, IOError):
            continue
    return ImageFont.load_default()


def _draw_number(draw: ImageDraw.ImageDraw, n: int, x: int, y: int) -> None:
    """
    Draw a snap number at (x, y) — white text with a thick black outline
    so it reads against any thumbnail content. A semi-opaque rounded
    background pill sits behind the digits for extra contrast.
    """
    font = _load_number_font(48)
    text = str(n)
    bbox = draw.textbbox((x, y), text, font=font, stroke_width=3)
    pad = 6
    draw.rectangle(
        [bbox[0] - pad, bbox[1] - pad, bbox[2] + pad, bbox[3] + pad],
        fill=(0, 0, 0, 180),
    )
    draw.text(
        (x, y),
        text,
        fill=NUMBER_FG,
        font=font,
        stroke_width=3,
        stroke_fill=NUMBER_OUTLINE,
    )


def _build_grid_image(
    thumbnails: list[bytes | None], start_index: int
) -> bytes:
    """
    Compose a grid PNG from a list of thumbnail byte-strings (some
    entries may be None when a thumbnail fetch failed — those become
    blank placeholders so the numbering stays consistent).

    `start_index` is the snap number for the first cell (1-based, for
    display). E.g. on page 2 of a 30-snap story, start_index = 13.

    Layout is left-to-right, top-to-bottom. The last page only renders
    as many rows as needed (no blank trailing rows).
    """
    n_cells = len(thumbnails)
    rows_needed = (n_cells + GRID_COLS - 1) // GRID_COLS
    width = GRID_COLS * CELL_W + (GRID_COLS + 1) * CELL_GAP
    height = rows_needed * CELL_H + (rows_needed + 1) * CELL_GAP

    canvas = Image.new("RGB", (width, height), GRID_BG)
    draw = ImageDraw.Draw(canvas, "RGBA")

    for i, thumb_bytes in enumerate(thumbnails):
        col = i % GRID_COLS
        row = i // GRID_COLS
        x = CELL_GAP + col * (CELL_W + CELL_GAP)
        y = CELL_GAP + row * (CELL_H + CELL_GAP)

        if thumb_bytes:
            try:
                thumb = Image.open(io.BytesIO(thumb_bytes))
                # Image.open only parses the header — check the declared
                # dimensions before decoding pixels into memory.
                if thumb.width * thumb.height > MAX_THUMBNAIL_PIXELS:
                    raise ValueError(
                        f"thumbnail dimensions {thumb.width}x{thumb.height} "
                        f"exceed the {MAX_THUMBNAIL_PIXELS}-pixel cap"
                    )
                thumb = thumb.convert("RGB")
                # Cover the cell — preserve aspect, crop excess.
                thumb_ratio = thumb.width / thumb.height
                cell_ratio = CELL_W / CELL_H
                if thumb_ratio > cell_ratio:
                    new_w = int(thumb.height * cell_ratio)
                    left = (thumb.width - new_w) // 2
                    thumb = thumb.crop((left, 0, left + new_w, thumb.height))
                else:
                    new_h = int(thumb.width / cell_ratio)
                    top = (thumb.height - new_h) // 2
                    thumb = thumb.crop((0, top, thumb.width, top + new_h))
                thumb = thumb.resize((CELL_W, CELL_H), Image.LANCZOS)
                canvas.paste(thumb, (x, y))
            except Exception as e:
                logger.warning(f"Thumbnail decode failed: {e}")
                # Fall through to placeholder.

        # Draw the snap number in the top-left of the cell.
        _draw_number(draw, start_index + i, x + 10, y + 6)

    buf = io.BytesIO()
    canvas.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


async def build_story_grid(
    media_items: list[dict], page: int
) -> tuple[bytes, int, int]:
    """
    Build the grid image for one page of the story.

    Returns (png_bytes, page_count, page_size). `page` is 0-based.

    Thumbnail fetches run concurrently to keep response time snappy
    even on 40+ snap stories. Failed thumbnails become blank placeholders
    (with just the number drawn) so the picker still works.
    """
    total = len(media_items)
    page_count = (total + GRID_PAGE_SIZE - 1) // GRID_PAGE_SIZE
    page = max(0, min(page, page_count - 1))
    start = page * GRID_PAGE_SIZE
    end = min(start + GRID_PAGE_SIZE, total)
    page_items = media_items[start:end]

    frame_slots = asyncio.Semaphore(PREVIEW_FRAME_CONCURRENCY)
    async with aiohttp.ClientSession(headers=_HTTP_HEADERS) as session:
        thumbnails = await asyncio.gather(
            *(
                _item_thumbnail(session, item, frame_slots)
                for item in page_items
            )
        )

    png = _build_grid_image(list(thumbnails), start_index=start + 1)
    return png, page_count, GRID_PAGE_SIZE
