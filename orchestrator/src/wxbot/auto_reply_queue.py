"""Persistent queue for auto-replies that couldn't fire immediately.

When :func:`auto_reply.auto_reply_after_dispatch` finds the device in a
state that won't survive the open_chat → tap → send sequence (screen off,
locked, ChattingMainUI killed by BAL), we don't drop the reply on the
floor. We append a record to ``~/Documents/wxbot-inbox/auto_reply_queue.jsonl``
and let the background flush loop in :mod:`wxbot.main` retry once the
device looks ready (screen on, unlocked, WeChat in foreground).

Each queued line:

    {
      "notification_key": "0|com.tencent.mm|-1960395630|null|10360",
      "chat_label": "Kevin Yan",
      "chat_type": "私聊",
      "text": "...，已收录到 X Lab 知识库 ✓",
      "ts": "2026-04-26T11:09:26+08:00",
      "enqueued_reason": "screen locked (Bouncer)"
    }

API mirrors :mod:`wxbot.dedup`: append-only writes, full read on each
flush attempt, atomic rewrite on remove. Queue depth is small (single-digit
to maybe-dozens) so re-reading per cycle is cheap.

The queue file lives next to ``inbox.jsonl`` (honoring ``WXBOT_INBOX_DIR``
override) so users have one place to inspect the wxbot state.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

import structlog

logger = structlog.get_logger(__name__)

_DEFAULT_INBOX_DIR: Path = Path("~/Documents/wxbot-inbox").expanduser()
_QUEUE_FILE_NAME: str = "auto_reply_queue.jsonl"

# Cross-thread lock so concurrent enqueue/remove from the dispatch path
# and the flush loop don't interleave half-written lines.
_QUEUE_LOCK = threading.Lock()


@dataclass(frozen=True)
class PendingReply:
    """One queued auto-reply waiting for a device-ready window."""

    notification_key: str
    chat_label: str
    chat_type: str  # "私聊" | "群聊"
    text: str
    ts: str  # ISO 8601 (with timezone)
    enqueued_reason: str

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)

    @classmethod
    def from_json(cls, line: str) -> "PendingReply | None":
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            return None
        try:
            return cls(
                notification_key=str(data["notification_key"]),
                chat_label=str(data["chat_label"]),
                chat_type=str(data["chat_type"]),
                text=str(data["text"]),
                ts=str(data["ts"]),
                enqueued_reason=str(data.get("enqueued_reason", "")),
            )
        except KeyError:
            return None


def _resolve_queue_path() -> Path:
    override = os.environ.get("WXBOT_INBOX_DIR")
    base = Path(override).expanduser() if override else _DEFAULT_INBOX_DIR
    return base / _QUEUE_FILE_NAME


def append(
    *,
    notification_key: str,
    chat_label: str,
    chat_type: str,
    text: str,
    enqueued_reason: str,
) -> None:
    """Append one PendingReply to the queue. Thread-safe.

    De-duplicates: if a record with the same ``notification_key`` is
    already pending, replaces it with the new text/reason instead of
    growing the queue (avoids spamming the chat with stale captures
    from re-fired notifications).
    """
    item = PendingReply(
        notification_key=notification_key,
        chat_label=chat_label,
        chat_type=chat_type,
        text=text,
        ts=datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        enqueued_reason=enqueued_reason,
    )
    path = _resolve_queue_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _QUEUE_LOCK:
        existing = _read_locked(path) if path.exists() else []
        kept = [p for p in existing if p.notification_key != notification_key]
        kept.append(item)
        _write_locked(path, kept)
    logger.info(
        "auto_reply_queue.appended",
        chat_label=chat_label,
        chars=len(text),
        reason=enqueued_reason,
        depth=len(kept),
    )


def list_pending() -> list[PendingReply]:
    """Read all queued items, oldest first. Returns empty list if no queue."""
    path = _resolve_queue_path()
    if not path.exists():
        return []
    with _QUEUE_LOCK:
        return _read_locked(path)


def remove(notification_key: str, ts: str) -> bool:
    """Remove one queue item identified by (notification_key, ts).

    Both fields together uniquely identify a record. Returns True if a
    matching item was removed, False otherwise.
    """
    path = _resolve_queue_path()
    if not path.exists():
        return False
    with _QUEUE_LOCK:
        existing = _read_locked(path)
        kept = [
            p for p in existing
            if not (p.notification_key == notification_key and p.ts == ts)
        ]
        if len(kept) == len(existing):
            return False
        _write_locked(path, kept)
        logger.info(
            "auto_reply_queue.removed",
            notification_key=notification_key,
            depth=len(kept),
        )
        return True


def depth() -> int:
    return len(list_pending())


# ----------------------------------------------------------- internal helpers


def _read_locked(path: Path) -> list[PendingReply]:
    """Caller must hold _QUEUE_LOCK."""
    out: list[PendingReply] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            item = PendingReply.from_json(line)
            if item is None:
                logger.warning("auto_reply_queue.skip_corrupt_line")
                continue
            out.append(item)
    return out


def _write_locked(path: Path, items: list[PendingReply]) -> None:
    """Caller must hold _QUEUE_LOCK. Writes atomically via rename."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for item in items:
            fh.write(item.to_json())
            fh.write("\n")
    os.replace(tmp, path)


__all__ = [
    "PendingReply",
    "append",
    "list_pending",
    "remove",
    "depth",
]
