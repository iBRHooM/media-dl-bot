import pytest

from downloader import (
    UnsupportedMediaError,
    _build_ydl_opts,
    _reject_live,
    _unwrap_playlist,
    needs_quality_picker,
)


def test_ydl_opts_have_safety_limits(monkeypatch):
    monkeypatch.setenv("MAX_FILE_SIZE_MB", "100")
    opts = _build_ydl_opts("/tmp/x_%(id)s.%(ext)s")
    assert opts["max_filesize"] == 100 * 1024 * 1024
    assert opts["socket_timeout"] > 0
    assert opts["noplaylist"] is True
    assert opts["playlist_items"] == "1"


def test_ydl_opts_with_format_id_merges_audio():
    opts = _build_ydl_opts("/tmp/x", format_id="137")
    assert opts["format"].startswith("137+bestaudio/")


@pytest.mark.parametrize(
    "info",
    [{"is_live": True}, {"live_status": "is_live"}, {"live_status": "is_upcoming"}],
)
def test_reject_live(info):
    with pytest.raises(UnsupportedMediaError):
        _reject_live(info)


@pytest.mark.parametrize(
    "info", [{}, {"is_live": False}, {"live_status": "was_live"}, {"live_status": "not_live"}]
)
def test_accept_non_live(info):
    _reject_live(info)


def test_unwrap_playlist():
    assert _unwrap_playlist({"_type": "playlist", "entries": [{"id": "a"}, {"id": "b"}]}) == {"id": "a"}
    assert _unwrap_playlist({"id": "v"}) == {"id": "v"}


def test_quality_picker_platforms():
    assert needs_quality_picker("youtube")
    assert not needs_quality_picker("tiktok")


def test_ydl_opts_keep_download_mtime():
    # A server-supplied old mtime would make the stale-file sweep delete
    # a fresh download before it is uploaded.
    assert _build_ydl_opts("/tmp/x")["updatetime"] is False
