#!/usr/bin/env python3
"""Refresh an existing capture doc using the URL in its frontmatter.

Usage:
    ./scripts/refresh_doc.py <path/to/captured.md>

Workflow:
1. Reads frontmatter from <path>
2. Extracts ``source:`` URL
3. Re-fetches via the obsidian_writer pipeline (curl + Sogou-fresh)
4. Generates Opus summary
5. Overwrites the file in place, preserving the user's tags / sender /
   captured_at fields, updating ``updated`` and ``status``.

Use case: wxbot wrote a ``status: pending-manual`` skeleton because the
auto-Sogou URL was blocked. You manually copied the canonical permalink
from WeChat (the ``__biz=...&mid=...`` form) and pasted it as ``source:``.
Now run this to populate the summary.
"""
from __future__ import annotations

import re
import sys
from datetime import datetime
from pathlib import Path

# Project layout: ./scripts/<this>.py -> ./orchestrator/.
HERE = Path(__file__).resolve().parent
ORCH_ROOT = HERE.parent / "orchestrator"
sys.path.insert(0, str(ORCH_ROOT / "src"))

# Load .env
from dotenv import load_dotenv  # type: ignore
load_dotenv(ORCH_ROOT / ".env")

from wxbot.obsidian_writer import _fetch_and_parse, _summarize_with_claude  # noqa: E402


def main() -> int:
    if len(sys.argv) != 2:
        print(f"usage: {sys.argv[0]} <path/to/captured.md>", file=sys.stderr)
        return 2

    doc_path = Path(sys.argv[1]).expanduser().resolve()
    if not doc_path.exists():
        print(f"error: {doc_path} does not exist", file=sys.stderr)
        return 1

    text = doc_path.read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n(.*)$", text, re.S)
    if not m:
        print(f"error: {doc_path} has no YAML frontmatter", file=sys.stderr)
        return 1
    fm_block = m.group(1)

    m_url = re.search(r"^source:\s*(.+)$", fm_block, re.M)
    if not m_url:
        print("error: no 'source:' in frontmatter", file=sys.stderr)
        return 1
    url = m_url.group(1).strip()
    if not url:
        print("error: 'source:' field is empty", file=sys.stderr)
        return 1
    print(f"[1/3] source URL: {url[:120]}{'...' if len(url) > 120 else ''}")

    print(f"[2/3] fetching + parsing...")
    try:
        article = _fetch_and_parse(url, timeout=60.0)
    except Exception as exc:
        print(f"error: fetch failed: {exc}", file=sys.stderr)
        return 1
    print(f"      title: {article.title}")
    print(f"      account: {article.account}")
    print(f"      body chars: {len(article.body_text)}")

    if len(article.body_text) < 500:
        print(
            f"warning: body is only {len(article.body_text)} chars — may be "
            f"the mp.weixin error page. Try a different URL.",
            file=sys.stderr,
        )

    print(f"[3/3] summarizing via Opus...")
    summary = _summarize_with_claude(article)
    if not summary:
        print("error: Claude returned no summary (key/proxy/SDK unavailable?)", file=sys.stderr)
        return 1
    print(f"      {len(summary)} chars")

    # Update frontmatter: status -> read, updated -> today
    today = datetime.now().strftime("%Y-%m-%d")
    fm_block = re.sub(r"^status:.*$", "status: read", fm_block, flags=re.M)
    fm_block = re.sub(r"^updated:.*$", f"updated: {today}", fm_block, flags=re.M)

    # Pull captured fields for banner
    group = (re.search(r"^信息分享源头:\s*(.+)$", fm_block, re.M) or [None, ""])[1].strip()
    sender = (re.search(r"^Sender:\s*(.+)$", fm_block, re.M) or [None, ""])[1].strip()

    body_parts = [
        f"# {article.title}",
        "",
        "> [!info]+ 自动捕获 by wxbot（refresh）",
    ]
    if article.account:
        body_parts.append(f"> - **公众号**：{article.account}")
    if group:
        body_parts.append(f"> - **群聊**：{group}")
    if sender:
        body_parts.append(f"> - **发送者**：{sender}")
    body_parts.append(f"> - **原文**：[mp.weixin.qq.com]({url})")
    body_parts.append("> - **摘要模型**：Opus")
    body_parts.append("")
    body_parts.append("## 摘要 / 关键要点")
    body_parts.append("")
    body_parts.append(summary)
    body_parts.append("")
    body_parts.append("## 我的笔记")
    body_parts.append("")
    body_parts.append("<!-- 留给手写 -->")
    body_parts.append("")
    body_parts.append("---")
    body_parts.append("")
    body_parts.append("## 原文（节选）")
    body_parts.append("")
    snippet = article.body_text[:3000]
    if len(article.body_text) > 3000:
        snippet += "\n\n_…（截断，完整内容见原文链接）_"
    body_parts.append(snippet)

    new_doc = "---\n" + fm_block + "\n---\n\n" + "\n".join(body_parts) + "\n"
    doc_path.write_text(new_doc, encoding="utf-8")
    print(f"\n✅ refreshed {doc_path}")
    print(f"   status: pending-manual → read")
    print(f"   summary length: {len(summary)} chars")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
