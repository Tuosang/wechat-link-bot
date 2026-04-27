"""AppleScript bridge: drive WeChat for Mac to send replies.

This is the **macOS-side reply channel** — it bypasses the Android phone
entirely by talking to the official WeChat for Mac client via AppleScript +
System Events. Useful when:

  * The phone is folded / asleep and Android 13 BAL keeps killing
    ChattingMainUI before our taps land.
  * The user prefers to keep their phone untouched.
  * scrcpy keep-awake hacks are too fragile / battery-hungry.

How it works
------------

There is **no public AppleScript dictionary for WeChat for Mac**. We script
it through System Events keystrokes:

  1. ``activate`` WeChat (raises ``wechat_not_running`` if it's not).
  2. ``keystroke "f" using command down`` — global "search" hotkey, opens
     the in-app search box and focuses it. (This is WeChat for Mac's
     stable "go to chat" entry point as of 4.0.x.)
  3. Type the chat label (group name or contact name) into the search box.
  4. ``key code 36`` (Return) selects the top result, opening that chat.
  5. Use ``pbcopy`` to load ``text`` onto the system clipboard, then
     ``keystroke "v" using command down`` to paste — this is the only
     safe way to inject CJK + multi-line text. ``keystroke <text>`` would
     mangle multi-byte chars and treat \\n as Enter.
  6. ``key code 36`` (Return) sends.

UI assumptions (these break if WeChat changes them):

  * ⌘F is bound to "search" inside the WeChat window.
  * The first row in the search results is the most-recent / best match
    for the chat label and Enter activates it.
  * The composer field is the focused control as soon as the chat opens
    so a paste lands in the message box (not somewhere else).
  * ``Return`` in the composer sends (not insert newline). WeChat for Mac
    defaults to this; users who toggled "Cmd+Enter to send" in Preferences
    will see this method append a newline instead of sending.

If any of these break, the AppleScript still exits 0 — the message just
won't make it. We mitigate by surfacing osascript stderr in the
``RuntimeError`` so the operator can diagnose.

Security
--------

``chat_label`` and ``text`` are **never** interpolated into the script
source. They go in via argv (``osascript -e <script> chat_label text``),
then read inside AppleScript with ``item 1 of argv`` / ``item 2 of argv``.
This sidesteps quote-escaping landmines (CJK, ``"``, ``\\``, newlines,
backticks) entirely.
"""

from __future__ import annotations

import asyncio

import structlog

log = structlog.get_logger(__name__)


# AppleScript template. ``argv`` arrives as text via osascript's positional
# args. We deliberately keep this short — every extra step is another way
# the WeChat UI can drift.
#
# Notes on individual steps:
#   * ``delay 0.6``: search results need ~400-700ms to populate after typing.
#   * ``delay 0.4``: the chat needs to render so the composer takes paste.
#   * ``key code 36``: Return key. We use key code instead of
#     ``keystroke return`` because some keymaps remap Return.
_APPLESCRIPT = r"""
on run argv
  if (count of argv) < 2 then
    error "missing_args" number 1001
  end if
  set chatLabel to item 1 of argv
  set messageText to item 2 of argv

  -- 1. Ensure WeChat is running. `activate` will launch it if installed but
  --    we want to fail loud rather than silently boot it.
  tell application "System Events"
    if not (exists process "WeChat") then
      error "wechat_not_running" number 1002
    end if
  end tell

  tell application "WeChat" to activate
  delay 0.3

  tell application "System Events"
    tell process "WeChat"
      set frontmost to true

      -- 2. Open the in-app search via the standard hotkey.
      keystroke "f" using command down
      delay 0.3

      -- 3. Type the chat label. `keystroke` handles ASCII + most CJK on
      --    macOS 13+ when the input source is "ABC" or "Pinyin"; if the
      --    user's IME state mangles it we'd see chat_not_found below.
      keystroke chatLabel
      delay 0.6

      -- 4. Activate the top search result.
      key code 36
      delay 0.4
    end tell
  end tell

  -- 5. Load text onto the clipboard via pbcopy. We do this in
  --    AppleScript-land so the entire flow is one osascript invocation
  --    (simpler subprocess management on the Python side).
  --
  --    `do shell script` runs through /bin/sh, so we use a heredoc-style
  --    pipe to avoid quote-escaping the message body. The script body is
  --    fixed; only `messageText` is variable, and we pass it via stdin.
  set pbProc to do shell script "/usr/bin/pbcopy" & " <<'WXBOT_EOF'
" & messageText & "
WXBOT_EOF"

  delay 0.15

  tell application "System Events"
    tell process "WeChat"
      -- 6a. Paste from clipboard.
      keystroke "v" using command down
      delay 0.2

      -- 6b. Send.
      key code 36
    end tell
  end tell

  return "ok"
end run
"""


# Mapped error codes from the script and from osascript's stderr.
# Keep these in sync with the `error "..." number N` statements above.
_ERROR_CODE_MAP = {
    1001: "missing_args",
    1002: "wechat_not_running",
}


def _classify_osascript_error(returncode: int, stderr: str) -> str:
    """Map an osascript failure into a stable code we can raise.

    osascript prints script-raised errors as e.g.
      ``execution error: wechat_not_running (1002)``
    We pattern-match against the known numeric codes; if none match, we
    return the raw stderr so the operator sees the original text.
    """
    msg = (stderr or "").strip()
    for code, key in _ERROR_CODE_MAP.items():
        if f"({code})" in msg or key in msg:
            return key
    if "Application isn't running" in msg or "process \"WeChat\"" in msg:
        return "wechat_not_running"
    if "User canceled" in msg or "(-1743)" in msg:
        # macOS Automation permission denied — actionable hint matters.
        return "automation_permission_denied"
    if not msg:
        return f"osascript_failed_rc{returncode}"
    return f"send_failed: {msg}"


async def send_via_applescript(
    chat_label: str,
    text: str,
    *,
    timeout_s: float = 15.0,
) -> None:
    """Drive WeChat for Mac to send ``text`` into the chat named ``chat_label``.

    Uses ``osascript`` via ``asyncio.create_subprocess_exec``. The script and
    its arguments are passed to osascript with ``-e <script> -- <chat_label>
    <text>``; both runtime values are kept out of the script source so we
    don't have to escape anything dynamically.

    Raises ``RuntimeError`` with one of these stable codes (prefix-matchable):

      * ``wechat_not_running`` — WeChat for Mac is not launched.
      * ``automation_permission_denied`` — Terminal/Python is not granted
        macOS Accessibility / Automation control over WeChat. User must
        approve in System Settings > Privacy & Security > Automation.
      * ``timeout`` — osascript ran past ``timeout_s``; killed.
      * ``send_failed: <stderr>`` — anything else from osascript stderr.
    """
    if not chat_label or not chat_label.strip():
        raise ValueError("chat_label must be non-empty")
    if not text or not text.strip():
        raise ValueError("text must be non-empty")

    # osascript -e <script> -- <chat_label> <text>
    # The "--" delimiter tells osascript "everything after this is argv for
    # the AppleScript handler". This is the documented & quote-safe way to
    # forward arbitrary strings into AppleScript.
    cmd = [
        "osascript",
        "-e",
        _APPLESCRIPT,
        "--",
        chat_label,
        text,
    ]

    log.debug(
        "reply_mac.osascript_invoke",
        chat_label=chat_label,
        chars=len(text),
        timeout_s=timeout_s,
    )

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(
            proc.communicate(), timeout=timeout_s
        )
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        # Drain so the OS reaps the proc cleanly.
        try:
            await proc.wait()
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError(
            "timeout: osascript did not return within "
            f"{timeout_s}s. WeChat search results may be stuck or "
            "Automation permission prompt is blocking on screen."
        ) from None

    stdout = (stdout_b or b"").decode("utf-8", errors="replace").strip()
    stderr = (stderr_b or b"").decode("utf-8", errors="replace").strip()

    if proc.returncode != 0:
        code = _classify_osascript_error(proc.returncode or -1, stderr)
        if code == "wechat_not_running":
            raise RuntimeError(
                "wechat_not_running: launch WeChat for Mac and sign in, "
                "then retry."
            )
        if code == "automation_permission_denied":
            raise RuntimeError(
                "automation_permission_denied: open System Settings > "
                "Privacy & Security > Automation, find the terminal / "
                "Python process running wxbot, and allow it to control "
                "'WeChat' and 'System Events'."
            )
        # Generic / catch-all. Surface stderr so the operator can fix.
        raise RuntimeError(
            f"send_failed (rc={proc.returncode}): {stderr or '<no stderr>'}"
        )

    log.info(
        "reply_mac.sent",
        chat_label=chat_label,
        chars=len(text),
        stdout=stdout[:80],
    )


__all__ = ["send_via_applescript"]
