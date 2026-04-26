"""Bridge between the trigger pipeline and downstream sinks.

Two outputs, in priority order:

  1. **JSONL audit log** at ``~/Documents/wxbot-inbox/inbox.jsonl`` — every
     dispatched URL gets one line. This is always-on, fast, and the canonical
     "what did wxbot capture" record. Independent of Obsidian.

  2. **Obsidian Markdown file** at ``<vault>/<subfolder>/<title>.md`` — opt-in
     via ``configure_obsidian``. When enabled and the URL is a known article
     source (currently ``mp.weixin.qq.com``), :func:`dispatch` calls into
     :mod:`obsidian_writer` to fetch + (optionally) summarize + write a
     structured doc. Runs synchronously but exceptions are caught — a bad
     fetch never breaks the JSONL audit path.

Configure once at startup via :func:`configure_obsidian` (called from
``main.py`` after loading the YAML config).
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

logger = logging.getLogger(__name__)

# All writes to the inbox are serialized so concurrent dispatches can't
# interleave half-written JSON lines.
_INBOX_LOCK = threading.Lock()

_DEFAULT_INBOX_DIR: Path = Path("~/Documents/wxbot-inbox").expanduser()
_INBOX_FILE_NAME: str = "inbox.jsonl"

# Module-level Obsidian config, set by configure_obsidian. None disables.
_OBSIDIAN_CONFIG: dict[str, Any] | None = None
_OBSIDIAN_LOCK = threading.Lock()


def configure_obsidian(
    vault: Path | None,
    subfolder: str = "01-收件箱",
    summarize: bool = True,
    *,
    inner_vault: Path | None = None,
    inner_subfolder: str = "03-AI日报",
    sensitive_keywords: list[str] | None = None,
    webview_fetcher: Callable[[str], "tuple[str, str] | None"] | None = None,
) -> None:
    """Configure the Obsidian write step. Pass ``vault=None`` to disable.

    Sensitive routing: if ``sensitive_keywords`` is non-empty and the dispatch
    context contains any of those substrings, the article is written to
    ``inner_vault``/``inner_subfolder`` instead of the public ``vault``. When
    ``inner_vault`` is None but a keyword matches, the dispatcher falls back to
    the public vault with a WARNING log.

    ``webview_fetcher`` is the optional APK-WebView fallback used by the
    mp.weixin fetcher (see :mod:`wxbot.fetchers.mp_weixin`). It's a sync
    callable ``(url) -> (html, final_url) | None`` that wraps the WS server's
    async ``send_request("fetch_via_webview", ...)``. ``None`` keeps the
    legacy curl-only behaviour.
    """
    global _OBSIDIAN_CONFIG
    with _OBSIDIAN_LOCK:
        if vault is None:
            _OBSIDIAN_CONFIG = None
            logger.info("hermes_bridge: Obsidian write disabled")
        else:
            _OBSIDIAN_CONFIG = {
                "vault": Path(vault).expanduser(),
                "subfolder": subfolder,
                "summarize": summarize,
                "inner_vault": Path(inner_vault).expanduser() if inner_vault else None,
                "inner_subfolder": inner_subfolder,
                "sensitive_keywords": list(sensitive_keywords) if sensitive_keywords else [],
                "webview_fetcher": webview_fetcher,
            }
            logger.info(
                "hermes_bridge: Obsidian write enabled, vault=%s, summarize=%s, "
                "inner_vault=%s, sensitive_keywords=%s, webview_fetcher=%s",
                vault,
                summarize,
                inner_vault,
                _OBSIDIAN_CONFIG["sensitive_keywords"],
                "set" if webview_fetcher else "none",
            )


def _resolve_inbox_path() -> Path:
    """Resolve the inbox file path, honoring ``WXBOT_INBOX_DIR`` if set."""
    override = os.environ.get("WXBOT_INBOX_DIR")
    base = Path(override).expanduser() if override else _DEFAULT_INBOX_DIR
    return base / _INBOX_FILE_NAME


def _coerce_jsonable(value: Any) -> Any:
    """Best-effort conversion of arbitrary context values to JSON-friendly types."""
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, Mapping):
        return {str(k): _coerce_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_coerce_jsonable(v) for v in value]
    if isinstance(value, (bytes, bytearray)):
        # Don't dump raw screenshot bytes into the JSONL — record size only.
        return {"__bytes__": len(value)}
    return repr(value)


def dispatch(url: str, context: dict):
    """Hand a resolved article URL off to the downstream agent.

    Returns the :class:`obsidian_writer.WriteResult` when the Obsidian write
    branch ran (status in {"ok","no_summary","error"}), or ``None`` when
    the URL was deduped, the host wasn't in the writable whitelist, or
    Obsidian was disabled. Callers can use ``result.article`` to feed the
    auto-reply pipeline without re-fetching the URL.

    For the MVP, this:
      1. Appends a single JSON line to ``~/Documents/wxbot-inbox/inbox.jsonl``
         with the timestamp, URL, and context payload.
      2. Optionally writes an Obsidian markdown via :mod:`obsidian_writer`.

    Args:
        url: A resolved article URL (typically ``https://mp.weixin.qq.com/...``
            or a plain link extracted from a notification).
        context: Arbitrary metadata (group name, sender, message text,
            screenshot path, etc.). Non-JSON-serializable values are
            best-effort-coerced; raw ``bytes`` are summarized by length
            rather than embedded.

    Raises:
        OSError: If the inbox directory cannot be created or the file
            cannot be appended to.
    """
    if not url or not isinstance(url, str):
        raise ValueError(f"hermes_bridge.dispatch: url must be a non-empty str, got {url!r}")

    inbox_path = _resolve_inbox_path()
    inbox_path.parent.mkdir(parents=True, exist_ok=True)

    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "url": url,
        "context": _coerce_jsonable(dict(context) if context else {}),
    }
    line = json.dumps(record, ensure_ascii=False)

    with _INBOX_LOCK:
        with inbox_path.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.write("\n")

    # Step 2: optionally write Obsidian Markdown via obsidian_writer.
    cfg = _OBSIDIAN_CONFIG
    if cfg and _is_obsidian_writable(url):
        # Cross-day dedup: same article forwarded multiple times within 24h
        # only generates one Obsidian doc. Audit JSONL above is *not* gated.
        from .dedup import recently_captured, record_capture

        prior = recently_captured(url)
        if prior is not None:
            logger.info(
                "hermes_bridge.dedup_hit: url=%s prior=%s (skipping Obsidian write)",
                url,
                prior,
            )
            return None

        try:
            from .obsidian_writer import write_article  # local import: keeps
            # hermes_bridge importable even if requests/bs4 aren't installed.

            # Sensitive-keyword routing: pick inner vs. public vault based on
            # substring match against the visible dispatch context (group /
            # sender / message_text / title) plus the URL itself.
            ctx_for_match = context or {}
            haystack = " ".join(
                str(ctx_for_match.get(k, "") or "")
                for k in ("group", "sender", "message_text", "title")
            ) + " " + url
            matched_keyword: str | None = None
            for kw in cfg.get("sensitive_keywords") or []:
                if kw and kw in haystack:
                    matched_keyword = kw
                    break

            inner_vault = cfg.get("inner_vault")
            if matched_keyword and inner_vault is not None:
                vault_root = inner_vault
                subfolder_used = cfg.get("inner_subfolder", "03-AI日报")
                routed_inner = True
            else:
                if matched_keyword and inner_vault is None:
                    logger.warning(
                        "hermes_bridge.sensitive_no_inner_vault keyword=%s url=%s",
                        matched_keyword,
                        url,
                    )
                vault_root = cfg["vault"]
                subfolder_used = cfg["subfolder"]
                routed_inner = False

            logger.info(
                "hermes_bridge.routed inner=%s matched_keyword=%s url=%s",
                routed_inner,
                matched_keyword,
                url,
            )

            result = write_article(
                url,
                dict(context) if context else {},
                vault_root=vault_root,
                subfolder=subfolder_used,
                summarize=cfg["summarize"],
                webview_fetcher=cfg.get("webview_fetcher"),
            )
            # Only record successful writes; skeleton/error files shouldn't
            # occupy the 24h dedup slot — let the next forward retry the fetch.
            if result.status in ("ok", "no_summary"):
                record_capture(url, result.path)
            logger.info(
                "hermes_bridge.obsidian_wrote: status=%s path=%s",
                result.status,
                result.path,
            )
            return result
        except Exception:
            # Don't let Obsidian failures break the audit path.
            logger.exception("hermes_bridge.obsidian_write_failed")
            return None
    else:
        logger.info(
            "hermes_bridge: stub-only (no Obsidian) for url=%s (logged to %s)",
            url,
            inbox_path,
        )
    return None


def _is_obsidian_writable(url: str) -> bool:
    """Sites we know how to extract title/body from.

    See :mod:`wxbot.fetchers` for the per-source extractors. Adding a host
    here without a matching fetcher is harmless — the writer falls back to
    its generic ``article``/``main`` selector — but the per-source ones give
    much better titles, authors, and bodies.
    """
    if not isinstance(url, str):
        return False
    needles = (
        "mp.weixin.qq.com",
        "youtube.com",
        "youtu.be",
        "v.douyin.com",
        "douyin.com",
        "iesdouyin.com",
        "xhslink.com",
        "xiaohongshu.com",
        "xhs.cn",
    )
    return any(n in url for n in needles)


__all__ = ["dispatch", "configure_obsidian"]
