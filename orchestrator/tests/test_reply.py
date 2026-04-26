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

    # Sequence:
    #   shell(settings get default_input_method)  ← IME probe
    #   tap input (focus)
    #   shell(am broadcast ADB_INPUT_TEXT ...)
    #   tap send
    # The mocked shell returns "" so the auto-switch branch stays out of the
    # picture — see test_send_via_adbkeyboard_switches_ime_when_probe_finds_other.
    kinds = [c[0] for c in adb.calls]
    assert kinds == ["shell", "tap", "shell", "tap"]

    # IME probe argv
    probe_argv = adb.calls[0][1]
    assert probe_argv[0] == "settings"
    assert "default_input_method" in probe_argv

    # focus tap
    assert adb.calls[1][1] == (500, 2000)

    # broadcast shell argv
    argv = adb.calls[2][1]
    assert argv[0] == "am"
    assert argv[1] == "broadcast"
    assert "-a" in argv and "ADB_INPUT_TEXT" in argv
    assert "--es" in argv and "msg" in argv
    assert "中文测试 hello" in argv[-1]

    # send tap
    assert adb.calls[3][1] == (950, 2050)


def test_send_via_adbkeyboard_temp_switches_ime_and_restores(
    coords: ReplyCoords,
) -> None:
    """When probe finds a non-ADBKeyBoard IME, we switch to ADBKeyBoard for
    the send and restore the original IME at the end."""
    original = "com.bytedance.android.doubaoime/.ImeService"

    class _SmartAdb(_RecordingAdb):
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
            if argv[:3] == ["settings", "get", "secure"]:
                return original + "\n"
            if argv[:2] == ["pm", "list"]:
                return "package:com.android.adbkeyboard\n"
            return ""

    adb = _SmartAdb()
    asyncio.run(send_via_adbkeyboard("hi", adb, coords))

    shell_calls = [c[1] for c in adb.calls if c[0] == "shell"]
    # IME probe + pm list + ime enable + ime set (to ADBKeyBoard) + broadcast + ime set (restore)
    assert any("default_input_method" in tuple(a) for a in shell_calls)
    assert any(tuple(a)[:2] == ("pm", "list") for a in shell_calls)
    assert any(
        tuple(a) == ("ime", "set", "com.android.adbkeyboard/.AdbIME") for a in shell_calls
    )
    # Last shell call must restore the original IME — guarantees user's
    # daily input method is not left mutated.
    last_shell = shell_calls[-1]
    assert tuple(last_shell) == ("ime", "set", original), shell_calls


def test_send_via_adbkeyboard_raises_if_keyboard_not_installed(
    coords: ReplyCoords,
) -> None:
    """Probe finds non-ADBKeyBoard IME, but pm list shows it's missing → raise."""
    class _MissingAdb(_RecordingAdb):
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
            if argv[:3] == ["settings", "get", "secure"]:
                return "com.example.someime/.Ime\n"
            if argv[:2] == ["pm", "list"]:
                return ""  # not installed
            return ""

    adb = _MissingAdb()
    with pytest.raises(RuntimeError, match="ADBKeyBoard.apk not installed"):
        asyncio.run(send_via_adbkeyboard("hi", adb, coords))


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
