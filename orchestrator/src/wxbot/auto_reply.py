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
from .reply import ReplyCoords, send_to_current_chat
from .ws_server import NotConnectedError, RpcError, WsServer

# Short timeout for open_chat — the APK's silent-drop behaviour means we
# can't trust the absence of an ack as failure. Anything longer than ~3s
# blocks the auto-reply pipeline pointlessly.
_OPEN_CHAT_TIMEOUT_S = 3.0

log = structlog.get_logger(__name__)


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
    if article is None:
        log.info("auto_reply.skip_no_article")
        return
    if not notification_key:
        log.info("auto_reply.skip_no_notification_key")
        return

    chat_type, chat_label = _resolve_chat_label(context)
    sender = (context.get("sender") or "").strip() or None

    prompt_template = _read_prompt_template(
        auto_reply_cfg.prompt_path, config_dir=config_dir
    )
    if not prompt_template:
        log.warning("auto_reply.no_prompt_template")
        return

    # 1. Generate short summary via Opus (separate call; uses its own prompt).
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

    # 2. Compose final reply text. Code owns the trailing knowledge-base note
    #    so prompts can't accidentally shadow / disable it.
    final_text = f"{short}，已收录到 {auto_reply_cfg.vault_label} ✓"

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

    # 4. Settle delay.
    await asyncio.sleep(auto_reply_cfg.delay_after_open_chat_ms / 1000.0)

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


__all__ = ["auto_reply_after_dispatch", "should_auto_reply"]
