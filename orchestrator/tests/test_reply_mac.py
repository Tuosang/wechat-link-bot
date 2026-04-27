"""Tests for wxbot.reply_mac.

These tests mock asyncio.create_subprocess_exec so we never actually shell
out to osascript. Real end-to-end validation requires a running WeChat for
Mac and is left to manual smoke-testing.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import patch

import pytest

from wxbot import reply_mac
from wxbot.reply_mac import send_via_applescript


class _FakeProc:
    """Mimics the asyncio subprocess Process API just enough."""

    def __init__(
        self,
        *,
        returncode: int = 0,
        stdout: bytes = b"ok\n",
        stderr: bytes = b"",
        hang: bool = False,
    ) -> None:
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr
        self._hang = hang
        self.killed = False

    async def communicate(self) -> tuple[bytes, bytes]:
        if self._hang:
            # Sleep longer than any realistic test timeout so wait_for kills us.
            await asyncio.sleep(60)
        return self._stdout, self._stderr

    def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int:
        return self.returncode


def _make_subproc_factory(proc: _FakeProc):
    """Return an async function compatible with create_subprocess_exec.

    Captures the arguments it was called with so tests can assert on them.
    """
    captured: dict[str, Any] = {}

    async def factory(*args, **kwargs):  # type: ignore[no-untyped-def]
        captured["args"] = args
        captured["kwargs"] = kwargs
        return proc

    factory.captured = captured  # type: ignore[attr-defined]
    return factory


# ------------------------------------------------------------------ success path


def test_send_via_applescript_success_passes_args_via_argv() -> None:
    """Chat label and text reach osascript through positional argv (after --),
    not interpolated into the script. This is the injection-safety contract."""
    proc = _FakeProc(returncode=0, stdout=b"ok\n", stderr=b"")
    factory = _make_subproc_factory(proc)

    chat_label = 'Bro，"AI" is\\ncoming'  # quotes + backslash + CJK
    text = "Line 1\nLine 2 with emoji 👋\n来自 Opus"

    with patch.object(reply_mac.asyncio, "create_subprocess_exec", factory):
        asyncio.run(send_via_applescript(chat_label, text, timeout_s=5.0))

    args = factory.captured["args"]  # type: ignore[attr-defined]
    # First arg is osascript, then -e, then the script body, then "--",
    # then chat_label, then text. We assert the structure:
    assert args[0] == "osascript"
    assert "-e" in args
    # The "--" delimiter must precede the variable args so osascript
    # treats them as argv for the AppleScript handler.
    sep_idx = args.index("--")
    assert args[sep_idx + 1] == chat_label
    assert args[sep_idx + 2] == text
    # The script source itself must NOT contain the user-supplied strings —
    # that's the whole point of using argv passing.
    script_idx = args.index("-e") + 1
    script_body = args[script_idx]
    assert chat_label not in script_body
    assert text not in script_body


# ------------------------------------------------------------------ error paths


def test_send_via_applescript_wechat_not_running_raises_with_hint() -> None:
    proc = _FakeProc(
        returncode=1,
        stdout=b"",
        stderr=b"execution error: wechat_not_running (1002)\n",
    )
    factory = _make_subproc_factory(proc)

    with patch.object(reply_mac.asyncio, "create_subprocess_exec", factory):
        with pytest.raises(RuntimeError) as ei:
            asyncio.run(send_via_applescript("ChatX", "hello"))

    msg = str(ei.value)
    assert "wechat_not_running" in msg
    assert "launch WeChat" in msg.lower() or "launch wechat" in msg.lower()


def test_send_via_applescript_automation_permission_denied() -> None:
    proc = _FakeProc(
        returncode=1,
        stdout=b"",
        stderr=b"execution error: User canceled. (-1743)\n",
    )
    factory = _make_subproc_factory(proc)

    with patch.object(reply_mac.asyncio, "create_subprocess_exec", factory):
        with pytest.raises(RuntimeError) as ei:
            asyncio.run(send_via_applescript("ChatX", "hello"))

    msg = str(ei.value)
    assert "automation_permission_denied" in msg
    # Hint text must mention the actionable fix path.
    assert "System Settings" in msg or "Privacy" in msg


def test_send_via_applescript_generic_failure_surfaces_stderr() -> None:
    proc = _FakeProc(
        returncode=2,
        stdout=b"",
        stderr=b"some unexpected applescript trouble",
    )
    factory = _make_subproc_factory(proc)

    with patch.object(reply_mac.asyncio, "create_subprocess_exec", factory):
        with pytest.raises(RuntimeError) as ei:
            asyncio.run(send_via_applescript("ChatX", "hello"))

    msg = str(ei.value)
    assert "rc=2" in msg
    assert "some unexpected applescript trouble" in msg


def test_send_via_applescript_timeout() -> None:
    proc = _FakeProc(hang=True)
    factory = _make_subproc_factory(proc)

    with patch.object(reply_mac.asyncio, "create_subprocess_exec", factory):
        with pytest.raises(RuntimeError) as ei:
            asyncio.run(send_via_applescript("ChatX", "hello", timeout_s=0.1))

    assert "timeout" in str(ei.value).lower()
    assert proc.killed is True


def test_send_via_applescript_rejects_empty_args() -> None:
    with pytest.raises(ValueError):
        asyncio.run(send_via_applescript("", "hello"))
    with pytest.raises(ValueError):
        asyncio.run(send_via_applescript("Chat", ""))
    with pytest.raises(ValueError):
        asyncio.run(send_via_applescript("Chat", "   "))


def test_send_via_applescript_script_body_invariants() -> None:
    """Sanity check the embedded AppleScript: it must reference the argv
    handler signature ('on run argv') and the keystroke flow we documented.
    Catches accidental gutting of the script body."""
    body = reply_mac._APPLESCRIPT
    assert "on run argv" in body
    # Search hotkey, paste, send
    assert "command down" in body
    assert "key code 36" in body  # Return
    assert "pbcopy" in body
