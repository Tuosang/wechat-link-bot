"""Auto-reply pipeline: drive ``open_chat`` then send a short summary.

After ``hermes_bridge.dispatch`` writes a captured article to the vault,
the trigger handler can opt-in to *speak back* into the originating chat:

  1. Read the chat-summary prompt from disk (``config.auto_reply.prompt_path``).
  2. Call :func:`obsidian_writer.summarize_for_reply` with that prompt and
     the freshly-fetched ``ParsedArticle`` (so we don't re-fetch).
  3. Drive the APK's ``open_chat`` request via ``ws_server.send_request``
     with the original ``notification.posted`` key — that focuses WeChat
     onto the right thread.
  4. Wait ``delay_after_open_chat_ms`` for the chat UI to settle.
  5. Send the reply via :func:`reply.send_to_current_chat` (clipboard or
     ADBKeyBoard, per ``config.reply.method``).

The whole pipeline is best-effort: any exception is caught and logged
without affecting the audit-log path or the markdown write that already
happened. ``auto_reply.enabled=False`` short-circuits before any work.

About open_chat timeouts: the APK's WsClient.sendText() can drop response
frames silently (e.g. when OkHttp's send buffer is briefly contended after
a notification burst), so the orchestrator may never see the ok=true ack
even though PendingIntent.send() succeeded device-side. Step 3 therefore
uses a short timeout and treats *timeout / not-connected* as "probably
fired, proceed", but treats explicit RpcError (key_not_found,
pending_intent_canceled) as fatal and bails out of the reply.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import structlog

from .adb import AdbDriver
from .config import AutoReplyConfig, ReplyConfig
from .obsidian_writer import ParsedArticle, summarize_for_reply
from .reply import ReplyCoords, send_to_current_chat, send_via_accessibility
from .reply_mac import send_via_applescript
from .ws_server import NotConnectedError, RpcError, WsServer

# Short timeout for open_chat — the APK's silent-drop behaviour means we
# can't trust the absence of an ack as failure. Anything longer than ~3s
# blocks the auto-reply pipeline pointlessly.
_OPEN_CHAT_TIMEOUT_S = 3.0

# How long to wait for ChattingMainUI to become the focused window after
# open_chat. WeChat's ChattingMainUI is killed immediately by Android 13
# BAL when the screen is off / WeChat is backgrounded — we only proceed
# once focus actually transfers, so taps land in the input field.
_CHAT_FOCUS_TIMEOUT_S = 5.0

log = structlog.get_logger(__name__)


async def _ensure_chat_active(adb: AdbDriver) -> tuple[bool, str]:
    """Verify the device is in a state where injecting taps + text into
    WeChat will actually land in the right place.

    Returns ``(ok, reason)``. ``ok=False`` reasons we can't recover from:
      - screen is locked (Bouncer/PIN keyguard) — taps would hit PIN keypad
      - main display is OFF and we couldn't wake it (Z Flip5 folded etc.)
      - ChattingMainUI never gained focus after open_chat
        (Android 13 BAL killed the launch)
    """
    # 1. Wake the screen if dozing.
    try:
        await adb.shell(["input", "keyevent", "KEYCODE_WAKEUP"])
    except Exception as exc:  # noqa: BLE001
        return (False, f"wake failed: {exc}")
    await asyncio.sleep(0.4)

    # 2. Reject if locked. mFocusedWindow=Bouncer means PIN screen is up.
    try:
        wnd = await adb.shell(["dumpsys", "window"])
    except Exception as exc:  # noqa: BLE001
        return (False, f"dumpsys window failed: {exc}")
    if "mFocusedWindow=" in wnd and "Bouncer" in wnd:
        # Only reject if Bouncer is the *focused* window (not just listed
        # somewhere in the dump).
        for line in wnd.splitlines():
            if "mFocusedWindow=" in line and "Bouncer" in line:
                return (False, "screen locked (Bouncer); user must unlock")

    # 3. Reject if no display is ON.
    try:
        disp = await adb.shell(["dumpsys", "display"])
    except Exception as exc:  # noqa: BLE001
        return (False, f"dumpsys display failed: {exc}")
    if "mState=ON" not in disp:
        return (False, "no display in ON state (folded? screen off?)")

    # 4. Wait for ChattingMainUI focus.
    deadline = asyncio.get_event_loop().time() + _CHAT_FOCUS_TIMEOUT_S
    while asyncio.get_event_loop().time() < deadline:
        try:
            wnd = await adb.shell(["dumpsys", "window"])
        except Exception:  # noqa: BLE001
            await asyncio.sleep(0.4)
            continue
        for line in wnd.splitlines():
            if "mFocusedWindow=" in line and "ChattingMainUI" in line:
                return (True, "ok")
        await asyncio.sleep(0.4)
    return (False, "ChattingMainUI never gained focus (likely BAL-killed)")


def _fallback_reply_text(
    *, title: str | None, vault_label: str
) -> str | None:
    """Compose a short fallback reply when we have no parsed article body
    (mp.weixin throttling produced a skeleton). Returns ``None`` if we
    don't even have a usable title to reference.
    """
    title = (title or "").strip()
    if not title:
        return None
    # Trim very long titles for chat readability.
    short_title = title[:40] + "…" if len(title) > 40 else title
    return (
        f"已捕到《{short_title}》卡片，但 mp.weixin 限流抓不到正文，"
        f"等会儿手动 refresh 一下。已登记到 {vault_label}"
    )


def _resolve_chat_label(context: dict[str, Any]) -> tuple[str, str]:
    """Extract (chat_type, chat_label) from a dispatch context.

    Mirrors the heuristic in ``obsidian_writer._render_markdown``: when
    sender is non-empty and differs from group, it's a group chat with
    sender showing in front of the message body. Otherwise it's a DM.
    """
    group = (context.get("group") or "").strip()
    sender = (context.get("sender") or "").strip()
    if sender and sender != group:
        return ("群聊", group or "(未知)")
    return ("私聊", group or sender or "(未知)")


def should_auto_reply(
    auto_reply_cfg: AutoReplyConfig, context: dict[str, Any]
) -> tuple[bool, str]:
    """Return ``(allow, reason)``. ``reason`` is for logging."""
    if not auto_reply_cfg.enabled:
        return (False, "auto_reply.enabled=false")
    if not auto_reply_cfg.whitelist_chats:
        return (False, "whitelist_chats empty")
    _chat_type, chat_label = _resolve_chat_label(context)
    if chat_label not in auto_reply_cfg.whitelist_chats:
        return (False, f"chat_label={chat_label!r} not in whitelist")
    return (True, "ok")


def _read_prompt_template(prompt_path: Path, *, config_dir: Path) -> str | None:
    """Read the prompt template, resolving ``prompt_path`` relative to the
    orchestrator working directory if it's not absolute."""
    p = prompt_path if prompt_path.is_absolute() else (config_dir / prompt_path)
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as exc:
        log.warning("auto_reply.prompt_read_failed", path=str(p), error=str(exc))
        return None
    # Strip the human-facing header (everything before the first standalone
    # "---" line). Falls through silently if the file has no header. Accept
    # either "<text>\n---\n" or a leading "---\n" with no preceding header.
    if text.startswith("---\n"):
        text = text[len("---\n"):]
    elif "\n---\n" in text:
        text = text.split("\n---\n", 1)[1]
    return text.strip()


async def auto_reply_after_dispatch(
    *,
    server: WsServer,
    adb: AdbDriver,
    notification_key: str | None,
    article: ParsedArticle | None,
    context: dict[str, Any],
    auto_reply_cfg: AutoReplyConfig,
    reply_cfg: ReplyConfig,
    config_dir: Path,
) -> None:
    """Top-level: gate, summarize, open_chat, send. Best-effort.

    Pre-conditions: caller has already finished hermes_bridge.dispatch and
    has the resulting ``ParsedArticle`` (from ``WriteResult.article``) plus
    the ``data.key`` from the notification envelope.
    """
    allow, reason = should_auto_reply(auto_reply_cfg, context)
    if not allow:
        log.debug("auto_reply.skip", reason=reason)
        return
    if not notification_key:
        log.info("auto_reply.skip_no_notification_key")
        return

    chat_type, chat_label = _resolve_chat_label(context)
    sender = (context.get("sender") or "").strip() or None

    # Compose the reply text. Two paths:
    #   - article available → Opus summary + "已收录到 X Lab 知识库 ✓"
    #   - article missing (mp.weixin throttled, status=error) → fallback
    #     using context.title so the user sees in-chat that we caught it
    #     even though the body is pending-manual.
    final_text: str | None
    if article is not None:
        prompt_template = _read_prompt_template(
            auto_reply_cfg.prompt_path, config_dir=config_dir
        )
        if not prompt_template:
            log.warning("auto_reply.no_prompt_template")
            return
        try:
            short = summarize_for_reply(
                article,
                chat_type=chat_type,
                chat_label=chat_label,
                sender=sender,
                prompt_template=prompt_template,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("auto_reply.summarize_failed", error=str(exc))
            return
        if not short:
            log.info("auto_reply.empty_summary")
            return
        final_text = f"{short}，已收录到 {auto_reply_cfg.vault_label} ✓"
    else:
        title = (context.get("title") or "").strip() or None
        final_text = _fallback_reply_text(
            title=title, vault_label=auto_reply_cfg.vault_label
        )
        if not final_text:
            log.info("auto_reply.skip_no_article_no_title")
            return
        log.info("auto_reply.using_fallback_text", chars=len(final_text))

    # 3z. Mac AppleScript path: bypass the phone entirely. Drives WeChat
    #     for Mac via osascript. We don't touch ADB / a11y / open_chat /
    #     coords / focus checks — WeChat for Mac handles its own search,
    #     selection, and send. Failure ⇒ enqueue (same as a11y) so the
    #     flush loop can retry once WeChat is up / Automation permission
    #     is granted.
    if reply_cfg.method == "mac_applescript":
        try:
            await send_via_applescript(chat_label, final_text)
        except Exception as exc:  # noqa: BLE001
            from . import auto_reply_queue
            err_str = str(exc) or type(exc).__name__
            auto_reply_queue.append(
                notification_key=notification_key,
                chat_label=chat_label,
                chat_type=chat_type,
                text=final_text,
                enqueued_reason=f"mac_applescript_failed: {err_str}",
            )
            log.warning(
                "auto_reply.mac_applescript_failed_enqueued",
                error=err_str,
                chat_label=chat_label,
                queue_depth=auto_reply_queue.depth(),
            )
            return
        log.info(
            "auto_reply.sent",
            method="mac_applescript",
            chat_type=chat_type,
            chat_label=chat_label,
            chars=len(final_text),
        )
        return

    # 3a. Accessibility path: a single WS request handles open_chat-equivalent
    #     PendingIntent fire AND text injection AND send-tap, all on the APK
    #     side. We don't need to ensure ChattingMainUI focus (a11y operates
    #     on rootInActiveWindow without focus), don't need to wait for the
    #     ADB delay, and don't need a coords block. Failure modes (raised as
    #     RuntimeError from send_via_accessibility) include
    #     accessibility_not_enabled / node_not_found / key_not_found — each
    #     comes with an actionable hint message.
    if reply_cfg.method == "accessibility":
        try:
            await send_via_accessibility(server, notification_key, final_text)
        except Exception as exc:  # noqa: BLE001
            # Most likely failure modes here are transient: a11y service is
            # bound but rootInActiveWindow returns null (screen folded /
            # ChattingMainUI not yet rendered) → "node_not_found"; or the
            # WS request timed out because the APK was reconnecting after
            # an APK reinstall. Both are recoverable later — enqueue so
            # the flush loop can retry once the device is in shape.
            from . import auto_reply_queue
            err_str = str(exc) or type(exc).__name__
            auto_reply_queue.append(
                notification_key=notification_key,
                chat_label=chat_label,
                chat_type=chat_type,
                text=final_text,
                enqueued_reason=f"accessibility_failed: {err_str}",
            )
            log.warning(
                "auto_reply.accessibility_failed_enqueued",
                error=err_str,
                chat_label=chat_label,
                queue_depth=auto_reply_queue.depth(),
            )
            return
        log.info(
            "auto_reply.sent",
            method="accessibility",
            chat_type=chat_type,
            chat_label=chat_label,
            chars=len(final_text),
        )
        return

    # 3. Drive open_chat to focus the original thread. Two failure modes:
    #    - Explicit RpcError (key_not_found / pending_intent_canceled): the
    #      APK *did* reply, the PendingIntent really is gone — bail.
    #    - TimeoutError / NotConnectedError: ack lost in transit, but
    #      device-side PendingIntent.send() probably fired. Proceed.
    try:
        await server.send_request(
            "open_chat", {"key": notification_key}, timeout=_OPEN_CHAT_TIMEOUT_S
        )
    except RpcError as exc:
        log.warning(
            "auto_reply.open_chat_rejected", code=exc.code, message=exc.message
        )
        return
    except (asyncio.TimeoutError, NotConnectedError):
        log.info(
            "auto_reply.open_chat_no_ack_proceeding",
            note=(
                "no response within timeout; PendingIntent likely fired on device "
                "(APK's WsClient.sendText silently drops on contended buffers)"
            ),
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("auto_reply.open_chat_failed", error=str(exc) or type(exc).__name__)
        return

    # 4. Settle delay so ChattingMainUI has time to come to focus.
    await asyncio.sleep(auto_reply_cfg.delay_after_open_chat_ms / 1000.0)

    # 4b. CRITICAL: verify focus actually transferred to ChattingMainUI
    #     before we inject taps + text. If not (BAL killed it / screen
    #     locked / display off), enqueue the reply so the background
    #     flush loop in main.py can retry once the device looks ready.
    ok, why = await _ensure_chat_active(adb)
    if not ok:
        from . import auto_reply_queue

        auto_reply_queue.append(
            notification_key=notification_key,
            chat_label=chat_label,
            chat_type=chat_type,
            text=final_text,
            enqueued_reason=why,
        )
        log.info(
            "auto_reply.enqueued_for_later",
            reason=why,
            chars=len(final_text),
            queue_depth=auto_reply_queue.depth(),
        )
        return

    # 5. Send via reply.send_to_current_chat.
    coords = ReplyCoords(
        input_field_xy=reply_cfg.input_field_xy,
        paste_button_offset=reply_cfg.paste_button_offset,
        send_button_xy=reply_cfg.send_button_xy,
        gesture_delay_ms=reply_cfg.gesture_delay_ms,
    )
    try:
        await send_to_current_chat(
            final_text,
            method=reply_cfg.method,
            coords=coords,
            adb=adb,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("auto_reply.send_failed", error=str(exc))
        return

    log.info(
        "auto_reply.sent",
        chat_type=chat_type,
        chat_label=chat_label,
        chars=len(final_text),
    )


async def flush_pending_one(
    *,
    server: WsServer,
    adb: AdbDriver,
    reply_cfg: ReplyConfig,
    delay_after_open_chat_ms: int,
) -> str | None:
    """Try to send the oldest queued reply. Returns a one-line status
    string for logging ("sent", "no_pending", "device_not_ready: ...",
    "rpc_rejected: ...", "send_failed: ..."). Never raises.

    Designed to be called by a background asyncio task on a polling
    interval. Stays cheap when the queue is empty and bails fast when
    the device isn't ready.
    """
    from . import auto_reply_queue

    pending = auto_reply_queue.list_pending()
    if not pending:
        return None  # quiet — caller decides whether to log

    item = pending[0]
    log.info(
        "auto_reply.flush_attempt",
        chat_label=item.chat_label,
        notification_key=item.notification_key,
        chars=len(item.text),
        queue_depth=len(pending),
        method=reply_cfg.method,
    )

    # Mac AppleScript short-circuit. No phone interaction at all — just
    # try the osascript send. On wechat_not_running / Automation permission
    # denial we keep the item in the queue (recoverable). Other failures
    # we also keep — the user may want to inspect rather than auto-drop.
    if reply_cfg.method == "mac_applescript":
        try:
            await send_via_applescript(item.chat_label, item.text)
        except Exception as exc:  # noqa: BLE001
            return f"send_failed: {type(exc).__name__}: {exc}"
        auto_reply_queue.remove(item.notification_key, item.ts)
        log.info(
            "auto_reply.flush_sent",
            method="mac_applescript",
            chat_label=item.chat_label,
            chars=len(item.text),
            remaining=len(pending) - 1,
        )
        return "sent"

    # Accessibility short-circuit: same single-request flow as
    # auto_reply_after_dispatch. PendingIntent might still be cached (the
    # APK keeps the LRU 50 deep) so re-attempts often succeed even after
    # several minutes; if not, we drop the queue item with an
    # actionable error message.
    if reply_cfg.method == "accessibility":
        try:
            await send_via_accessibility(
                server, item.notification_key, item.text
            )
        except RuntimeError as exc:
            msg = str(exc)
            if msg.startswith("key_not_found") or msg.startswith(
                "pending_intent_canceled"
            ):
                # PI is gone — orchestrator can't recover. Drop the item.
                auto_reply_queue.remove(item.notification_key, item.ts)
                return f"rpc_rejected: {msg.split(':', 1)[0]}"
            return f"send_failed: {msg}"
        except Exception as exc:  # noqa: BLE001
            return f"send_failed: {type(exc).__name__}: {exc}"
        auto_reply_queue.remove(item.notification_key, item.ts)
        log.info(
            "auto_reply.flush_sent",
            method="accessibility",
            chat_label=item.chat_label,
            chars=len(item.text),
            remaining=len(pending) - 1,
        )
        return "sent"

    # Drive open_chat. RpcError → key is gone, drop the queue item;
    # timeout/disconnect → assume PendingIntent fired, proceed.
    try:
        await server.send_request(
            "open_chat", {"key": item.notification_key}, timeout=_OPEN_CHAT_TIMEOUT_S
        )
    except RpcError as exc:
        log.warning(
            "auto_reply.flush_rpc_rejected",
            code=exc.code,
            message=exc.message,
            notification_key=item.notification_key,
        )
        # PendingIntent has been evicted from the APK's LRU cache or
        # canceled. Drop the queue item — there's nothing we can do
        # without a way to look up the chat.
        auto_reply_queue.remove(item.notification_key, item.ts)
        return f"rpc_rejected: {exc.code}"
    except (asyncio.TimeoutError, NotConnectedError):
        pass  # proceed; APK silent-drop is common
    except Exception as exc:  # noqa: BLE001
        return f"open_chat_error: {type(exc).__name__}"

    await asyncio.sleep(delay_after_open_chat_ms / 1000.0)

    ok, why = await _ensure_chat_active(adb)
    if not ok:
        return f"device_not_ready: {why}"

    coords = ReplyCoords(
        input_field_xy=reply_cfg.input_field_xy,
        paste_button_offset=reply_cfg.paste_button_offset,
        send_button_xy=reply_cfg.send_button_xy,
        gesture_delay_ms=reply_cfg.gesture_delay_ms,
    )
    try:
        await send_to_current_chat(
            item.text,
            method=reply_cfg.method,
            coords=coords,
            adb=adb,
        )
    except Exception as exc:  # noqa: BLE001
        return f"send_failed: {type(exc).__name__}: {exc}"

    auto_reply_queue.remove(item.notification_key, item.ts)
    log.info(
        "auto_reply.flush_sent",
        chat_label=item.chat_label,
        chars=len(item.text),
        remaining=len(pending) - 1,
    )
    return "sent"


__all__ = [
    "auto_reply_after_dispatch",
    "flush_pending_one",
    "should_auto_reply",
]
