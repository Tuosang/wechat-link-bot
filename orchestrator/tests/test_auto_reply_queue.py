"""Tests for wxbot.auto_reply_queue — persistent fallback queue."""

from __future__ import annotations

from pathlib import Path

import pytest

from wxbot import auto_reply_queue


@pytest.fixture(autouse=True)
def _hermetic_inbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("WXBOT_INBOX_DIR", str(tmp_path))
    return tmp_path


def test_first_append_creates_file(_hermetic_inbox: Path) -> None:
    """Regression: append() used to crash with FileNotFoundError on the very
    first enqueue because _read_locked() opened a non-existent path."""
    auto_reply_queue.append(
        notification_key="0|com.tencent.mm|1|null|10",
        chat_label="Kevin Yan",
        chat_type="私聊",
        text="已收录《X》到 X Lab 知识库 ✓",
        enqueued_reason="accessibility_failed: TimeoutError",
    )
    pending = auto_reply_queue.list_pending()
    assert len(pending) == 1
    assert pending[0].chat_label == "Kevin Yan"
    assert pending[0].enqueued_reason.startswith("accessibility_failed")


def test_list_pending_when_no_file(_hermetic_inbox: Path) -> None:
    assert auto_reply_queue.list_pending() == []
    assert auto_reply_queue.depth() == 0


def test_append_dedupes_same_notification_key(_hermetic_inbox: Path) -> None:
    """Re-enqueueing the same notification replaces the old text/reason."""
    key = "0|com.tencent.mm|1|null|10"
    auto_reply_queue.append(
        notification_key=key,
        chat_label="Kevin Yan",
        chat_type="私聊",
        text="first",
        enqueued_reason="r1",
    )
    auto_reply_queue.append(
        notification_key=key,
        chat_label="Kevin Yan",
        chat_type="私聊",
        text="second",
        enqueued_reason="r2",
    )
    pending = auto_reply_queue.list_pending()
    assert len(pending) == 1
    assert pending[0].text == "second"
    assert pending[0].enqueued_reason == "r2"


def test_remove_existing_item(_hermetic_inbox: Path) -> None:
    auto_reply_queue.append(
        notification_key="k1",
        chat_label="A",
        chat_type="私聊",
        text="t",
        enqueued_reason="r",
    )
    [item] = auto_reply_queue.list_pending()
    assert auto_reply_queue.remove(item.notification_key, item.ts) is True
    assert auto_reply_queue.list_pending() == []


def test_remove_when_no_file(_hermetic_inbox: Path) -> None:
    assert auto_reply_queue.remove("nope", "2026-01-01T00:00:00+00:00") is False
