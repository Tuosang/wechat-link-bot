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
