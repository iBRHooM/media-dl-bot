import io

import pytest
from PIL import Image

from snapchat import (
    CELL_GAP,
    CELL_H,
    CELL_W,
    GRID_COLS,
    _build_grid_image,
    _extract_stories_from_next_data,
    _is_allowed_media_url,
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
