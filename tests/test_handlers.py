"""Handler behaviour with lightweight fakes (no network, no Telegram)."""

import asyncio
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Chat, Message, MessageEntity, Update, User

import main


def _message(text="hello"):
    entities = []
    if text.startswith("/"):
        # Telegram marks commands with a bot_command entity.
        entities = [MessageEntity(MessageEntity.BOT_COMMAND, 0, len(text.split()[0]))]
    return Message(
        1,
        datetime.now(),
        Chat(1, "private"),
        from_user=User(7, "u", False),
        text=text,
        entities=entities,
    )


@pytest.mark.parametrize("kind", ["edited_message", "channel_post", "edited_channel_post"])
def test_text_filter_ignores_non_new_messages(kind):
    update = Update(1, **{kind: _message("https://youtu.be/abc")})
    assert not main.NEW_TEXT_MESSAGES.check_update(update)


def test_text_filter_accepts_new_text_message():
    assert main.NEW_TEXT_MESSAGES.check_update(Update(1, message=_message("https://youtu.be/abc")))


def test_text_filter_ignores_commands():
    assert not main.NEW_TEXT_MESSAGES.check_update(Update(1, message=_message("/start")))


def _callback_update(user_id, data):
    query = SimpleNamespace(
        data=data,
        answer=AsyncMock(),
        edit_message_caption=AsyncMock(),
        edit_message_media=AsyncMock(),
        message=SimpleNamespace(delete=AsyncMock(), reply_text=AsyncMock(), edit_text=AsyncMock()),
    )
    update = SimpleNamespace(
        callback_query=query, effective_user=SimpleNamespace(id=user_id), message=None
    )
    return update, query


def _context(bot_data):
    return SimpleNamespace(bot_data=bot_data)


def _snap_session(owner_id):
    return {
        "username": "someone",
        "owner_id": owner_id,
        "media_items": [{"url": "u", "preview_url": "", "type": "video", "index": 0}],
        "created_at": time.time(),
        "busy": False,
        "picked": set(),
    }


def test_snapchat_invalid_button_answers_once():
    update, query = _callback_update(7, "sc|garbage")
    asyncio.run(main.handle_snapchat_callback(update, _context({})))
    assert query.answer.await_count == 1


def test_snapchat_page_failure_answers_once_with_alert(monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("thumbs down")

    monkeypatch.setattr(main, "build_story_grid", boom)
    bot_data = {"snapchat_sessions": {"k": _snap_session(7)}}
    update, query = _callback_update(7, "sc|k|page|1")
    asyncio.run(main.handle_snapchat_callback(update, _context(bot_data)))
    assert query.answer.await_count == 1
    assert query.answer.await_args.kwargs.get("show_alert") is True


def test_snapchat_menu_rejects_other_users():
    bot_data = {"snapchat_sessions": {"k": _snap_session(7)}}
    update, query = _callback_update(8, "sc|k|cancel|")
    asyncio.run(main.handle_snapchat_callback(update, _context(bot_data)))
    assert "k" in bot_data["snapchat_sessions"]  # not closed by a stranger
    query.message.delete.assert_not_awaited()
    assert query.answer.await_count == 1


def test_snapchat_owner_can_close():
    bot_data = {"snapchat_sessions": {"k": _snap_session(7)}}
    update, query = _callback_update(7, "sc|k|cancel|")
    asyncio.run(main.handle_snapchat_callback(update, _context(bot_data)))
    assert "k" not in bot_data["snapchat_sessions"]
    query.message.delete.assert_awaited_once()


def _pending(owner_id):
    return {
        "url": "https://youtu.be/abc",
        "title": "t",
        "owner_id": owner_id,
        "format_ids": {"137", "22"},
        "created_at": time.time(),
    }


def test_quality_rejects_forged_format_id(monkeypatch):
    download = AsyncMock()
    monkeypatch.setattr(main, "download_media", download)
    bot_data = {"pending_downloads": {"dl_7_1": _pending(7)}}
    update, query = _callback_update(7, "dl|dl_7_1|bv*[filesize<1M]")
    asyncio.run(main.handle_quality_callback(update, _context(bot_data)))
    download.assert_not_awaited()
    assert "dl_7_1" in bot_data["pending_downloads"]
    assert query.answer.await_count == 1


def test_quality_rejects_other_users(monkeypatch):
    download = AsyncMock()
    monkeypatch.setattr(main, "download_media", download)
    bot_data = {"pending_downloads": {"dl_7_1": _pending(7)}}
    update, query = _callback_update(8, "dl|dl_7_1|137")
    asyncio.run(main.handle_quality_callback(update, _context(bot_data)))
    download.assert_not_awaited()
    assert "dl_7_1" in bot_data["pending_downloads"]


def test_quality_claims_entry_and_downloads(monkeypatch):
    monkeypatch.setattr(main, "LIMITER", main.JobLimiter(1))
    download = AsyncMock(return_value=("/tmp/f.mp4", "t"))
    send = AsyncMock()
    monkeypatch.setattr(main, "download_media", download)
    monkeypatch.setattr(main, "_send_video", send)
    bot_data = {"pending_downloads": {"dl_7_1": _pending(7)}}
    update, query = _callback_update(7, "dl|dl_7_1|137")
    asyncio.run(main.handle_quality_callback(update, _context(bot_data)))
    download.assert_awaited_once_with("https://youtu.be/abc", "137")
    send.assert_awaited_once()
    assert "dl_7_1" not in bot_data["pending_downloads"]  # double tap can't repeat it
    assert query.answer.await_count == 1


def test_quality_busy_user_keeps_menu(monkeypatch):
    limiter = main.JobLimiter(1)
    limiter._active_users.add(7)
    monkeypatch.setattr(main, "LIMITER", limiter)
    download = AsyncMock()
    monkeypatch.setattr(main, "download_media", download)
    bot_data = {"pending_downloads": {"dl_7_1": _pending(7)}}
    update, query = _callback_update(7, "dl|dl_7_1|137")
    asyncio.run(main.handle_quality_callback(update, _context(bot_data)))
    download.assert_not_awaited()
    assert "dl_7_1" in bot_data["pending_downloads"]
    assert query.answer.await_args.kwargs.get("show_alert") is True
