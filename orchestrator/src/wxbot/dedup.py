"""Cross-day URL deduplication for Obsidian writes.

Goal: when the same article is forwarded across multiple chats within a short
window, we only want one Obsidian doc. The audit JSONL (``inbox.jsonl``) is
*not* deduplicated — every dispatch still gets a line there. This module only
gates the Obsidian write step in :mod:`hermes_bridge`.

Storage
-------
Append-only JSONL at ``~/Documents/wxbot-inbox/dedup.jsonl`` (override via the
``WXBOT_INBOX_DIR`` env var, matching ``hermes_bridge``). One record per
captured doc::

    {"url_key": "mp.weixin:AbCdEfGh", "ts": "<iso8601 utc>", "path": "<abs>"}

We re-read the file on each query and walk it backwards (the recent records
are at the tail). For the project's volume (low tens of captures per day)
this is plenty fast; if it ever isn't, swap in an in-memory cache.

URL key normalization
---------------------
* mp.weixin URLs: ``url_key = "mp.weixin:" + token`` where token is the path
  segment after ``/s/``. This collapses different signed query strings
  (``chksm``, ``__biz``, etc.) onto the same canonical article.
* Other URLs: drop the ``#fragment`` only — keep the querystring because many
  business pages identify content via query params.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator
from urllib.parse import urlsplit, urlunsplit

import structlog

log = structlog.get_logger(__name__)

_DEFAULT_INBOX_DIR: Path = Path("~/Documents/wxbot-inbox").expanduser()
_DEDUP_FILE_NAME: str = "dedup.jsonl"

# Serialize append writes so concurrent dispatches don't tear lines.
_DEDUP_LOCK = threading.Lock()


def _resolve_dedup_path() -> Path:
    """Resolve the dedup file path, honoring ``WXBOT_INBOX_DIR``."""
    override = os.environ.get("WXBOT_INBOX_DIR")
    base = Path(override).expanduser() if override else _DEFAULT_INBOX_DIR
    return base / _DEDUP_FILE_NAME


def _normalize_url(url: str) -> str:
    """Compute the dedup key for a URL.

    See module docstring for the rules.
    """
    if not isinstance(url, str) or not url:
        return ""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return url.strip()

    host = (parts.hostname or "").lower()
    if host.endswith("mp.weixin.qq.com"):
        # Path is like "/s/<token>" or "/s/<token>/". Strip leading slash and
        # take the first segment after "s".
        path = parts.path or ""
        segs = [s for s in path.split("/") if s]
        if len(segs) >= 2 and segs[0] == "s":
            token = segs[1]
            return f"mp.weixin:{token}"
        # Fall through to generic handling if the path isn't /s/<token>.

    # Generic: drop fragment, keep scheme + netloc + path + query.
    cleaned = urlunsplit(
        (parts.scheme, parts.netloc, parts.path, parts.query, "")
    )
    return cleaned


def _iter_records_reversed(path: Path) -> Iterator[dict]:
    """Yield JSON records from ``path`` in reverse (newest first).

    Corrupt lines are skipped with a warning. If the file doesn't exist,
    yields nothing.
    """
    if not path.exists():
        return
    try:
        with path.open("r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError as exc:
        log.warning("dedup.read_failed", path=str(path), error=str(exc))
        return

    for raw in reversed(lines):
        line = raw.strip()
        if not line:
            continue
        try:
            yield json.loads(line)
        except (json.JSONDecodeError, ValueError) as exc:
            log.warning("dedup.bad_line", error=str(exc), line=line[:120])
            continue


def recently_captured(
    url: str,
    *,
    window_hours: float = 24.0,
    now: datetime | None = None,
) -> Path | None:
    """Return prior capture path if same ``url_key`` was seen within window.

    Args:
        url: Article URL to check.
        window_hours: Lookback window in hours (default 24).
        now: Override "now" for testing. Defaults to ``datetime.now(UTC)``.

    Returns:
        The :class:`Path` from the most recent matching record if it falls
        inside the window; ``None`` otherwise (no match, or match too old).
    """
    key = _normalize_url(url)
    if not key:
        return None

    if now is None:
        now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=window_hours)

    dedup_path = _resolve_dedup_path()
    for rec in _iter_records_reversed(dedup_path):
        rec_key = rec.get("url_key")
        if rec_key != key:
            continue
        ts_str = rec.get("ts")
        if not isinstance(ts_str, str):
            continue
        try:
            rec_ts = datetime.fromisoformat(ts_str)
        except ValueError:
            log.warning("dedup.bad_ts", ts=ts_str)
            continue
        if rec_ts.tzinfo is None:
            rec_ts = rec_ts.replace(tzinfo=timezone.utc)
        if rec_ts >= cutoff:
            prior = rec.get("path")
            return Path(prior) if prior else None
        # Most recent match for this key is already outside the window;
        # any older match would also be outside. Stop searching.
        return None

    return None


def record_capture(
    url: str,
    path: Path,
    *,
    ts: datetime | None = None,
) -> None:
    """Append a dedup record for ``url`` -> ``path``.

    Thread-safe. Best-effort: a write failure is logged but not raised, so
    dedup bookkeeping never breaks the user-facing capture flow.
    """
    key = _normalize_url(url)
    if not key:
        log.warning("dedup.skip_empty_key", url=url)
        return

    if ts is None:
        ts = datetime.now(timezone.utc)

    record = {
        "url_key": key,
        "ts": ts.isoformat(),
        "path": str(path),
    }
    line = json.dumps(record, ensure_ascii=False)

    dedup_path = _resolve_dedup_path()
    try:
        dedup_path.parent.mkdir(parents=True, exist_ok=True)
        with _DEDUP_LOCK:
            with dedup_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
                fh.write("\n")
    except OSError as exc:
        log.warning("dedup.write_failed", path=str(dedup_path), error=str(exc))


__all__ = ["recently_captured", "record_capture"]
