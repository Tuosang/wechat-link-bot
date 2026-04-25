#!/usr/bin/env python3
"""Refresh an existing capture doc using the URL in its frontmatter.

Thin wrapper kept for backwards-compatible documentation. Prefer:

    python -m wxbot refresh <path/to/captured.md>

Both invocations call ``wxbot.obsidian_writer.refresh_article`` — the same
fetch + Opus summary + render pipeline used for fresh captures, so
frontmatter shape (原作者 / 群聊或个人 / 分享人) stays consistent.

Use case: wxbot wrote a ``status: pending-manual`` skeleton because
mp.weixin's anti-scrape blocked the auto URL. Manually paste a fresh
canonical permalink into ``source:`` and run this to populate the summary.
``created``, ``captured_at``, and the ``## 我的笔记`` block are preserved.
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ORCH_ROOT = HERE.parent / "orchestrator"
sys.path.insert(0, str(ORCH_ROOT / "src"))

from dotenv import load_dotenv  # type: ignore  # noqa: E402
load_dotenv(ORCH_ROOT / ".env")

from wxbot.obsidian_writer import refresh_article  # noqa: E402


def main() -> int:
    if len(sys.argv) != 2:
        print(f"usage: {sys.argv[0]} <path/to/captured.md>", file=sys.stderr)
        print("       (or: python -m wxbot refresh <path>)", file=sys.stderr)
        return 2

    doc_path = Path(sys.argv[1]).expanduser().resolve()
    if not doc_path.exists():
        print(f"error: {doc_path} does not exist", file=sys.stderr)
        return 1

    print(f"refreshing: {doc_path}")
    try:
        result = refresh_article(doc_path)
    except (ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print(f"  title:  {result.title}")
    print(f"  status: {result.status}")
    if result.summary:
        print(f"  summary: {len(result.summary)} chars")
    else:
        print("  summary: (none — check ANTHROPIC_AUTH_TOKEN in .env)")
    print(f"wrote {result.path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
