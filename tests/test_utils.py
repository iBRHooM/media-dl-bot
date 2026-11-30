import pytest

from utils import detect_platform, escape_markdown, sizeof_fmt, truncate_text


@pytest.mark.parametrize(
    ("text", "platform", "target"),
    [
        ("https://www.youtube.com/watch?v=abc123", "youtube", "https://www.youtube.com/watch?v=abc123"),
        ("https://youtu.be/abc123", "youtube", "https://youtu.be/abc123"),
        ("https://youtube.com/shorts/xyz", "youtube", "https://youtube.com/shorts/xyz"),
        ("https://vm.tiktok.com/ZM123/", "tiktok", "https://vm.tiktok.com/ZM123/"),
        ("https://x.com/user/status/123", "twitter", "https://x.com/user/status/123"),
        ("https://twitter.com/user/status/9", "twitter", "https://twitter.com/user/status/9"),
        ("https://m.facebook.com/watch/?v=1", "facebook", "https://m.facebook.com/watch/?v=1"),
        ("https://www.instagram.com/reel/C0de/", "instagram", "https://www.instagram.com/reel/C0de/"),
        ("https://www.twitch.tv/videos/42", "twitch", "https://www.twitch.tv/videos/42"),
        ("snapchat some.user_1", "snapchat", "some.user_1"),
        ("SNAPCHAT   someone", "snapchat", "someone"),
        ("  look at this https://youtu.be/abc  ", "youtube", "https://youtu.be/abc"),
    ],
)
def test_detect_platform_supported(text, platform, target):
    assert detect_platform(text) == (platform, target)


@pytest.mark.parametrize(
    "text",
    [
        "hello",
        "https://example.com/video.mp4",
        "https://x.com/user",  # profile, not a status
        "snapchat",
        "snapchat bad/name",
        "snapchat " + "a" * 33,  # over the 32-char bound
    ],
)
def test_detect_platform_unsupported(text):
    assert detect_platform(text) == (None, None)


def test_detect_platform_returns_only_matched_url():
    # A platform pattern matching inside a crafted fragment must not hand
    # the whole foreign URL to yt-dlp.
    platform, target = detect_platform("https://evil.example/#facebook.com/x")
    assert platform == "facebook"
    assert "evil.example" not in target


def test_escape_markdown():
    assert escape_markdown("a_b*c`d[e\\") == "a\\_b\\*c\\`d\\[e\\\\"
    assert escape_markdown("") == ""


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, "?"), (512, "512.0 B"), (1536, "1.5 KB"), (5 * 1024**3, "5.0 GB"), (3 * 1024**4, "3.0 TB")],
)
def test_sizeof_fmt(value, expected):
    assert sizeof_fmt(value) == expected


def _utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def test_truncate_text_short_is_unchanged():
    assert truncate_text("hello", 10) == "hello"


def test_truncate_text_cuts_with_ellipsis():
    out = truncate_text("x" * 50, 10)
    assert out.endswith("…")
    assert _utf16_len(out) <= 10


def test_truncate_text_counts_emoji_as_two_units():
    # Each 😀 is 2 UTF-16 units: 600 of them = 1200 units > 1024.
    out = truncate_text("😀" * 600, 1024)
    assert _utf16_len(out) <= 1024
    assert out.endswith("…")


def test_truncate_text_zero_limit():
    assert truncate_text("abc", 0) == ""
