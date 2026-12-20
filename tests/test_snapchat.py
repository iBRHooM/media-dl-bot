import asyncio
import io
import json

import pytest
from PIL import Image

from snapchat import (
    CELL_GAP,
    CELL_H,
    CELL_W,
    GRID_COLS,
    _build_grid_image,
    _extract_stories_from_flight,
    _extract_stories_from_next_data,
    _flight_chunks_from_html,
    _flight_rows,
    _goto_with_retry,
    _stories_error,
    _is_allowed_media_url,
    _item_thumbnail,
    _read_page_stories,
    _resolve_redirect,
)


@pytest.mark.parametrize(
    "url",
    [
        "https://cf-st.sc-cdn.net/d/abc.mp4",
        "https://bolt-gcdn.sc-cdn.net/x",
        "https://sc-cdn.net/x",
        "https://www.snapchat.com/x",
    ],
)
def test_allowed_media_urls(url):
    assert _is_allowed_media_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://cf-st.sc-cdn.net/x",  # not https
        "https://sc-cdn.net.evil.com/x",  # suffix trick
        "https://evilsc-cdn.net/x",  # no dot boundary
        "https://evil.com/.sc-cdn.net",  # host in path
        "https://169.254.169.254/latest/meta-data",
        "file:///etc/passwd",
        "",
    ],
)
def test_disallowed_media_urls(url):
    assert not _is_allowed_media_url(url)


def test_redirect_to_allowed_host_is_followed():
    assert (
        _resolve_redirect("https://cf-st.sc-cdn.net/a", "https://bolt-gcdn.sc-cdn.net/b")
        == "https://bolt-gcdn.sc-cdn.net/b"
    )


def test_relative_redirect_resolves_against_current_url():
    assert _resolve_redirect("https://cf-st.sc-cdn.net/a/b", "/c") == "https://cf-st.sc-cdn.net/c"


@pytest.mark.parametrize(
    "location",
    [
        "http://telegram-bot-api:8081/",
        "http://169.254.169.254/latest/meta-data",
        "https://evil.example/x",
        "http://cf-st.sc-cdn.net/downgrade",
        None,
        "",
    ],
)
def test_redirect_to_disallowed_target_is_refused(location):
    assert _resolve_redirect("https://cf-st.sc-cdn.net/a", location) is None


def _snap(index, media_type=1, url="https://cf-st.sc-cdn.net/m.mp4", ts=None, preview=None):
    snap = {
        "snapIndex": index,
        "snapMediaType": media_type,
        "snapUrls": {"mediaUrl": url},
    }
    if ts is not None:
        snap["timestampInSec"] = ts
    if preview is not None:
        snap["snapUrls"]["mediaPreviewUrl"] = preview
    return snap


def _next_data(snaps):
    return {"props": {"pageProps": {"story": {"snapList": snaps}}}}


def test_extract_stories_happy_path():
    items = _extract_stories_from_next_data(
        _next_data(
            [
                _snap(0, 0, ts={"value": "1729105273"}, preview={"value": "https://cf-st.sc-cdn.net/p.jpg"}),
                _snap(1, 1, ts=1729105300),
            ]
        )
    )
    assert items == [
        {
            "url": "https://cf-st.sc-cdn.net/m.mp4",
            "preview_url": "https://cf-st.sc-cdn.net/p.jpg",
            "type": "photo",
            "index": 0,
            "timestamp": 1729105273,
        },
        {
            "url": "https://cf-st.sc-cdn.net/m.mp4",
            "preview_url": "",
            "type": "video",
            "index": 1,
            "timestamp": 1729105300,
        },
    ]


def test_extract_stories_drops_hostile_urls():
    items = _extract_stories_from_next_data(
        _next_data(
            [
                _snap(0, url="http://169.254.169.254/latest"),
                _snap(1, preview={"value": "https://evil.example/p.jpg"}),
            ]
        )
    )
    assert len(items) == 1
    assert items[0]["index"] == 1
    assert items[0]["preview_url"] == ""


def test_extract_stories_coerces_bad_index():
    items = _extract_stories_from_next_data(_next_data([_snap("../../etc")]))
    assert items[0]["index"] == 0


@pytest.mark.parametrize(
    "data",
    [{}, {"props": {"pageProps": {}}}, {"props": {"pageProps": {"story": {"snapList": "x"}}}}],
)
def test_extract_stories_missing_schema(data):
    assert _extract_stories_from_next_data(data) == []


def _png(w, h):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (200, 10, 10)).save(buf, format="PNG")
    return buf.getvalue()


def _grid_size(n_cells):
    rows = (n_cells + GRID_COLS - 1) // GRID_COLS
    return (
        GRID_COLS * CELL_W + (GRID_COLS + 1) * CELL_GAP,
        rows * CELL_H + (rows + 1) * CELL_GAP,
    )


def test_grid_image_dimensions_with_missing_and_bad_thumbs():
    thumbs = [_png(256, 456), None, b"not an image", _png(100, 100)]
    out = Image.open(io.BytesIO(_build_grid_image(thumbs, start_index=1)))
    assert out.size == _grid_size(4)


def test_grid_image_skips_oversized_thumbnail():
    # A 5000x5000 image exceeds the pixel cap; it must become a blank
    # placeholder rather than being decoded.
    big = _png(5000, 5000)
    png = _build_grid_image([big], start_index=1)
    out = Image.open(io.BytesIO(png)).convert("RGB")
    assert out.size == _grid_size(1)
    # Centre of the cell is background, not the red thumbnail.
    assert out.getpixel((CELL_GAP + CELL_W // 2, CELL_GAP + CELL_H // 2)) != (200, 10, 10)


# ── App Router flight stream (current Snapchat profile pages) ─────────────────
# Synthetic payloads modelled on the live structure observed in 2026-12:
# the active story is `{"entry": {"playback": {"kind": "story", ...}}}`;
# highlight players sit on panel items without an `entry` wrapper.

def _story_item(n, kind="video", poster=True, src=None):
    item = {
        "kind": kind,
        "id": f"snap{n}",
        "src": src or f"https://cf-st.sc-cdn.net/d/media{n}.1034.IRZXSOY?uc=75",
    }
    if poster:
        item["posterSrc"] = f"https://cf-st.sc-cdn.net/d/thumb{n}.256.IRZXSOY?uc=75"
    return item


def _flight(story_items, highlight_items=None, snap_count=None):
    """Build flight-stream chunks: a module row, a profile row, a page row."""
    profile = {"userProfile": {"username": "someone"}}
    if snap_count is not None:
        profile["activeStory"] = {"lastSnapId": "snap0", "snapCount": snap_count}
    page = ["$", "div", None, {"children": [
        {"entry": {"id": "snap0", "playback": {
            "kind": "story",
            "sequence": {"items": story_items, "startIndex": 0},
            "dateMs": 1797173958998,
        }}, "openAtSnapId": "$undefined", "profilePath": "/@someone"},
        {"panel": {"items": [
            {"playback": {"kind": "story", "sequence": {"items": highlight_items or []}},
             "tile": {"id": "highlight1"}},
        ]}},
    ]}]
    stream = (
        '1:I[27201,["chunk.js"],"default"]\n'
        f"2:{json.dumps(profile)}\n"
        f"22:{json.dumps(page)}\n"
    )
    return [stream]


def test_flight_extracts_active_story_only():
    chunks = _flight(
        [_story_item(0), _story_item(1, poster=False), _story_item(2, poster=False)],
        highlight_items=[_story_item(90), _story_item(91)],
        snap_count=5,
    )
    items = _extract_stories_from_flight(chunks)
    assert [i["url"] for i in items] == [
        "https://cf-st.sc-cdn.net/d/media0.1034.IRZXSOY?uc=75",
        "https://cf-st.sc-cdn.net/d/media1.1034.IRZXSOY?uc=75",
        "https://cf-st.sc-cdn.net/d/media2.1034.IRZXSOY?uc=75",
    ]
    assert [i["index"] for i in items] == [0, 1, 2]
    # posterSrc is the story cover, not the snap: never used as its preview.
    assert {i["preview_url"] for i in items} == {""}
    assert {i["type"] for i in items} == {"video"}
    # No per-snap time in the new payload: 0 makes the caption omit the date.
    assert {i["timestamp"] for i in items} == {0}


def test_flight_rows_survive_chunk_boundaries():
    whole = _flight([_story_item(0), _story_item(1)])[0]
    # Next.js can split one row across several pushes.
    split = [whole[i:i + 37] for i in range(0, len(whole), 37)]
    assert _extract_stories_from_flight(split) == _extract_stories_from_flight([whole])
    assert len(_extract_stories_from_flight(split)) == 2


def test_flight_rows_skip_non_json_and_broken_rows():
    rows = _flight_rows(['1:I["mod"]\n2:{"a":1}\n3:{broken\nnot a row\n4:"text"\n'])
    assert rows == [{"a": 1}]


def test_flight_drops_hostile_and_malformed_items():
    items = _extract_stories_from_flight(_flight([
        _story_item(0, src="http://169.254.169.254/latest"),
        _story_item(1, src="https://evil.example/x.mp4"),
        "not-an-object",
        {"kind": "video", "id": "nosrc"},
        _story_item(4),
    ]))
    assert len(items) == 1
    assert items[0]["url"].endswith("media4.1034.IRZXSOY?uc=75")
    # Position in the public sequence, so hostile/broken items leave no gap.
    assert items[0]["index"] == 4


def test_flight_ignores_poster_even_when_allowlisted():
    item = _story_item(0)
    assert item["posterSrc"].startswith("https://cf-st.sc-cdn.net/")
    items = _extract_stories_from_flight(_flight([item]))
    assert items[0]["preview_url"] == ""


def test_flight_image_kind_is_photo_and_unknown_kind_is_video():
    items = _extract_stories_from_flight(_flight([
        _story_item(0, kind="image"),
        _story_item(1, kind="hologram"),
    ]))
    assert [i["type"] for i in items] == ["photo", "video"]


def test_flight_without_story_player_returns_none():
    stream = '1:I["mod"]\n2:{"userProfile":{"username":"someone"}}\n'
    assert _extract_stories_from_flight([stream]) is None
    assert _extract_stories_from_flight([]) is None


def test_flight_story_without_items_returns_empty_list():
    chunks = _flight([])
    chunks = [chunks[0].replace('"items": []', '"items": null')]
    assert _extract_stories_from_flight(chunks) == []


# ── Grid thumbnails always come from the snap itself ──────────────────────────

def _route_thumbnail(monkeypatch, item):
    """Run _item_thumbnail with fetches stubbed; return which path it took."""
    import snapchat
    calls = []

    async def fake_fetch(session, url, *a, **k):
        calls.append(("image", url))
        return b"img"

    async def fake_frame(session, url):
        calls.append(("first-frame", url))
        return b"frame"

    monkeypatch.setattr(snapchat, "_fetch_thumbnail_bytes", fake_fetch)
    monkeypatch.setattr(snapchat, "_video_preview_bytes", fake_frame)
    asyncio.run(_item_thumbnail(None, item, asyncio.Semaphore(1)))
    return calls


def test_video_thumbnail_is_first_frame_even_with_preview(monkeypatch):
    calls = _route_thumbnail(monkeypatch, {
        "type": "video",
        "url": "https://cf-st.sc-cdn.net/v.mp4",
        "preview_url": "https://cf-st.sc-cdn.net/cover.jpg",
    })
    assert calls == [("first-frame", "https://cf-st.sc-cdn.net/v.mp4")]


def test_photo_thumbnail_is_the_photo(monkeypatch):
    calls = _route_thumbnail(monkeypatch, {
        "type": "photo",
        "url": "https://cf-st.sc-cdn.net/p.jpg",
        "preview_url": "",
    })
    assert calls == [("image", "https://cf-st.sc-cdn.net/p.jpg")]


# ── Reading the flight stream from the server HTML ────────────────────────────
# Regression: the live `self.__next_f` array is emptied once Next.js
# hydrates, so on a slow page load the bot read nothing and reported "no
# active stories" for profiles that do have them. The server HTML is read
# first now.

def _html_with_pushes(chunks, extra_entries=()):
    scripts = ['<script>(self.__next_f=self.__next_f||[]).push([0])</script>']
    for entry in extra_entries:
        scripts.append(f"<script>self.__next_f.push({json.dumps(entry)})</script>")
    for chunk in chunks:
        scripts.append(f"<script>self.__next_f.push({json.dumps([1, chunk])})</script>")
    return "<html><body>" + "".join(scripts) + "</body></html>"


def test_flight_chunks_from_html_keeps_only_text_chunks_in_order():
    html = _html_with_pushes(
        ["first (with parens) ", "second \u003c/script> escaped"],
        extra_entries=[[2, "binary-ish"], [3, "form state"]],
    )
    assert _flight_chunks_from_html(html) == [
        "first (with parens) ",
        "second \u003c/script> escaped",
    ]


def test_flight_chunks_from_html_handles_empty_and_junk():
    assert _flight_chunks_from_html("") == []
    assert _flight_chunks_from_html(None) == []
    assert _flight_chunks_from_html("<script>self.__next_f.push([1, broken)</script>") == []


def test_story_survives_being_split_across_html_pushes():
    stream = _flight([_story_item(0), _story_item(1), _story_item(2)])[0]
    pieces = [stream[i:i + 29] for i in range(0, len(stream), 29)]
    chunks = _flight_chunks_from_html(_html_with_pushes(pieces))
    assert len(_extract_stories_from_flight(chunks)) == 3


class _FakeResponse:
    def __init__(self, html):
        self._html = html

    async def text(self):
        return self._html


class _FakePage:
    """`evaluate` returns what a hydrated page gives: an empty flight array
    and no __NEXT_DATA__ — unless live chunks are supplied."""

    def __init__(self, live_chunks=None):
        self.live_chunks = live_chunks or []

    async def evaluate(self, script):
        return self.live_chunks if "__next_f" in script else None


def test_read_page_stories_uses_html_when_live_array_is_empty():
    stream = _flight([_story_item(0), _story_item(1)])[0]
    response = _FakeResponse(_html_with_pushes([stream[:50], stream[50:]]))
    result = asyncio.run(_read_page_stories(_FakePage(), "https://x", response))
    assert len(result.items) == 2
    assert result.player_found is True


def test_read_page_stories_falls_back_to_live_array_without_html():
    stream = _flight([_story_item(0)])[0]
    result = asyncio.run(
        _read_page_stories(_FakePage(live_chunks=[stream]), "https://x", None)
    )
    assert len(result.items) == 1


def test_read_page_stories_returns_none_for_unrecognised_page():
    response = _FakeResponse("<html><body>nothing here</body></html>")
    assert asyncio.run(_read_page_stories(_FakePage(), "https://x", response)).items is None


def test_read_page_stories_reports_snap_count():
    stream = _flight([_story_item(0)], snap_count=7)[0]
    result = asyncio.run(
        _read_page_stories(_FakePage(), "https://x", _FakeResponse(_html_with_pushes([stream])))
    )
    assert result.snap_count == 7


def test_read_page_stories_profile_without_story_player():
    # Flight data, a snap count, but no public story player.
    stream = '2:{"userProfile":{"activeStory":{"lastSnapId":"x","snapCount":4}}}\n'
    result = asyncio.run(
        _read_page_stories(_FakePage(), "https://x", _FakeResponse(_html_with_pushes([stream])))
    )
    assert result.items == []
    assert result.snap_count == 4
    assert result.player_found is False


# ── Messages when no snaps came back ──────────────────────────────────────────

def _error(**overrides):
    args = dict(found_profile=True, recognised=True, items=[], snap_count=None, player_found=False)
    args.update(overrides)
    return _stories_error("someone", **args)


def test_no_error_when_there_are_snaps():
    assert _error(items=[{"url": "u"}], player_found=True) is None


def test_error_profile_not_found():
    e = _error(found_profile=False, recognised=False)
    assert isinstance(e, ValueError) and "not found" in str(e)


def test_error_page_not_recognised():
    e = _error(recognised=False)
    assert isinstance(e, RuntimeError) and "needs an update" in str(e)


def test_error_story_present_but_unreadable():
    e = _error(player_found=True, snap_count=5)
    assert isinstance(e, RuntimeError) and "needs an update" in str(e)


def test_error_followers_only_story():
    e = _error(snap_count=6)
    assert isinstance(e, ValueError) and "followers-only" in str(e) and "6 snap" in str(e)


def test_error_no_story_right_now():
    for count in (None, 0):
        e = _error(snap_count=count)
        assert isinstance(e, ValueError) and "no public story right now" in str(e)


# ── One retry on timeouts and network errors only ─────────────────────────────

class _GotoPage:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    async def goto(self, url, **kwargs):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _no_sleep(monkeypatch):
    import snapchat

    async def instant(_seconds):
        return None

    monkeypatch.setattr(snapchat.asyncio, "sleep", instant)


def test_goto_retries_once_after_timeout(monkeypatch):
    import snapchat
    _no_sleep(monkeypatch)
    page = _GotoPage(snapchat.PlaywrightTimeoutError("Timeout 30000ms exceeded"), "ok")
    assert asyncio.run(_goto_with_retry(page, "https://x")) == "ok"
    assert page.calls == 2


def test_goto_retries_once_after_network_error(monkeypatch):
    _no_sleep(monkeypatch)
    page = _GotoPage(Exception("net::ERR_CONNECTION_RESET at https://x"), "ok")
    assert asyncio.run(_goto_with_retry(page, "https://x")) == "ok"
    assert page.calls == 2


def test_goto_does_not_retry_other_errors(monkeypatch):
    _no_sleep(monkeypatch)
    page = _GotoPage(ValueError("something else"), "ok")
    with pytest.raises(ValueError):
        asyncio.run(_goto_with_retry(page, "https://x"))
    assert page.calls == 1


def test_goto_gives_up_after_second_failure(monkeypatch):
    _no_sleep(monkeypatch)
    page = _GotoPage(Exception("net::ERR_TIMED_OUT"), Exception("net::ERR_TIMED_OUT"))
    with pytest.raises(Exception, match="ERR_TIMED_OUT"):
        asyncio.run(_goto_with_retry(page, "https://x"))
    assert page.calls == 2
