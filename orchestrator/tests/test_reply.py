"""Tests for wxbot.reply.

These tests exercise the reply pipelines without actually touching adb /
pbcopy. They mock subprocess and the AdbDriver so the assertions stay on
the **command sequences** that would be issued — that's the only contract
we can verify offline. Real end-to-end validation happens on the user's
phone (see docs/REPLY_SETUP.md).
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import patch

import pytest

from wxbot.reply import (
    KEYCODE_PASTE,
    ReplyCoords,
    paste_and_send_via_adb,
    send_to_current_chat,
    send_to_current_chat_via_clipboard,
    send_via_adbkeyboard,
    set_clipboard_mac,
)


class _RecordingAdb:
    """Stand-in for AdbDriver that records call sequence instead of execing."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    async def tap(self, x: int, y: int, *, device_serial: str | None = None) -> None:
        self.calls.append(("tap", (x, y), {"device_serial": device_serial}))

    async def long_press(
        self,
        x: int,
        y: int,
        duration_ms: int = 600,
        *,
        device_serial: str | None = None,
    ) -> None:
        self.calls.append(
            ("long_press", (x, y, duration_ms), {"device_serial": device_serial})
        )

    async def swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 300,
        *,
        device_serial: str | None = None,
    ) -> None:
        self.calls.append(
            ("swipe", (x1, y1, x2, y2, duration_ms), {"device_serial": device_serial})
        )

    async def key_event(
        self, keycode: int | str, *, device_serial: str | None = None
    ) -> None:
        self.calls.append(("key_event", (keycode,), {"device_serial": device_serial}))

    async def shell(
        self,
        argv: list[str],
        *,
        device_serial: str | None = None,
        timeout: float = 20.0,
    ) -> str:
        self.calls.append(
            ("shell", tuple(argv), {"device_serial": device_serial, "timeout": timeout})
        )
        return ""


@pytest.fixture
def adb() -> _RecordingAdb:
    return _RecordingAdb()


@pytest.fixture
def coords() -> ReplyCoords:
    # Use distinctive coords so off-by-one mistakes are visible in failures.
    return ReplyCoords(
        input_field_xy=(500, 2000),
        paste_button_offset=(10, -120),
        send_button_xy=(950, 2050),
        gesture_delay_ms=0,  # zero delay -> instant tests
    )


# ----------------------------------------------------------------- pbcopy


def test_set_clipboard_mac_invokes_pbcopy_with_shell_true() -> None:
    """pbcopy must run through ``shell=True`` (project convention, see module docstring)."""
    with patch("wxbot.reply.subprocess.run") as mock_run:
        mock_run.return_value.returncode = 0
        set_clipboard_mac("hello 你好")
    assert mock_run.call_count == 1
    args, kwargs = mock_run.call_args
    assert args[0] == "pbcopy"
    assert kwargs["shell"] is True
    assert kwargs["input"] == "hello 你好".encode("utf-8")


def test_set_clipboard_mac_raises_on_failure() -> None:
    with patch("wxbot.reply.subprocess.run") as mock_run:
        mock_run.return_value.returncode = 1
        with pytest.raises(RuntimeError, match="pbcopy failed"):
            set_clipboard_mac("x")


# ---------------------------------------------------- clipboard gesture path


def test_paste_and_send_emits_long_press_then_paste_tap_then_send_tap(
    adb: _RecordingAdb, coords: ReplyCoords
) -> None:
    asyncio.run(paste_and_send_via_adb(adb, coords))

    kinds = [c[0] for c in adb.calls]
    assert kinds == ["long_press", "tap", "tap"], kinds

    # 1. long-press at the input field
    assert adb.calls[0][1] == (500, 2000, 600)

    # 2. tap on the paste button = input_xy + offset
    assert adb.calls[1][1] == (510, 1880)  # 500+10, 2000-120

    # 3. tap on the send button
    assert adb.calls[2][1] == (950, 2050)


def test_send_to_current_chat_clipboard_chains_pbcopy_then_adb(
    adb: _RecordingAdb, coords: ReplyCoords
) -> None:
    with patch("wxbot.reply.subprocess.run") as mock_run:
        mock_run.return_value.returncode = 0
        asyncio.run(send_to_current_chat_via_clipboard("回复内容", adb, coords))

    # pbcopy fired exactly once before any adb command
    assert mock_run.call_count == 1
    assert mock_run.call_args.kwargs["input"] == "回复内容".encode("utf-8")

    # adb sequence still long-press, tap-paste, tap-send
    kinds = [c[0] for c in adb.calls]
    assert kinds == ["long_press", "tap", "tap"]


# ---------------------------------------------------------- adbkeyboard path


def test_send_via_adbkeyboard_focuses_then_broadcasts_then_taps_send(
    adb: _RecordingAdb, coords: ReplyCoords
) -> None:
    asyncio.run(send_via_adbkeyboard("中文测试 hello", adb, coords))

    # Sequence: tap input (focus) -> shell broadcast -> tap send
    kinds = [c[0] for c in adb.calls]
    assert kinds == ["tap", "shell", "tap"]

    # focus tap
    assert adb.calls[0][1] == (500, 2000)

    # shell argv is the ADBKeyBoard broadcast
    argv = adb.calls[1][1]
    assert argv[0] == "am"
    assert argv[1] == "broadcast"
    assert "-a" in argv and "ADB_INPUT_TEXT" in argv
    assert "--es" in argv and "msg" in argv
    # Last argv element should be the shell-quoted text. shlex.quote wraps
    # non-ascii / spacey strings in single quotes — assert the original text
    # is present somewhere in that last token.
    assert "中文测试 hello" in argv[-1]

    # send tap
    assert adb.calls[2][1] == (950, 2050)


# ----------------------------------------------------------------- top level


def test_send_to_current_chat_dispatches_method(
    adb: _RecordingAdb, coords: ReplyCoords
) -> None:
    with patch("wxbot.reply.subprocess.run") as mock_run:
        mock_run.return_value.returncode = 0
        asyncio.run(
            send_to_current_chat(
                "x",
                method="clipboard",
                coords=coords,
                adb=adb,
            )
        )
    # Clipboard path -> pbcopy fired
    assert mock_run.call_count == 1

    adb2 = _RecordingAdb()
    asyncio.run(
        send_to_current_chat(
            "y",
            method="adbkeyboard",
            coords=coords,
            adb=adb2,
        )
    )
    # adbkeyboard path -> shell call present, no pbcopy
    assert any(c[0] == "shell" for c in adb2.calls)


def test_send_to_current_chat_rejects_empty_text(
    adb: _RecordingAdb, coords: ReplyCoords
) -> None:
    with pytest.raises(ValueError):
        asyncio.run(send_to_current_chat("   ", adb=adb, coords=coords))


def test_send_to_current_chat_rejects_unknown_method(
    adb: _RecordingAdb, coords: ReplyCoords
) -> None:
    with pytest.raises(ValueError, match="unknown reply method"):
        asyncio.run(
            send_to_current_chat("ok", method="telepathy", adb=adb, coords=coords)
        )


def test_keycode_paste_constant_is_correct() -> None:
    """KEYCODE_PASTE == 279 is part of the public Android KeyEvent contract;
    if this ever changes the long-press gesture path will silently break."""
    assert KEYCODE_PASTE == 279
