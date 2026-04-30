"""Tests for MessagingStyle EXTRA_MESSAGES expansion in DecisionEngine.

Background: WeChat coalesces multiple messages from one chat under one
notification key. EXTRA_TEXT then shows only an aggregate "[N条]X: latest"
summary — the prior N-1 message bodies are gone. EXTRA_MESSAGES preserves
each original body. The APK forwards both; the engine prefers messages
when non-empty.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from wxbot.decision import DecisionEngine, TriggerEvent


def _make_engine() -> tuple[DecisionEngine, list[TriggerEvent]]:
    captured: list[TriggerEvent] = []

    async def handler(trig: TriggerEvent) -> None:
        captured.append(trig)

    engine = DecisionEngine(
        target_groups=[],
        my_names=["Bot"],
        capture_mode="all",
    )
    engine.set_trigger_handler(handler)
    return engine, captured


def _event(
    *,
    title: str,
    text: str,
    key: str = "K1",
    messages: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "key": key,
        "package": "com.tencent.mm",
        "post_time_ms": 0,
        "title": title,
        "text": text,
        "messages": messages or [],
    }
    return {"id": "x", "type": "event", "kind": "notification.posted", "data": data}


@pytest.mark.asyncio
async def test_messages_expand_into_per_message_triggers() -> None:
    engine, captured = _make_engine()
    # WeChat coalesced "[3条]" — only EXTRA_TEXT visible would be the latest.
    # MessagingStyle preserves all three bodies.
    ev = _event(
        title="AI 同学会",
        text="[3条]Kevin Yan: 看这个 https://mp.weixin.qq.com/s/THIRD",
        messages=[
            {"text": "https://mp.weixin.qq.com/s/FIRST", "sender": "Kevin Yan", "time_ms": 1},
            {"text": "中间一条文字消息", "sender": "Kevin Yan", "time_ms": 2},
            {"text": "看这个 https://mp.weixin.qq.com/s/THIRD", "sender": "Kevin Yan", "time_ms": 3},
        ],
    )
    await engine.on_event(ev)

    # First and third should fire (both have URLs); middle is plain text and
    # gets dropped by the "no_content" gate in all-mode.
    urls = [u for trig in captured for u in trig.urls]
    assert "https://mp.weixin.qq.com/s/FIRST" in urls, urls
    assert "https://mp.weixin.qq.com/s/THIRD" in urls, urls
    assert len(captured) == 2, f"expected 2 triggers, got {len(captured)}: {urls}"


@pytest.mark.asyncio
async def test_no_messages_falls_back_to_text() -> None:
    engine, captured = _make_engine()
    ev = _event(
        title="AI 同学会",
        text="Kevin Yan: 单条 https://mp.weixin.qq.com/s/SOLO",
        messages=[],
    )
    await engine.on_event(ev)
    assert len(captured) == 1
    assert captured[0].urls == ["https://mp.weixin.qq.com/s/SOLO"]


@pytest.mark.asyncio
async def test_repeat_post_with_same_messages_is_deduped() -> None:
    """When a new message arrives, NotificationListener re-fires with the
    full messages array (now including the new entry). Already-seen messages
    must not re-trigger."""
    engine, captured = _make_engine()

    ev1 = _event(
        title="g",
        text="...",
        messages=[
            {"text": "https://mp.weixin.qq.com/s/A", "sender": "U", "time_ms": 1},
        ],
    )
    ev2 = _event(
        title="g",
        text="...",
        messages=[
            {"text": "https://mp.weixin.qq.com/s/A", "sender": "U", "time_ms": 1},
            {"text": "https://mp.weixin.qq.com/s/B", "sender": "U", "time_ms": 2},
        ],
    )
    await engine.on_event(ev1)
    await engine.on_event(ev2)

    urls = [u for trig in captured for u in trig.urls]
    assert urls.count("https://mp.weixin.qq.com/s/A") == 1, urls
    assert urls.count("https://mp.weixin.qq.com/s/B") == 1, urls


@pytest.mark.asyncio
async def test_messages_with_sender_prefix_already_present() -> None:
    """If a message body already starts with the sender, don't double-prefix."""
    engine, captured = _make_engine()
    ev = _event(
        title="g",
        text="...",
        messages=[
            {"text": "Kevin: https://mp.weixin.qq.com/s/X", "sender": "Kevin"},
        ],
    )
    await engine.on_event(ev)
    assert len(captured) == 1
    assert captured[0].sender == "Kevin"


# ---------------------------------------- plain-text DM auto-reply trigger


def _make_engine_with_plain_text(whitelist: set[str]) -> tuple[DecisionEngine, list[TriggerEvent]]:
    captured: list[TriggerEvent] = []

    async def handler(trig: TriggerEvent) -> None:
        captured.append(trig)

    engine = DecisionEngine(
        target_groups=[],
        my_names=["Bot"],
        capture_mode="all",
        plain_text_reply_chats=whitelist,
    )
    engine.set_trigger_handler(handler)
    return engine, captured


@pytest.mark.asyncio
async def test_plain_text_dm_in_whitelist_fires_trigger() -> None:
    engine, captured = _make_engine_with_plain_text({"Kevin Yan"})
    # WeChat DM notifications carry no "Name: msg" prefix — the title IS the
    # contact name, the body is the raw message.
    ev = _event(title="Kevin Yan", text="今天忙什么呢")
    await engine.on_event(ev)
    assert len(captured) == 1
    trig = captured[0]
    assert trig.plain_text is True
    assert trig.group_name == "Kevin Yan"
    assert trig.message_text == "今天忙什么呢"
    assert trig.urls == []
    assert trig.has_card_hint is False


@pytest.mark.asyncio
async def test_plain_text_dm_not_in_whitelist_is_dropped() -> None:
    engine, captured = _make_engine_with_plain_text({"Kevin Yan"})
    ev = _event(title="某陌生人", text="hi")
    await engine.on_event(ev)
    assert captured == []


@pytest.mark.asyncio
async def test_plain_text_with_card_hint_does_not_fire_plain_text_branch() -> None:
    """A `[图片]`-only DM should still be dropped — we don't reply to image
    notifications because there's nothing to reflect."""
    engine, captured = _make_engine_with_plain_text({"Kevin Yan"})
    ev = _event(title="Kevin Yan", text="[图片]")
    await engine.on_event(ev)
    assert captured == []


@pytest.mark.asyncio
async def test_plain_text_url_message_takes_url_branch_not_plain_text() -> None:
    """When the DM has a URL, it should fire the URL trigger (plain_text=False)
    so the existing capture pipeline runs, not the plain-text reply branch.

    Uses the explicit-sender notification format ("Name: body") that WeChat
    sometimes produces for DMs (cf. real inbox.jsonl entries with
    sender="Kevin Yan" alongside ones with sender=null)."""
    engine, captured = _make_engine_with_plain_text({"Kevin Yan"})
    ev = _event(
        title="Kevin Yan",
        text="Kevin Yan: 看这个 https://mp.weixin.qq.com/s/SOMETHING",
    )
    await engine.on_event(ev)
    assert len(captured) == 1
    assert captured[0].plain_text is False
    assert captured[0].urls == ["https://mp.weixin.qq.com/s/SOMETHING"]


@pytest.mark.asyncio
async def test_plain_text_group_message_does_not_fire() -> None:
    """Group plain text (with parsed sender ≠ title) is intentionally still
    dropped — that's the @Bot-with-context P2 task, not this one."""
    engine, captured = _make_engine_with_plain_text({"Kevin Yan", "AI 同学会"})
    # Group format: "Sender: body". sender != title.
    ev = _event(title="AI 同学会", text="Kevin Yan: 大家好")
    await engine.on_event(ev)
    assert captured == []


@pytest.mark.asyncio
async def test_plain_text_dm_dedups_repeat_post() -> None:
    engine, captured = _make_engine_with_plain_text({"Kevin Yan"})
    ev = _event(title="Kevin Yan", text="今天忙什么呢")
    await engine.on_event(ev)
    await engine.on_event(ev)  # same key + text within TTL
    assert len(captured) == 1


@pytest.mark.asyncio
async def test_plain_text_disabled_when_whitelist_empty() -> None:
    """No whitelist ⇒ plain-text branch is dead — same behaviour as before
    this feature was added."""
    engine, captured = _make_engine_with_plain_text(set())
    ev = _event(title="Kevin Yan", text="hello")
    await engine.on_event(ev)
    assert captured == []
