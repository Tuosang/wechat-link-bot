"""Active reply / message-sending into WeChat via ADB.

This module is the **MVP for outbound** — i.e. having wxbot say something
back into a chat instead of only reading. It is intentionally small and
makes a hard assumption: **the target chat is already open on the phone**.
Auto-navigating to a specific chat (search → tap → confirm) is brittle and
out of scope; see ``docs/REPLY_DESIGN.md``.

Two transports are implemented:

1. ``"clipboard"`` (default, zero-sideload)
   - Mac: write text to the macOS clipboard via ``pbcopy``.
   - Phone: long-press the input field, tap the popup's "粘贴" (paste) entry,
     then tap the send button.
   - **Caveat:** the macOS clipboard does NOT propagate to the Android
     clipboard automatically. The user has to either (a) install
     ``Clipper`` / ``ADB Clipboard Sync`` and arrange a sync workflow, or
     (b) accept that this method really pastes whatever happens to be on
     the phone's clipboard at call time. We document this in REPLY_SETUP.md;
     the code intentionally still fires ``pbcopy`` so a manual ``Cmd-V``
     in scrcpy / a Universal Clipboard scenario works.
   - In practice this MVP is most useful when the user has manually copied
     the target text on the phone (or via Apple Universal Clipboard with an
     iPhone in the loop) — wxbot's job here is to drive the paste-and-send
     gesture, not the clipboard contents.

2. ``"adbkeyboard"`` (best UX, requires sideloaded IME)
   - User installs ADBKeyBoard.apk and enables it as the default IME.
   - We send the text as an ``am broadcast`` extra, which the IME injects
     into whichever input field has focus. Supports full Chinese/Unicode.
   - After injecting, we tap the send button.

Both methods rely on **screen coordinates** read from ``config.reply``.
The user must calibrate them once for their device. See REPLY_SETUP.md.

This module deliberately avoids any "smart" UI navigation. The only
state assumption is "the chat is already open and the input field is on
screen". Everything else (which chat, when to send) is the caller's
responsibility — typically the user invoking ``python -m wxbot reply``.
"""

from __future__ import annotations

import asyncio
import shlex
import subprocess
from dataclasses import dataclass

import structlog

from .adb import AdbDriver

log = structlog.get_logger(__name__)

# KEYCODE_PASTE = 279 in Android KeyEvent. Documented and stable since API 24.
KEYCODE_PASTE = 279


@dataclass(frozen=True)
class ReplyCoords:
    """Screen-coordinate calibration for the reply pipeline.

    All values are absolute pixels in portrait orientation. Defaults are
    placeholders aimed at a Samsung Galaxy Z Flip5 outer screen
    (1080 × 2640) and **must** be re-tuned per device.
    """

    # Tap target for the chat input field. Long-press here in clipboard mode;
    # plain tap here in adbkeyboard mode (to focus the field before broadcasting).
    input_field_xy: tuple[int, int] = (540, 2100)

    # Where the "粘贴" / Paste entry appears in the long-press popup,
    # expressed as an offset from input_field_xy. Tweak after a long-press
    # screencap; differs by Android skin (OneUI vs MIUI vs stock).
    paste_button_offset: tuple[int, int] = (0, -150)

    # Tap target for the send button (the right-edge "发送" / arrow).
    send_button_xy: tuple[int, int] = (1000, 2100)

    # Delay between gestures so the OS UI animations have time to settle.
    # Long-press menus in OneUI take 200-300ms to fade in.
    gesture_delay_ms: int = 350


# ----------------------------------------------------------------------- pbcopy


def set_clipboard_mac(text: str) -> None:
    """Push ``text`` onto the macOS system clipboard via ``pbcopy``.

    Uses ``shell=True`` for the same Python 3.14 reason as obsidian_writer:
    direct ``subprocess.run([...])`` invocations have been observed to hang
    in this codebase (see ``obsidian_writer._fetch_via_curl``). ``pbcopy``
    is safe to invoke through the shell because we feed the text via stdin,
    so no shell quoting of the payload is needed.
    """
    proc = subprocess.run(
        "pbcopy",
        input=text.encode("utf-8"),
        shell=True,
        check=False,
        timeout=5.0,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"pbcopy failed (rc={proc.returncode})")
    log.info("reply.pbcopy", chars=len(text))


# -------------------------------------------------------------- clipboard path


async def paste_and_send_via_adb(
    adb: AdbDriver,
    coords: ReplyCoords,
    *,
    device_serial: str | None = None,
) -> None:
    """Drive a long-press -> tap-paste -> tap-send sequence.

    Pre-conditions (caller's responsibility):
      * The target WeChat chat is already open and visible on screen.
      * Whatever you want to send is already on the phone's clipboard
        (see module docstring for sync caveats).
    """
    delay = coords.gesture_delay_ms / 1000.0
    fx, fy = coords.input_field_xy

    # 1. Long-press the input field to summon the paste popup.
    await adb.long_press(fx, fy, duration_ms=600, device_serial=device_serial)
    await asyncio.sleep(delay)

    # 2. Tap the "粘贴" / Paste entry. Position is relative to the input field.
    px = fx + coords.paste_button_offset[0]
    py = fy + coords.paste_button_offset[1]
    await adb.tap(px, py, device_serial=device_serial)
    await asyncio.sleep(delay)

    # 3. Tap the send button.
    sx, sy = coords.send_button_xy
    await adb.tap(sx, sy, device_serial=device_serial)
    log.info("reply.paste_and_send_done", input_xy=(fx, fy), send_xy=(sx, sy))


async def send_to_current_chat_via_clipboard(
    text: str,
    adb: AdbDriver,
    coords: ReplyCoords,
    *,
    device_serial: str | None = None,
) -> None:
    """High-level: copy text to Mac clipboard then drive paste+send on phone.

    See module docstring for the macOS↔Android clipboard sync caveat.
    """
    set_clipboard_mac(text)
    await paste_and_send_via_adb(adb, coords, device_serial=device_serial)


# -------------------------------------------------------------- adbkeyboard path


_ADBKEYBOARD_IME = "com.android.adbkeyboard/.AdbIME"


async def _get_default_ime(adb: AdbDriver, *, device_serial: str | None = None) -> str | None:
    """Return the device's current default IME id, or None if probe fails."""
    try:
        out = await adb.shell(
            ["settings", "get", "secure", "default_input_method"],
            device_serial=device_serial,
        )
        ime = (out or "").strip()
        return ime or None
    except Exception:  # noqa: BLE001
        return None


async def send_via_adbkeyboard(
    text: str,
    adb: AdbDriver,
    coords: ReplyCoords,
    *,
    device_serial: str | None = None,
    auto_switch_ime: bool = True,
) -> None:
    """Inject ``text`` via the ADBKeyBoard IME, then tap send.

    Requires the ADBKeyBoard APK to be installed. By default
    (``auto_switch_ime=True``) we *temporarily* switch the default IME to
    ADBKeyBoard for the duration of one send and restore the original IME
    afterward, so the user's daily input method (e.g. Doubao, Sogou) is not
    disturbed. Set ``auto_switch_ime=False`` if the caller has already set
    ADBKeyBoard as the default IME and wants no IME mutation.

    Reference: https://github.com/senzhk/ADBKeyBoard

    Pre-conditions:
      * Target chat is open on screen.
      * ADBKeyBoard.apk installed (we check; if missing we raise).
    """
    delay = coords.gesture_delay_ms / 1000.0

    original_ime: str | None = None
    if auto_switch_ime:
        original_ime = await _get_default_ime(adb, device_serial=device_serial)
        # If the probe came back empty (likely a mocked / non-real device),
        # don't try to switch — leave whatever the caller pre-configured.
        if original_ime and original_ime != _ADBKEYBOARD_IME:
            # Quick install probe so we don't mid-flight discover ADBKeyBoard
            # is missing — fail loudly with an actionable message.
            packages = await adb.shell(
                ["pm", "list", "packages", "com.android.adbkeyboard"],
                device_serial=device_serial,
            )
            if "com.android.adbkeyboard" not in (packages or ""):
                raise RuntimeError(
                    "ADBKeyBoard.apk not installed. Sideload from "
                    "https://github.com/senzhk/ADBKeyBoard or use --method clipboard."
                )
            await adb.shell(
                ["ime", "enable", _ADBKEYBOARD_IME], device_serial=device_serial
            )
            await adb.shell(
                ["ime", "set", _ADBKEYBOARD_IME], device_serial=device_serial
            )
            await asyncio.sleep(0.3)
            log.info("reply.ime_temp_switch", from_ime=original_ime, to_ime=_ADBKEYBOARD_IME)

    try:
        # 1. Tap the input field to give it focus (so the IME has a target).
        fx, fy = coords.input_field_xy
        await adb.tap(fx, fy, device_serial=device_serial)
        await asyncio.sleep(delay)

        # 2. Broadcast the text. Quote with shlex so embedded spaces /
        #    punctuation survive the shell parser on the device side.
        quoted = shlex.quote(text)
        await adb.shell(
            ["am", "broadcast", "-a", "ADB_INPUT_TEXT", "--es", "msg", quoted],
            device_serial=device_serial,
        )
        await asyncio.sleep(delay)

        # 3. Tap send.
        sx, sy = coords.send_button_xy
        await adb.tap(sx, sy, device_serial=device_serial)
        log.info("reply.adbkeyboard_done", chars=len(text), send_xy=(sx, sy))
    finally:
        # Restore the user's prior IME no matter what — this runs even if
        # the body raised. Only restore if we actually performed a switch
        # (i.e. probe returned a real IME different from ADBKeyBoard).
        if (
            auto_switch_ime
            and original_ime
            and original_ime != _ADBKEYBOARD_IME
        ):
            try:
                await adb.shell(
                    ["ime", "set", original_ime], device_serial=device_serial
                )
                log.info("reply.ime_restored", ime=original_ime)
            except Exception:  # noqa: BLE001
                log.warning(
                    "reply.ime_restore_failed",
                    ime=original_ime,
                    hint="run `adb shell ime set " + original_ime + "` manually to restore",
                )


# ------------------------------------------------------------------- top-level


async def send_to_current_chat(
    text: str,
    *,
    method: str = "clipboard",
    coords: ReplyCoords | None = None,
    adb: AdbDriver | None = None,
    device_serial: str | None = None,
) -> None:
    """Send ``text`` to whichever chat is currently open on the phone.

    ``method`` is one of ``"clipboard"`` or ``"adbkeyboard"``. See module
    docstring for the trade-offs.

    Note: ``"accessibility"`` is a third method but cannot be invoked through
    this entry point — it requires a live ``WsServer`` handle and a
    notification key, which the ``wxbot reply`` CLI doesn't have. Use
    :func:`send_via_accessibility` from ``auto_reply`` instead.
    """
    if not text.strip():
        raise ValueError("reply text must be non-empty")
    coords = coords or ReplyCoords()
    adb = adb or AdbDriver()

    if method == "clipboard":
        await send_to_current_chat_via_clipboard(
            text, adb, coords, device_serial=device_serial
        )
    elif method == "adbkeyboard":
        await send_via_adbkeyboard(text, adb, coords, device_serial=device_serial)
    elif method == "accessibility":
        raise ValueError(
            "method='accessibility' is only usable via auto_reply (needs a "
            "WsServer + notification key). The CLI reply path can only use "
            "'clipboard' or 'adbkeyboard'. See docs/REPLY_DESIGN.md."
        )
    else:
        raise ValueError(
            f"unknown reply method {method!r}; expected 'clipboard', "
            "'adbkeyboard', or 'accessibility'"
        )


# ----------------------------------------------------------- accessibility path


# Default timeout for the send_text_to_chat WS request. Must accommodate the
# APK's settle delay (~1.1s) plus the a11y service's POLL_TIMEOUT_MS (10s)
# while waiting for ChattingMainUI to settle, plus margin for WeChat cold-
# start. 25s is generous but cheap because the APK only sends a response
# once the action lands.
_SEND_TEXT_TO_CHAT_TIMEOUT_S = 25.0


async def send_via_accessibility(
    server,  # type: ignore[no-untyped-def]  # WsServer; avoid circular import
    notification_key: str,
    text: str,
    *,
    timeout: float = _SEND_TEXT_TO_CHAT_TIMEOUT_S,
) -> None:
    """Drive the APK's AccessibilityService to type ``text`` into the chat
    identified by ``notification_key`` and tap the send button.

    Bypasses the BAL / focus problem the clipboard / adbkeyboard paths hit
    when the screen is dim — the AccessibilityService operates on the live
    AccessibilityNodeInfo tree without needing the app to come to focus.
    Still requires the screen to be ON: rootInActiveWindow returns null
    when the panel is folded / asleep.

    Raises:
      RuntimeError: with one of these clear hints:
        - "accessibility_not_enabled": user hasn't granted access (open
          Settings > Accessibility > Installed services > wxbot).
        - "node_not_found": a11y service ran but couldn't find the input
          field / send button (screen off, locale mismatch, layout change).
        - "key_not_found" / "pending_intent_canceled": chat can't be opened.
    """
    from .ws_server import RpcError  # local import to dodge circular dep

    if not text.strip():
        raise ValueError("reply text must be non-empty")
    try:
        await server.send_request(
            "send_text_to_chat",
            {"key": notification_key, "text": text},
            timeout=timeout,
        )
    except RpcError as exc:
        if exc.code == "accessibility_not_enabled":
            raise RuntimeError(
                "accessibility_not_enabled: open Settings > Accessibility > "
                "Installed services > wxbot and turn it on, then retry."
            ) from exc
        if exc.code == "node_not_found":
            raise RuntimeError(
                "node_not_found: a11y service ran but couldn't locate input "
                "field or send button. Likely causes: screen off / folded; "
                "WeChat layout changed; system locale not zh-CN. Check "
                "scrcpy keep-awake is running."
            ) from exc
        if exc.code in ("key_not_found", "pending_intent_canceled"):
            raise RuntimeError(
                f"{exc.code}: PendingIntent for that chat is gone — APK "
                "needs a fresh notification.posted to repopulate the cache."
            ) from exc
        raise RuntimeError(f"{exc.code}: {exc.message}") from exc
    log.info(
        "reply.accessibility_done",
        chars=len(text),
        notification_key=notification_key,
    )
