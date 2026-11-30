import asyncio
import time
from datetime import timezone

import pytest

import main
from main import (
    GRID_PAGE_SIZE,
    JobLimiter,
    UserBusyError,
    _build_grid_keyboard,
    _build_snap_caption,
    _purge_expired_pending,
    _purge_expired_snapchat_sessions,
    _upload_read_timeout,
    _video_caption,
)


def _all_buttons(markup):
    return [b for row in markup.inline_keyboard for b in row]


def test_grid_keyboard_callback_data_fits_telegram_limit():
    # Worst case: long user id and message id.
    key = f"sc_{9_999_999_999}_{2_147_483_647}"
    markup = _build_grid_keyboard(key=key, page=3, page_count=9, total=100)
    for button in _all_buttons(markup):
        assert len(button.callback_data.encode()) <= 64


def test_grid_keyboard_single_page_has_no_pagination():
    markup = _build_grid_keyboard(key="k", page=0, page_count=1, total=5)
    texts = [b.text for b in _all_buttons(markup)]
    assert texts == ["1", "2", "3", "4", "5", "⭐ Download all", "❌ Close"]


def test_grid_keyboard_second_page_and_picked_marks():
    markup = _build_grid_keyboard(
        key="k", page=1, page_count=2, total=GRID_PAGE_SIZE + 2, picked={GRID_PAGE_SIZE}
    )
    rows = markup.inline_keyboard
    assert [b.text for b in rows[0]] == [f"✅ {GRID_PAGE_SIZE + 1}", str(GRID_PAGE_SIZE + 2)]
    assert rows[0][0].callback_data == f"sc|k|dl|{GRID_PAGE_SIZE}"
    pagination = rows[1]
    assert pagination[0].callback_data == "sc|k|page|0"
    assert pagination[1].text == "2/2"
    assert pagination[2].callback_data == "sc|noop"


def test_snap_caption():
    assert _build_snap_caption("user", 2, 7, 0) == "👻 @user\n3 of 7"
    caption = _build_snap_caption("user", 0, 1, 1_700_000_000, tz=timezone.utc)
    assert caption.splitlines()[-1] == "2023-11-14 10:13pm"


def test_video_caption_is_truncated():
    caption = _video_caption("t" * 5000)
    assert len(caption) <= main.TELEGRAM_CAPTION_LIMIT
    assert caption.startswith("🎬 ")


def test_upload_timeout_is_clamped():
    assert _upload_read_timeout(0) == main.UPLOAD_TIMEOUT_MIN_SECONDS
    assert _upload_read_timeout(10 * 1024**3) == main.UPLOAD_TIMEOUT_MAX_SECONDS


def test_purge_expired_pending():
    now = time.time()
    pending = {
        "old": {"created_at": now - main.QUALITY_PICKER_TTL_SECONDS - 1},
        "new": {"created_at": now},
    }
    _purge_expired_pending(pending)
    assert list(pending) == ["new"]


def test_purge_expired_snapchat_sessions_keeps_busy():
    old = time.time() - main.SNAPCHAT_PICKER_TTL_SECONDS - 1
    sessions = {"idle": {"created_at": old}, "busy": {"created_at": old, "busy": True}}
    _purge_expired_snapchat_sessions(sessions)
    assert list(sessions) == ["busy"]


def test_job_limiter_one_job_per_user():
    async def scenario():
        limiter = JobLimiter(2)
        async with limiter.slot(1):
            assert limiter.is_busy(1)
            with pytest.raises(UserBusyError):
                async with limiter.slot(1):
                    pass
            # A different user is unaffected.
            async with limiter.slot(2):
                pass
        assert not limiter.is_busy(1)

    asyncio.run(scenario())


def test_job_limiter_bounds_global_concurrency():
    async def scenario():
        limiter = JobLimiter(2)
        running = 0
        peak = 0

        async def job(uid):
            nonlocal running, peak
            async with limiter.slot(uid):
                running += 1
                peak = max(peak, running)
                await asyncio.sleep(0.01)
                running -= 1

        await asyncio.gather(*(job(uid) for uid in range(6)))
        return peak

    assert asyncio.run(scenario()) == 2


def test_job_limiter_releases_on_error():
    async def scenario():
        limiter = JobLimiter(1)
        with pytest.raises(RuntimeError):
            async with limiter.slot(1):
                raise RuntimeError("boom")
        assert not limiter.is_busy(1)
        async with limiter.slot(1):
            pass

    asyncio.run(scenario())


def test_job_limiter_queued_status_is_restored():
    from unittest.mock import AsyncMock

    async def scenario():
        limiter = JobLimiter(1)
        status = AsyncMock()
        async with limiter.slot(1):
            task = asyncio.create_task(_enter(limiter, status))
            await asyncio.sleep(0.01)
            # Second user is queued behind the first.
            status.edit_text.assert_awaited_with(main.QUEUED_TEXT)
        await task
        status.edit_text.assert_awaited_with("resumed")

    async def _enter(limiter, status):
        async with limiter.slot(2, status, resume_text="resumed"):
            pass

    asyncio.run(scenario())
