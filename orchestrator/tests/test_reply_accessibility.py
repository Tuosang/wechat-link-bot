"""Tests for the AccessibilityService reply path (method='accessibility').

We never reach a real device here; the focus is verifying that
``send_via_accessibility`` issues exactly one ``send_text_to_chat`` request
to the WS server and that each ``RpcError`` code is translated to a
distinguishable RuntimeError message that the user can act on.

Real end-to-end validation requires the user to install the rebuilt APK,
flip Settings > Accessibility > wxbot bridge ON, then watch the
orchestrator's logs while wxbot fires ``send_text_to_chat``.
"""

from __future__ import annotations

import asyncio

import pytest

from wxbot.reply import send_via_accessibility
from wxbot.ws_server import NotConnectedError, RpcError


class _FakeServer:
    """WsServer stand-in. Records each send_request call and returns/raises
    whatever the test scripted via ``next_result``."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str], float]] = []
        # Set to either a return value (dict|None) or an Exception instance.
        self.next_result: object = {"ok": True}

    async def send_request(
        self,
        cmd: str,
        args: dict[str, str] | None = None,
        *,
        timeout: float = 15.0,
    ) -> dict[str, str] | None:
        self.calls.append((cmd, dict(args or {}), timeout))
        if isinstance(self.next_result, Exception):
            raise self.next_result
        return self.next_result  # type: ignore[return-value]


def test_send_via_accessibility_sends_correct_request() -> None:
    server = _FakeServer()
    asyncio.run(send_via_accessibility(server, "0|com.tencent.mm|1|null|1", "你好"))
    assert len(server.calls) == 1
    cmd, args, timeout = server.calls[0]
    assert cmd == "send_text_to_chat"
    assert args == {"key": "0|com.tencent.mm|1|null|1", "text": "你好"}
    # Timeout must be generous enough to allow the APK's settle delay (~1.1s)
    # plus WeChat cold-start; the default is 15s.
    assert timeout >= 10.0


def test_send_via_accessibility_rejects_empty_text() -> None:
    server = _FakeServer()
    with pytest.raises(ValueError, match="non-empty"):
        asyncio.run(send_via_accessibility(server, "k", "   "))
    # No request should have been issued.
    assert server.calls == []


def test_send_via_accessibility_translates_accessibility_not_enabled() -> None:
    server = _FakeServer()
    server.next_result = RpcError(
        "accessibility_not_enabled", "WxbotAccessibilityService not bound"
    )
    with pytest.raises(RuntimeError, match="accessibility_not_enabled"):
        asyncio.run(send_via_accessibility(server, "k", "x"))


def test_send_via_accessibility_translates_node_not_found() -> None:
    server = _FakeServer()
    server.next_result = RpcError("node_not_found", "input field not located")
    with pytest.raises(RuntimeError, match="node_not_found"):
        asyncio.run(send_via_accessibility(server, "k", "x"))


def test_send_via_accessibility_translates_key_not_found() -> None:
    server = _FakeServer()
    server.next_result = RpcError("key_not_found", "no PendingIntent cached")
    with pytest.raises(RuntimeError, match="key_not_found"):
        asyncio.run(send_via_accessibility(server, "k", "x"))


def test_send_via_accessibility_translates_pending_intent_canceled() -> None:
    server = _FakeServer()
    server.next_result = RpcError("pending_intent_canceled", "...")
    with pytest.raises(RuntimeError, match="pending_intent_canceled"):
        asyncio.run(send_via_accessibility(server, "k", "x"))


def test_send_via_accessibility_translates_unknown_rpc_error() -> None:
    server = _FakeServer()
    server.next_result = RpcError("internal", "boom")
    with pytest.raises(RuntimeError, match="internal: boom"):
        asyncio.run(send_via_accessibility(server, "k", "x"))


def test_send_via_accessibility_propagates_not_connected() -> None:
    server = _FakeServer()
    server.next_result = NotConnectedError("no APK client")
    with pytest.raises(NotConnectedError):
        asyncio.run(send_via_accessibility(server, "k", "x"))


def test_send_via_accessibility_propagates_timeout() -> None:
    server = _FakeServer()
    server.next_result = asyncio.TimeoutError()
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(send_via_accessibility(server, "k", "x"))


# ------------------------------------------------------ config / dispatch wiring


def test_config_accepts_accessibility_method() -> None:
    """Round-trip a YAML config with method='accessibility' to make sure
    the validator doesn't reject it (regression check for _parse_reply)."""
    import textwrap
    from pathlib import Path

    import yaml

    from wxbot.config import _parse_reply

    raw = yaml.safe_load(textwrap.dedent("""\
        method: accessibility
        input_field_xy: [540, 2100]
        paste_button_offset: [0, -150]
        send_button_xy: [1000, 2100]
        gesture_delay_ms: 350
    """))
    cfg = _parse_reply(raw)
    assert cfg.method == "accessibility"
    # tuples preserved
    assert cfg.input_field_xy == (540, 2100)


def test_config_rejects_unknown_method() -> None:
    from wxbot.config import _parse_reply

    with pytest.raises(ValueError, match="reply.method"):
        _parse_reply({"method": "telepathy"})


def test_send_to_current_chat_rejects_accessibility_method() -> None:
    """The CLI entry point can't drive accessibility (no WsServer handle).
    Verify it raises a clear ValueError pointing the user at auto_reply.
    """
    from wxbot.reply import ReplyCoords, send_to_current_chat

    coords = ReplyCoords(gesture_delay_ms=0)
    with pytest.raises(ValueError, match="auto_reply"):
        asyncio.run(
            send_to_current_chat(
                "x", method="accessibility", coords=coords
            )
        )


# --------------------------------- auto_reply integration: accessibility branch


def test_auto_reply_uses_accessibility_branch_on_dispatch() -> None:
    """When reply_cfg.method == 'accessibility', auto_reply_after_dispatch
    must call send_via_accessibility ONCE with (server, key, text) and
    must NOT touch ADB / open_chat / _ensure_chat_active.
    """
    from pathlib import Path
    from unittest.mock import patch

    from wxbot.auto_reply import auto_reply_after_dispatch
    from wxbot.config import AutoReplyConfig, ReplyConfig

    server = _FakeServer()  # success default

    auto_reply_cfg = AutoReplyConfig(
        enabled=True,
        whitelist_chats=["Kevin Yan"],
        prompt_path=Path("nope.md"),  # we'll force article=None to skip read
        vault_label="X Lab",
    )
    reply_cfg = ReplyConfig(method="accessibility")

    # Capture send_via_accessibility invocations without doing real work.
    calls: list[tuple[object, str, str]] = []

    async def _fake_send(srv, key, text, **kw):  # type: ignore[no-untyped-def]
        calls.append((srv, key, text))

    with patch("wxbot.auto_reply.send_via_accessibility", new=_fake_send):
        asyncio.run(
            auto_reply_after_dispatch(
                server=server,  # type: ignore[arg-type]
                adb=None,  # type: ignore[arg-type]  # accessibility branch must not touch adb
                notification_key="K1",
                article=None,  # forces fallback text path
                context={
                    "group": "Kevin Yan",
                    "sender": "Kevin Yan",
                    "title": "test article",
                },
                auto_reply_cfg=auto_reply_cfg,
                reply_cfg=reply_cfg,
                config_dir=Path("/tmp"),
            )
        )

    assert len(calls) == 1
    _srv, key, text = calls[0]
    assert key == "K1"
    assert "test article" in text  # fallback embeds the title
    # And NO open_chat / ADB request was made.
    assert server.calls == []
