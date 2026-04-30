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


# --------------------------------------------------------- no-match receipt text


from wxbot.auto_reply import _no_match_reply_text


def test_no_match_reply_text_with_title() -> None:
    out = _no_match_reply_text(title="Z Potentials 周报", reason="no_match")
    assert out is not None
    assert "Z Potentials 周报" in out
    assert "找不到正文链接" in out
    assert "no_match" in out


def test_no_match_reply_text_truncates_long_title() -> None:
    long = "标题" * 30  # 60 CJK chars
    out = _no_match_reply_text(title=long, reason="no_match")
    assert out is not None
    assert "…" in out
    assert "标题" * 40 not in out


def test_no_match_reply_text_no_title_returns_none() -> None:
    assert _no_match_reply_text(title=None, reason="no_match") is None
    assert _no_match_reply_text(title="", reason="no_match") is None
    assert _no_match_reply_text(title="   ", reason="no_match") is None


def test_no_match_reply_text_surfaces_reason() -> None:
    out = _no_match_reply_text(title="某文章", reason="sogou_blocked")
    assert out is not None
    assert "sogou_blocked" in out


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


# ----------------------------- mac_applescript dispatch from auto_reply_after_dispatch


def test_auto_reply_dispatches_to_mac_applescript(tmp_path: Path) -> None:
    """When reply_cfg.method == 'mac_applescript', the pipeline must call
    reply_mac.send_via_applescript(chat_label, text) and skip ADB / a11y /
    open_chat / focus checks entirely."""
    from unittest.mock import AsyncMock, MagicMock, patch

    from wxbot.auto_reply import auto_reply_after_dispatch
    from wxbot.config import AutoReplyConfig, ReplyConfig
    from wxbot.obsidian_writer import ParsedArticle

    # Set up a prompt file (auto_reply requires it for the article path).
    prompt = tmp_path / "reply.md"
    prompt.write_text("---\nbody {title}", encoding="utf-8")

    article = ParsedArticle(
        title="测试标题",
        account="某公众号",
        description=None,
        body_text="正文内容",
        canonical_url="https://mp.weixin.qq.com/s/abc",
    )

    auto_reply_cfg = AutoReplyConfig(
        enabled=True,
        whitelist_chats=["TestChat"],
        prompt_path=prompt,
        vault_label="X Lab",
    )
    reply_cfg = ReplyConfig(method="mac_applescript")

    server = MagicMock()
    server.send_request = AsyncMock()
    adb = MagicMock()
    adb.shell = AsyncMock(return_value="")

    fake_send = AsyncMock()

    with patch("wxbot.auto_reply.summarize_for_reply", return_value="一句话摘要"), \
         patch("wxbot.auto_reply.send_via_applescript", fake_send):
        asyncio.run(
            auto_reply_after_dispatch(
                server=server,
                adb=adb,
                notification_key="key123",
                article=article,
                context={"group": "TestChat", "sender": "TestChat", "title": "测试标题"},
                auto_reply_cfg=auto_reply_cfg,
                reply_cfg=reply_cfg,
                config_dir=tmp_path,
            )
        )

    # send_via_applescript called once with chat_label=TestChat and the
    # composed final_text (containing the summary + vault label suffix).
    assert fake_send.await_count == 1
    args, kwargs = fake_send.call_args
    assert args[0] == "TestChat"
    assert "一句话摘要" in args[1]
    assert "X Lab" in args[1]

    # The phone-side machinery must NOT be touched.
    assert server.send_request.await_count == 0
    assert adb.shell.await_count == 0


# ------------------------------------------------------- send_no_match_receipt


def test_send_no_match_receipt_sends_via_applescript() -> None:
    """When auto_reply is enabled, the chat is whitelisted, and we have a
    title, send_no_match_receipt fires the receipt via mac_applescript and
    never touches phone machinery."""
    from unittest.mock import AsyncMock, patch

    from wxbot.auto_reply import send_no_match_receipt
    from wxbot.config import AutoReplyConfig, ReplyConfig

    auto_reply_cfg = AutoReplyConfig(
        enabled=True,
        whitelist_chats=["Kevin Yan"],
        prompt_path=Path("prompts/reply.md"),
        vault_label="X Lab",
    )
    reply_cfg = ReplyConfig(method="mac_applescript")

    fake_send = AsyncMock()
    with patch("wxbot.auto_reply.send_via_applescript", fake_send):
        asyncio.run(
            send_no_match_receipt(
                title="Z Potentials | 某篇文章",
                reason="no_match",
                notification_key="key999",
                context={"group": "Kevin Yan", "sender": "Kevin Yan"},
                auto_reply_cfg=auto_reply_cfg,
                reply_cfg=reply_cfg,
            )
        )

    assert fake_send.await_count == 1
    chat_label, text = fake_send.call_args[0]
    assert chat_label == "Kevin Yan"
    assert "Z Potentials" in text
    assert "找不到正文链接" in text
    assert "no_match" in text


def test_send_no_match_receipt_skips_when_chat_not_whitelisted() -> None:
    from unittest.mock import AsyncMock, patch

    from wxbot.auto_reply import send_no_match_receipt
    from wxbot.config import AutoReplyConfig, ReplyConfig

    auto_reply_cfg = AutoReplyConfig(
        enabled=True,
        whitelist_chats=["SomeoneElse"],
        prompt_path=Path("prompts/reply.md"),
        vault_label="X Lab",
    )
    reply_cfg = ReplyConfig(method="mac_applescript")

    fake_send = AsyncMock()
    with patch("wxbot.auto_reply.send_via_applescript", fake_send):
        asyncio.run(
            send_no_match_receipt(
                title="某文章",
                reason="no_match",
                notification_key="key999",
                context={"group": "Kevin Yan", "sender": "Kevin Yan"},
                auto_reply_cfg=auto_reply_cfg,
                reply_cfg=reply_cfg,
            )
        )
    assert fake_send.await_count == 0


def test_send_no_match_receipt_skips_when_no_title() -> None:
    from unittest.mock import AsyncMock, patch

    from wxbot.auto_reply import send_no_match_receipt
    from wxbot.config import AutoReplyConfig, ReplyConfig

    auto_reply_cfg = AutoReplyConfig(
        enabled=True,
        whitelist_chats=["Kevin Yan"],
        prompt_path=Path("prompts/reply.md"),
        vault_label="X Lab",
    )
    reply_cfg = ReplyConfig(method="mac_applescript")

    fake_send = AsyncMock()
    with patch("wxbot.auto_reply.send_via_applescript", fake_send):
        asyncio.run(
            send_no_match_receipt(
                title=None,
                reason="no_card_detected",
                notification_key="key999",
                context={"group": "Kevin Yan", "sender": "Kevin Yan"},
                auto_reply_cfg=auto_reply_cfg,
                reply_cfg=reply_cfg,
            )
        )
    assert fake_send.await_count == 0


def test_send_no_match_receipt_skips_for_non_applescript_method() -> None:
    """The receipt path is only implemented for mac_applescript today.
    Other methods are deprecated per CLAUDE.md §7 and would need open_chat,
    which we don't have a reliable key for in the no-match path."""
    from unittest.mock import AsyncMock, patch

    from wxbot.auto_reply import send_no_match_receipt
    from wxbot.config import AutoReplyConfig, ReplyConfig

    auto_reply_cfg = AutoReplyConfig(
        enabled=True,
        whitelist_chats=["Kevin Yan"],
        prompt_path=Path("prompts/reply.md"),
        vault_label="X Lab",
    )
    reply_cfg = ReplyConfig(method="accessibility")

    fake_send = AsyncMock()
    with patch("wxbot.auto_reply.send_via_applescript", fake_send):
        asyncio.run(
            send_no_match_receipt(
                title="某文章",
                reason="no_match",
                notification_key="key999",
                context={"group": "Kevin Yan", "sender": "Kevin Yan"},
                auto_reply_cfg=auto_reply_cfg,
                reply_cfg=reply_cfg,
            )
        )
    assert fake_send.await_count == 0


def test_auto_reply_plain_text_uses_opus_when_available() -> None:
    """When Opus returns a one-liner, send it via mac_applescript verbatim."""
    from unittest.mock import AsyncMock, patch

    from wxbot.auto_reply import auto_reply_plain_text
    from wxbot.config import AutoReplyConfig, ReplyConfig

    auto_reply_cfg = AutoReplyConfig(
        enabled=True,
        whitelist_chats=["Kevin Yan"],
        prompt_path=Path("prompts/reply_summary.md"),
        vault_label="X Lab",
    )
    reply_cfg = ReplyConfig(method="mac_applescript")

    fake_send = AsyncMock()
    with patch("wxbot.auto_reply._compose_plain_text_reply", return_value="还在改 wxbot 呢"), \
         patch("wxbot.auto_reply.send_via_applescript", fake_send):
        asyncio.run(
            auto_reply_plain_text(
                message_text="今天忙什么呢",
                context={"group": "Kevin Yan", "sender": "Kevin Yan"},
                auto_reply_cfg=auto_reply_cfg,
                reply_cfg=reply_cfg,
            )
        )

    assert fake_send.await_count == 1
    chat_label, text = fake_send.call_args[0]
    assert chat_label == "Kevin Yan"
    assert text == "还在改 wxbot 呢"


def test_auto_reply_plain_text_falls_back_to_receipt_when_opus_unavailable() -> None:
    """When Opus returns None (no SDK / no creds / call failed), still send
    a hardcoded receipt so the user knows the bot is alive."""
    from unittest.mock import AsyncMock, patch

    from wxbot.auto_reply import auto_reply_plain_text
    from wxbot.config import AutoReplyConfig, ReplyConfig

    auto_reply_cfg = AutoReplyConfig(
        enabled=True,
        whitelist_chats=["Kevin Yan"],
        prompt_path=Path("prompts/reply_summary.md"),
        vault_label="X Lab",
    )
    reply_cfg = ReplyConfig(method="mac_applescript")

    fake_send = AsyncMock()
    with patch("wxbot.auto_reply._compose_plain_text_reply", return_value=None), \
         patch("wxbot.auto_reply.send_via_applescript", fake_send):
        asyncio.run(
            auto_reply_plain_text(
                message_text="hi",
                context={"group": "Kevin Yan", "sender": "Kevin Yan"},
                auto_reply_cfg=auto_reply_cfg,
                reply_cfg=reply_cfg,
            )
        )

    assert fake_send.await_count == 1
    _, text = fake_send.call_args[0]
    assert text == "收到 ✓"


def test_auto_reply_plain_text_skips_when_chat_not_whitelisted() -> None:
    from unittest.mock import AsyncMock, patch

    from wxbot.auto_reply import auto_reply_plain_text
    from wxbot.config import AutoReplyConfig, ReplyConfig

    auto_reply_cfg = AutoReplyConfig(
        enabled=True,
        whitelist_chats=["SomeoneElse"],
        prompt_path=Path("prompts/reply_summary.md"),
        vault_label="X Lab",
    )
    reply_cfg = ReplyConfig(method="mac_applescript")

    fake_send = AsyncMock()
    with patch("wxbot.auto_reply._compose_plain_text_reply", return_value="x"), \
         patch("wxbot.auto_reply.send_via_applescript", fake_send):
        asyncio.run(
            auto_reply_plain_text(
                message_text="hi",
                context={"group": "Kevin Yan", "sender": "Kevin Yan"},
                auto_reply_cfg=auto_reply_cfg,
                reply_cfg=reply_cfg,
            )
        )
    assert fake_send.await_count == 0


def test_auto_reply_plain_text_enqueues_on_applescript_failure(
    tmp_path, monkeypatch
) -> None:
    """AppleScript failure → queued for the flush loop, same shape as the
    other reply paths."""
    from unittest.mock import AsyncMock, patch

    from wxbot import auto_reply_queue
    from wxbot.auto_reply import auto_reply_plain_text
    from wxbot.config import AutoReplyConfig, ReplyConfig

    monkeypatch.setenv("WXBOT_INBOX_DIR", str(tmp_path))

    auto_reply_cfg = AutoReplyConfig(
        enabled=True,
        whitelist_chats=["Kevin Yan"],
        prompt_path=Path("prompts/reply_summary.md"),
        vault_label="X Lab",
    )
    reply_cfg = ReplyConfig(method="mac_applescript")

    fake_send = AsyncMock(side_effect=RuntimeError("wechat_not_running"))

    with patch("wxbot.auto_reply._compose_plain_text_reply", return_value="一句话回应"), \
         patch("wxbot.auto_reply.send_via_applescript", fake_send):
        asyncio.run(
            auto_reply_plain_text(
                message_text="测试消息",
                context={"group": "Kevin Yan", "sender": "Kevin Yan"},
                auto_reply_cfg=auto_reply_cfg,
                reply_cfg=reply_cfg,
            )
        )

    assert fake_send.await_count == 1
    pending = auto_reply_queue.list_pending()
    assert len(pending) == 1
    assert pending[0].chat_label == "Kevin Yan"
    assert pending[0].text == "一句话回应"
    assert "plain_text_mac_applescript_failed" in pending[0].enqueued_reason


def test_send_no_match_receipt_enqueues_on_applescript_failure(
    tmp_path, monkeypatch
) -> None:
    """When the AppleScript call raises, the receipt should land in the
    auto_reply_queue so the flush loop can retry — same recovery shape as
    the main auto_reply_after_dispatch path."""
    from unittest.mock import AsyncMock, patch

    from wxbot import auto_reply_queue
    from wxbot.auto_reply import send_no_match_receipt
    from wxbot.config import AutoReplyConfig, ReplyConfig

    monkeypatch.setenv("WXBOT_INBOX_DIR", str(tmp_path))

    auto_reply_cfg = AutoReplyConfig(
        enabled=True,
        whitelist_chats=["Kevin Yan"],
        prompt_path=Path("prompts/reply.md"),
        vault_label="X Lab",
    )
    reply_cfg = ReplyConfig(method="mac_applescript")

    fake_send = AsyncMock(side_effect=RuntimeError("wechat_not_running"))

    with patch("wxbot.auto_reply.send_via_applescript", fake_send):
        asyncio.run(
            send_no_match_receipt(
                title="某文章",
                reason="no_match",
                notification_key="key999",
                context={"group": "Kevin Yan", "sender": "Kevin Yan"},
                auto_reply_cfg=auto_reply_cfg,
                reply_cfg=reply_cfg,
            )
        )

    assert fake_send.await_count == 1
    pending = auto_reply_queue.list_pending()
    assert len(pending) == 1
    assert pending[0].chat_label == "Kevin Yan"
    assert "找不到正文链接" in pending[0].text
    assert "no_match_mac_applescript_failed" in pending[0].enqueued_reason
