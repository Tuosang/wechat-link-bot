"""Tests for auto_reply gating and prompt-file loading."""

from __future__ import annotations

from pathlib import Path

from wxbot.auto_reply import _read_prompt_template, _resolve_chat_label, should_auto_reply
from wxbot.config import AutoReplyConfig


def test_resolve_chat_label_private() -> None:
    # DM: sender == group (or sender empty); chat_type=私聊
    assert _resolve_chat_label({"group": "Kevin Yan", "sender": "Kevin Yan"}) == (
        "私聊",
        "Kevin Yan",
    )
    assert _resolve_chat_label({"group": "Kevin Yan", "sender": None}) == (
        "私聊",
        "Kevin Yan",
    )
    assert _resolve_chat_label({"group": "Kevin Yan", "sender": ""}) == (
        "私聊",
        "Kevin Yan",
    )


def test_resolve_chat_label_group() -> None:
    # Group chat: sender != group → 群聊
    assert _resolve_chat_label(
        {"group": "Bro，AI is coming", "sender": "Kevin Yan"}
    ) == ("群聊", "Bro，AI is coming")


def test_should_auto_reply_disabled() -> None:
    cfg = AutoReplyConfig(enabled=False, whitelist_chats=["Kevin Yan"])
    allow, reason = should_auto_reply(cfg, {"group": "Kevin Yan", "sender": "Kevin Yan"})
    assert allow is False
    assert "enabled=false" in reason


def test_should_auto_reply_empty_whitelist() -> None:
    cfg = AutoReplyConfig(enabled=True, whitelist_chats=[])
    allow, _ = should_auto_reply(cfg, {"group": "Kevin Yan", "sender": "Kevin Yan"})
    assert allow is False


def test_should_auto_reply_chat_not_whitelisted() -> None:
    cfg = AutoReplyConfig(enabled=True, whitelist_chats=["Kevin Yan"])
    allow, reason = should_auto_reply(
        cfg,
        {"group": "Bro，AI is coming", "sender": "Other"},
    )
    assert allow is False
    assert "not in whitelist" in reason


def test_should_auto_reply_match_dm() -> None:
    cfg = AutoReplyConfig(enabled=True, whitelist_chats=["Kevin Yan"])
    allow, reason = should_auto_reply(
        cfg,
        {"group": "Kevin Yan", "sender": "Kevin Yan"},
    )
    assert allow is True
    assert reason == "ok"


def test_should_auto_reply_match_group() -> None:
    cfg = AutoReplyConfig(enabled=True, whitelist_chats=["Bro，AI is coming"])
    allow, _ = should_auto_reply(
        cfg,
        {"group": "Bro，AI is coming", "sender": "Someone"},
    )
    assert allow is True


def test_read_prompt_template_strips_header(tmp_path: Path) -> None:
    p = tmp_path / "reply.md"
    p.write_text(
        "# Header\n\n这里是说明，不应该作为 prompt 内容\n\n---\n\n请用一句话总结：{title}\n",
        encoding="utf-8",
    )
    out = _read_prompt_template(p, config_dir=tmp_path)
    assert out is not None
    assert "Header" not in out
    assert "{title}" in out


def test_read_prompt_template_relative_path(tmp_path: Path) -> None:
    sub = tmp_path / "prompts"
    sub.mkdir()
    p = sub / "reply.md"
    p.write_text("---\nbody {title}", encoding="utf-8")
    out = _read_prompt_template(Path("prompts/reply.md"), config_dir=tmp_path)
    assert out == "body {title}"


def test_read_prompt_template_missing_returns_none(tmp_path: Path) -> None:
    out = _read_prompt_template(Path("nope.md"), config_dir=tmp_path)
    assert out is None


# --------------------------------------------------------------- fallback text


from wxbot.auto_reply import _fallback_reply_text


def test_fallback_reply_text_with_title() -> None:
    out = _fallback_reply_text(title="Kimi K2.6 发布并开源", vault_label="X Lab 知识库")
    assert out is not None
    assert "Kimi K2.6 发布并开源" in out
    assert "X Lab 知识库" in out
    assert "限流" in out  # explicit failure mode mentioned


def test_fallback_reply_text_truncates_long_title() -> None:
    long = "标题" * 30  # 60 CJK chars
    out = _fallback_reply_text(title=long, vault_label="X Lab")
    assert out is not None
    assert "…" in out
    # Truncated at 40 chars + ellipsis
    assert "标题" * 40 not in out


def test_fallback_reply_text_no_title_returns_none() -> None:
    assert _fallback_reply_text(title=None, vault_label="X Lab") is None
    assert _fallback_reply_text(title="", vault_label="X Lab") is None
    assert _fallback_reply_text(title="   ", vault_label="X Lab") is None


# ----------------------------------------------------- _ensure_chat_active


import asyncio
from unittest.mock import AsyncMock

from wxbot.auto_reply import _ensure_chat_active


class _FakeAdb:
    """Minimal AdbDriver stub: only `shell()` is exercised."""

    def __init__(self, responses: dict[str, str]) -> None:
        # Map command tuple-prefix -> stdout text.
        self.responses = responses
        self.calls: list[tuple[str, ...]] = []

    async def shell(self, argv, *, device_serial=None, timeout=20.0):  # type: ignore[no-untyped-def]
        self.calls.append(tuple(argv))
        # Return the first response whose key prefix-matches.
        for key, val in self.responses.items():
            parts = tuple(key.split())
            if tuple(argv)[: len(parts)] == parts:
                return val
        return ""


def test_ensure_chat_active_locked_screen() -> None:
    adb = _FakeAdb({
        "input keyevent KEYCODE_WAKEUP": "",
        "dumpsys window": "    mFocusedWindow=Window{abc Bouncer}\n",
        "dumpsys display": "mState=ON",
    })
    ok, reason = asyncio.run(_ensure_chat_active(adb))
    assert ok is False
    assert "Bouncer" in reason or "locked" in reason


def test_ensure_chat_active_no_display_on() -> None:
    adb = _FakeAdb({
        "input keyevent KEYCODE_WAKEUP": "",
        "dumpsys window": "    mFocusedWindow=NotificationShade",
        "dumpsys display": "mState=OFF\nmState=OFF",
    })
    ok, reason = asyncio.run(_ensure_chat_active(adb))
    assert ok is False
    assert "display" in reason.lower() or "ON state" in reason


def test_ensure_chat_active_chat_focused() -> None:
    adb = _FakeAdb({
        "input keyevent KEYCODE_WAKEUP": "",
        # First and only dumpsys window already has ChattingMainUI focused.
        "dumpsys window": (
            "  mFocusedWindow=Window{xyz com.tencent.mm/.ui.chatting.variants.ChattingMainUI}\n"
        ),
        "dumpsys display": "mState=ON",
    })
    ok, reason = asyncio.run(_ensure_chat_active(adb))
    assert ok is True
    assert reason == "ok"


def test_ensure_chat_active_chat_never_focused() -> None:
    adb = _FakeAdb({
        "input keyevent KEYCODE_WAKEUP": "",
        # mFocusedWindow stays on launcher — Activity got BAL-killed.
        "dumpsys window": "  mFocusedWindow=Window{abc com.sec.android.app.launcher}",
        "dumpsys display": "mState=ON",
    })
    # Speed up by patching the timeout
    import wxbot.auto_reply as ar
    orig = ar._CHAT_FOCUS_TIMEOUT_S
    ar._CHAT_FOCUS_TIMEOUT_S = 0.5
    try:
        ok, reason = asyncio.run(_ensure_chat_active(adb))
    finally:
        ar._CHAT_FOCUS_TIMEOUT_S = orig
    assert ok is False
    assert "ChattingMainUI" in reason
