"""Convert a captured WeChat-article URL into a structured Obsidian Markdown file.

Pipeline:
  1. **Fetch**: HTTP GET the URL (typically ``https://mp.weixin.qq.com/s/...``).
  2. **Parse**: extract title, public-account name (公众号), and body text via
     BeautifulSoup. Falls back to ``<title>`` / ``meta`` tags if the canonical
     selectors miss.
  3. **Summarize** (optional): if ``summarize=True`` AND the ``anthropic`` SDK
     is importable AND ``ANTHROPIC_API_KEY`` is set, call Claude Sonnet for a
     2-3 sentence summary plus 3-5 bullet key points. Otherwise skip.
  4. **Render**: build a Markdown document with frontmatter conforming to
     X_Lab_Library/CLAUDE.md (tags, created, updated, owner, source, plus
     wxbot-specific capture metadata).
  5. **Write**: drop the ``.md`` file under
     ``<vault>/<subfolder>/<sanitized-title>.md``. Filename collisions get a
     ``-N`` suffix.

Designed to fail soft: any step failing returns a path to a "skeleton" file
with ``status: error`` so the user has a record of the attempted capture.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

# Type alias for the optional APK-WebView fallback fetcher.
#
# Signature: ``(url: str) -> tuple[str, str] | None`` returning
# ``(html_text, final_url)`` on success, or ``None`` if the WebView path
# itself failed (Mac-side curl failure already returned). Implementations
# typically bridge the synchronous fetch path to the WS server's async
# ``send_request("fetch_via_webview", ...)`` via
# ``asyncio.run_coroutine_threadsafe`` — see ``main.py``'s wiring.
WebViewFetcher = Callable[[str], "tuple[str, str] | None"]

import requests
import structlog
from bs4 import BeautifulSoup, Tag

logger = structlog.get_logger(__name__)


# How much article body to send to the summarizer (tokens get expensive).
_SUMMARIZE_BODY_CHAR_LIMIT = 8000

# mp.weixin.qq.com aggressively blocks non-WeChat clients (returns a 32KB
# error page with `error-legacy.js`). The fix is to identify as the in-app
# WeChat browser — mp.weixin then serves the full article in <6 seconds.
# Verified 2026-04-25 against multiple article URLs that previously failed.
_DEFAULT_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 "
    "MicroMessenger/8.0.40(0x18002830) NetType/WIFI Language/zh_CN"
)
_DEFAULT_REFERER = "https://servicewechat.com/"

# Filename-unsafe characters to scrub. We keep CJK punctuation since macOS/APFS
# handles it fine and the original article title's identity is more useful.
_FILENAME_BANNED = re.compile(r"[/\\:*?\"<>|\x00-\x1f]")


@dataclass(frozen=True)
class ParsedArticle:
    """Structured view of a fetched article (any source).

    ``source_label`` and ``tag`` let per-source fetchers customise the
    rendered frontmatter / banner without us hard-coding "微信公众号" /
    "wechat-mp". They default to the WeChat values for backward
    compatibility with any caller still constructing ParsedArticle directly.
    """

    title: str
    account: str | None       # author / channel / nickname
    description: str | None   # meta description, often the lead paragraph
    body_text: str            # plain text of the article body
    canonical_url: str        # the URL we ended up at (post-redirect)
    source_label: str = "微信公众号"  # 原作者 prefix (e.g. "YouTube 频道")
    tag: str = "wechat-mp"            # frontmatter tag (e.g. "youtube")


@dataclass(frozen=True)
class WriteResult:
    """Outcome of writing a captured article."""

    path: Path
    status: str              # "ok" | "no_summary" | "error"
    title: str
    summary: str | None
    # Parsed article object (None when fetch failed, i.e. status=="error").
    # Surfaced so callers like the auto-reply pipeline can derive a short
    # summary without re-fetching the URL.
    article: ParsedArticle | None = None


# ---------------------------------------------------------------- public API


def write_article(
    url: str,
    context: dict[str, Any],
    vault_root: Path,
    subfolder: str = "01-收件箱",
    *,
    summarize: bool = True,
    timeout: float = 120.0,
    webview_fetcher: WebViewFetcher | None = None,
) -> WriteResult:
    """Fetch ``url``, render an Obsidian doc, save under the vault.

    Always returns a :class:`WriteResult`. Never raises on the happy path; on
    network or parse failures it writes a skeleton file with ``status=error``
    and the failure reason embedded so the user has a manual-fixup target.

    ``webview_fetcher`` is an optional fallback used only by the mp.weixin
    fetcher: when Mac-side curl returns the throttle / error page, we ask
    the APK to render the URL in a real Android WebView (which executes
    mp.weixin's JS challenge + carries fresh cookies) and parse the
    resulting HTML. ``None`` keeps the legacy curl-only behaviour and just
    falls through to the skeleton path on throttle.
    """
    # Layout: <vault>/<subfolder>/<YY-MM-DD>/<title>.md — one folder per
    # capture day, mirroring the user's "开发日志｜YYMMDD" convention.
    day_folder = datetime.now().strftime("%y-%m-%d")
    target_dir = (vault_root / subfolder / day_folder).expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    try:
        article = _fetch_and_parse(url, timeout=timeout, webview_fetcher=webview_fetcher)
    except Exception as exc:  # noqa: BLE001 — best-effort
        logger.warning("obsidian_writer.fetch_failed", error=str(exc))
        return _write_skeleton(
            target_dir, url, context, error=f"fetch failed: {exc}"
        )

    # Detect "fetch returned only framework HTML, no real article body" — happens
    # when mp.weixin throttles us and curl times out before the body is delivered.
    # In this case Claude would summarize "I see no actual content" which is
    # worse than just writing a skeleton with "needs retry" hint.
    if _looks_like_partial_body(article):
        logger.warning(
            "obsidian_writer.partial_body",
            title=article.title,
            body_chars=len(article.body_text),
            hint="mp.weixin likely throttled; only framework HTML received",
        )
        return _write_skeleton(
            target_dir,
            url,
            context,
            error=(
                f"fetch returned only framework HTML "
                f"(body_chars={len(article.body_text)}, title={article.title!r}). "
                "mp.weixin throttling likely. Retry later or paste manually."
            ),
        )

    summary: str | None = None
    if summarize:
        try:
            summary = _summarize_with_claude(article)
        except Exception as exc:  # noqa: BLE001
            logger.warning("obsidian_writer.summarize_failed: %s", exc)
            # Fall through with summary=None — still write the doc.

    md = _render_markdown(article, context, summary)
    path = _write_unique(target_dir, article.title, md)
    status = "ok" if summary else "no_summary"
    logger.info(
        "obsidian_writer.wrote", path=str(path), status=status, title=article.title
    )
    return WriteResult(
        path=path,
        status=status,
        title=article.title,
        summary=summary,
        article=article,
    )


def summarize_for_reply(
    article: ParsedArticle,
    *,
    chat_type: str,
    chat_label: str,
    sender: str | None,
    prompt_template: str,
    body_char_limit: int = 4000,
) -> str | None:
    """Generate a short (60–100 char) chat-reply summary for an article.

    Uses the same Anthropic client as :func:`_summarize_with_claude` (Opus
    by default) but with a separate prompt template dedicated to chat
    replies — see ``orchestrator/prompts/reply_summary.md``.

    The prompt template is read from disk by the caller and passed in here
    as ``prompt_template`` (a Python ``str.format``-style template with
    placeholders documented in the markdown header). Returns ``None`` if
    the SDK / credentials are unavailable, mirroring _summarize_with_claude
    so callers can soft-fail.
    """
    auth_token = os.environ.get("ANTHROPIC_AUTH_TOKEN")
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not auth_token and not api_key:
        return None
    try:
        import anthropic
    except ImportError:
        logger.info("obsidian_writer.anthropic_sdk_missing_for_reply")
        return None

    body = (article.body_text or "")[:body_char_limit]
    user_prompt = prompt_template.format(
        chat_type=chat_type,
        chat_label=chat_label,
        sender=sender or "(未知)",
        source_label=article.source_label,
        account=article.account or "(未知)",
        title=article.title,
        body_excerpt=body,
    )

    client_kwargs: dict[str, object] = {}
    if auth_token:
        client_kwargs["auth_token"] = auth_token
    base_url = os.environ.get("ANTHROPIC_BASE_URL")
    if base_url:
        client_kwargs["base_url"] = base_url
    timeout_ms = int(os.environ.get("API_TIMEOUT_MS", "60000"))
    client_kwargs["timeout"] = timeout_ms / 1000.0

    model = (
        os.environ.get("WXBOT_REPLY_SUMMARY_MODEL")
        or os.environ.get("WXBOT_SUMMARY_MODEL")
        or os.environ.get("ANTHROPIC_DEFAULT_OPUS_MODEL")
        or "claude-opus-4-7"
    )

    logger.info(
        "obsidian_writer.summarize_for_reply",
        model=model,
        chat_type=chat_type,
        chat_label=chat_label,
        title=article.title,
    )
    client = anthropic.Anthropic(**client_kwargs)  # type: ignore[arg-type]
    msg = client.messages.create(
        model=model,
        max_tokens=200,  # short reply — 60-100 chars + buffer
        messages=[{"role": "user", "content": user_prompt}],
    )
    if not msg.content:
        return None
    parts: list[str] = []
    for block in msg.content:
        text = getattr(block, "text", None)
        if text:
            parts.append(text)
    out = "\n".join(parts).strip() or None
    if out:
        # Strip trailing punctuation in case the model ignores the prompt.
        # The caller appends "，已收录到 X Lab 知识库 ✓" so the joint reads
        # naturally only if the model didn't already terminate the sentence.
        out = out.rstrip("。.！!？?；;")
    return out


def refresh_article(
    doc_path: Path,
    *,
    summarize: bool = True,
    timeout: float = 120.0,
    webview_fetcher: WebViewFetcher | None = None,
) -> WriteResult:
    """Re-fetch + re-summarize an existing capture doc, overwriting in place.

    Reads ``source:`` from the doc's frontmatter, runs the same fetch/summary/
    render pipeline as :func:`write_article`, and writes back to the same
    path. Preserves:

      * ``created`` field (so the original capture date is kept)
      * ``captured_at`` field
      * the user's hand-written content under the ``## 我的笔记`` heading

    Use case: ``write_article`` produced a ``status: pending-manual`` skeleton
    because the auto-discovered URL was throttled. The user manually pasted a
    fresh canonical permalink into ``source:`` and runs ``wxbot refresh`` to
    finish the capture.

    Raises ``ValueError`` if the doc has no frontmatter or no ``source:`` URL,
    and ``RuntimeError`` if the fetch returns only the throttled error page.
    """
    text = doc_path.read_text(encoding="utf-8")
    fm_match = re.match(r"^---\n(.*?)\n---\n(.*)$", text, re.S)
    if not fm_match:
        raise ValueError(f"{doc_path}: no YAML frontmatter")
    fm_block, old_body = fm_match.group(1), fm_match.group(2)

    fm = _parse_simple_frontmatter(fm_block)
    url = fm.get("source", "").strip()
    if not url:
        raise ValueError(f"{doc_path}: no 'source:' field in frontmatter")

    # Decode 群聊或个人 / 分享人 back into the context shape that
    # _render_markdown expects (group + sender, where sender=None signals
    # a private chat).
    chat_label = fm.get("群聊或个人", "").strip()
    share_person = fm.get("分享人", "").strip()
    if chat_label.startswith("【群聊】"):
        group = chat_label[len("【群聊】"):].strip()
        sender = share_person or None
    elif chat_label.startswith("【个人】"):
        group = chat_label[len("【个人】"):].strip()
        sender = None  # private — _render_markdown writes 【个人】 from this
    else:
        group = chat_label
        sender = share_person or None

    context: dict[str, Any] = {
        "group": group,
        "sender": sender,
        "captured_at": fm.get("captured_at", "").strip() or None,
    }

    article = _fetch_and_parse(url, timeout=timeout, webview_fetcher=webview_fetcher)
    if _looks_like_partial_body(article):
        raise RuntimeError(
            f"fetch returned only framework HTML (body_chars={len(article.body_text)}, "
            f"title={article.title!r}). mp.weixin throttling likely; try a different URL."
        )

    summary: str | None = None
    if summarize:
        try:
            summary = _summarize_with_claude(article)
        except Exception as exc:  # noqa: BLE001
            logger.warning("obsidian_writer.refresh_summarize_failed: %s", exc)

    rendered = _render_markdown(article, context, summary)

    # Preserve the original `created` date — _render_markdown defaults it to
    # today, but on refresh we want the doc's history to remain intact.
    original_created = fm.get("created", "").strip()
    if original_created:
        rendered = re.sub(
            r"^created: .*$", f"created: {original_created}", rendered, count=1, flags=re.M
        )

    # Preserve user's hand-written notes under "## 我的笔记".
    user_notes = _extract_user_notes(old_body)
    if user_notes and user_notes.strip() != "<!-- 留给手写 -->":
        rendered = _splice_user_notes(rendered, user_notes)

    doc_path.write_text(rendered, encoding="utf-8")
    status = "ok" if summary else "no_summary"
    logger.info(
        "obsidian_writer.refreshed",
        path=str(doc_path),
        status=status,
        title=article.title,
    )
    return WriteResult(path=doc_path, status=status, title=article.title, summary=summary)


def _parse_simple_frontmatter(fm_block: str) -> dict[str, str]:
    """Quick frontmatter parser for top-level scalar fields only.

    We only need ``source`` / ``created`` / ``captured_at`` / ``群聊或个人`` /
    ``分享人`` — all single-line scalars. Lists (``tags:``) are skipped.
    """
    out: dict[str, str] = {}
    for line in fm_block.splitlines():
        # Top-level key (no leading whitespace) followed by ': value'.
        m = re.match(r"^([一-鿿_A-Za-z][一-鿿_A-Za-z0-9]*)\s*:\s*(.*)$", line)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def _extract_user_notes(body: str) -> str:
    """Return content between '## 我的笔记' and the next '## ' or '---'."""
    m = re.search(r"## 我的笔记\s*\n+(.*?)(?=\n## |\n---\n|\Z)", body, re.S)
    return m.group(1).rstrip() if m else ""


def _splice_user_notes(rendered: str, notes: str) -> str:
    """Replace the placeholder '<!-- 留给手写 -->' with preserved user notes."""
    return re.sub(
        r"(## 我的笔记\n\n)<!-- 留给手写 -->",
        lambda mm: mm.group(1) + notes,
        rendered,
        count=1,
    )


# ---------------------------------------------------------------- fetch + parse


def _fetch_and_parse(
    url: str,
    *,
    timeout: float,
    webview_fetcher: WebViewFetcher | None = None,
) -> ParsedArticle:
    """Fetch the article page and parse it.

    Dispatches to a per-source fetcher in :mod:`wxbot.fetchers` when the URL
    matches a known site (mp.weixin / YouTube / Douyin / Xiaohongshu). Falls
    back to the generic curl + ``article``/``main`` extractor below for
    everything else (kept verbatim to avoid regressing already-working
    generic links).

    ``webview_fetcher`` is forwarded to the mp.weixin fetcher; it's a no-op
    for every other source (none of them suffer the same signed-URL throttle).
    """
    # Local import: the fetchers package imports this module (for ParsedArticle
    # / _fetch_via_curl), so we'd otherwise hit a circular import at module load.
    from .fetchers import fetch_for_url

    routed = fetch_for_url(url, timeout=timeout, webview_fetcher=webview_fetcher)
    if routed is not None:
        return routed

    html_text, final_url = _fetch_via_curl(url, timeout=timeout)
    # If we got the mp.weixin error page (small body whose JS bundle is
    # `error-legacy.js`), the signed URL's signature has expired or been
    # throttled. Try to recover by extracting the canonical permalink that
    # mp.weixin's *real* article page would have linked to — but a partial
    # response often won't contain it, so this is best-effort.
    if _looks_like_mpweixin_error(html_text):
        logger.info(
            "obsidian_writer.signed_url_error",
            body_bytes=len(html_text),
            hint="mp.weixin returned error page; signed URL likely expired",
        )
        # No straightforward recovery without knowing the canonical permalink.
        # Caller will detect partial body and fall through to skeleton.

    soup = BeautifulSoup(html_text, "lxml")

    # Title: WeChat uses h1#activity-name; fall back to og:title or <title>.
    title = (
        _text_of(soup.select_one("h1#activity-name"))
        or _meta_content(soup, "og:title")
        or _text_of(soup.select_one("title"))
        or "Untitled"
    )

    # Public account name: a#js_name on mp.weixin pages; og:site_name elsewhere.
    account = (
        _text_of(soup.select_one("a#js_name"))
        or _meta_content(soup, "og:site_name")
        or _text_of(soup.select_one(".rich_media_meta_link"))
    )

    description = _meta_content(soup, "description") or _meta_content(
        soup, "og:description"
    )

    # Body: WeChat puts content in div#js_content; on other sites try article/main.
    body_el = (
        soup.select_one("div#js_content")
        or soup.select_one("article")
        or soup.select_one("main")
        or soup.select_one(".rich_media_content")
    )
    body_text = (
        body_el.get_text("\n", strip=True) if body_el else html_text[:5000]
    )

    return ParsedArticle(
        title=title.strip(),
        account=account.strip() if account else None,
        description=description.strip() if description else None,
        body_text=body_text,
        canonical_url=final_url or url,
    )


def _fetch_via_curl(url: str, *, timeout: float) -> tuple[str, str]:
    """Shell out to curl, writing to a tempfile to avoid the subprocess
    pipe-buffering issue we hit on Python 3.14 (capture_output stalls
    indefinitely on multi-hundred-KB responses even though curl finishes
    in <2s when run from a shell).
    """
    import subprocess
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".html", delete=False) as out_f:
        out_path = out_f.name
    try:
        import shlex
        # Build a shell command string. Going through `shell=True` is much
        # more reliable than direct exec on macOS + Python 3.14 — direct exec
        # consistently hangs on mp.weixin while the same shell command works
        # in 2-5 seconds. We don't fully understand the root cause; suspect
        # some inherited fd / TTY interaction.
        cmd_parts = [
            "curl",
            "-sS",
            "--compressed",
            "--location",
            "--max-time", str(int(timeout)),
            "--connect-timeout", "10",
            "-A", _DEFAULT_UA,
            "-H", "Accept-Language: zh-CN,zh;q=0.9,en;q=0.8",
            "-H", f"Referer: {_DEFAULT_REFERER}",
            "-o", out_path,
            url,
        ]
        cmd_str = " ".join(shlex.quote(p) for p in cmd_parts) + " </dev/null"
        proc = subprocess.run(
            cmd_str,
            shell=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout + 5,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"curl exit {proc.returncode}: {proc.stderr.strip()[:200]}"
            )
        final_url = url
        with open(out_path, "rb") as f:
            html_text = f.read().decode("utf-8", errors="replace")
        return html_text, final_url
    finally:
        try:
            os.unlink(out_path)
        except OSError:
            pass


def _text_of(el: Tag | None) -> str | None:
    return el.get_text(strip=True) if el is not None else None


def _looks_like_mpweixin_error(html_text: str) -> bool:
    """mp.weixin's error page is a small (~30KB) shell loading ``error-legacy.js``.

    When Sogou's signature has expired or the request is rate-limited,
    mp.weixin serves this page instead of the article. Distinguishable from
    the real article page by the absence of ``js_content`` div + the presence
    of the error bundle URL.
    """
    if not html_text:
        return False
    if len(html_text) > 200_000:
        return False  # real article pages are >200KB
    return "error-legacy" in html_text or "/error-" in html_text


def _looks_like_partial_body(article: ParsedArticle) -> bool:
    """Heuristic: did we receive enough HTML to actually summarize?

    mp.weixin returns framework HTML (JS error reporting, page init scripts)
    in the first ~5KB; the article body comes later. When throttled / curl
    times out early, we end up with the framework only — the body extractor
    falls back to ``html_text[:5000]`` which is just JS, not Chinese prose.

    This check is intentionally **mp.weixin-specific**: YouTube transcripts
    can legitimately be empty, Douyin / Xiaohongshu posts are often short
    (a one-line caption). For those sources we'd rather write a small note
    with whatever we got than throw a "pending-manual" skeleton — the
    fetcher already surfaces failure reasons inside ``body_text``.
    """
    # Per-source fetchers (YouTube / Douyin / Xiaohongshu) set tag != wechat-mp;
    # bypass the throttle-detection heuristic entirely for those.
    tag = getattr(article, "tag", None) or "wechat-mp"
    if tag != "wechat-mp":
        return False

    body = article.body_text or ""
    # Empty or near-empty body
    if len(body) < 200:
        return True
    # Title fallback to "Untitled" means the WeChat-specific selectors all
    # missed → almost certainly framework-only HTML.
    if article.title in (None, "", "Untitled"):
        return True
    # Body contains JS/HTML keywords but very few Chinese characters → looks
    # like a JavaScript blob, not article prose.
    chinese_chars = sum(1 for ch in body if "一" <= ch <= "鿿")
    js_markers = sum(body.count(m) for m in ("function", "BadJs", "var ", "window."))
    if chinese_chars < 100 and js_markers > 2:
        return True
    return False


def _meta_content(soup: BeautifulSoup, key: str) -> str | None:
    el = soup.select_one(f'meta[property="{key}"]') or soup.select_one(
        f'meta[name="{key}"]'
    )
    if el is None:
        return None
    val = el.get("content")
    return val.strip() if isinstance(val, str) and val.strip() else None


# ---------------------------------------------------------------- summarize


def _summarize_with_claude(article: ParsedArticle) -> str | None:
    """Call Claude Sonnet to produce a 2-3 sentence summary + key points.

    Honors three sets of env vars:
      * ``ANTHROPIC_API_KEY`` (standard public Anthropic key, x-api-key header), OR
      * ``ANTHROPIC_AUTH_TOKEN`` (Bearer auth, used by internal/Bedrock proxies)
      * ``ANTHROPIC_BASE_URL`` (custom proxy endpoint)
      * ``ANTHROPIC_DEFAULT_SONNET_MODEL`` (proxy-specific model name)
      * ``API_TIMEOUT_MS`` (per-request timeout, defaults 60s)

    Gracefully returns ``None`` if neither the SDK nor any auth credential
    is available. Caller treats that as "no summary".
    """
    auth_token = os.environ.get("ANTHROPIC_AUTH_TOKEN")
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not auth_token and not api_key:
        return None
    try:
        import anthropic  # local import: SDK is optional
    except ImportError:
        logger.info("obsidian_writer.anthropic_sdk_missing")
        return None

    body = article.body_text[:_SUMMARIZE_BODY_CHAR_LIMIT]
    # Prompt explicitly avoids markdown ## headings since the writer wraps the
    # response with its own "## 摘要 / 关键要点" section header (avoids nested
    # heading hierarchy in the rendered note).
    source_label = getattr(article, "source_label", None) or "微信公众号"
    # YouTube body is a transcript with [mm:ss] prefixes; cue Opus to ignore
    # the timestamps when summarising. For Douyin / Xiaohongshu the body is
    # a short post description — phrasing as "内容" works for all.
    kind_word = "视频字幕" if source_label.startswith("YouTube") else "内容"
    user_prompt = (
        f"以下是来自「{source_label}」的{kind_word}，请用中文输出：\n"
        "**第一部分：摘要**（一段 2-3 句话，聚焦核心论点和结论，不要 markdown 标题）\n"
        "**第二部分：关键要点**（3-5 条 bullet，每条以 `- **xxx**：xxx` 格式开头）\n\n"
        "请用 `---` 一行分隔两部分。不要在响应中加任何 `##` 或 `#` 标题。\n\n"
        f"标题：{article.title}\n"
        f"作者/来源：{article.account or '未知'}\n\n"
        f"正文：\n{body}"
    )

    # Build client kwargs explicitly — the SDK reads ANTHROPIC_API_KEY and
    # ANTHROPIC_BASE_URL from env automatically, but ANTHROPIC_AUTH_TOKEN
    # is more reliably set via constructor for older SDK versions.
    client_kwargs: dict[str, object] = {}
    if auth_token:
        client_kwargs["auth_token"] = auth_token
    base_url = os.environ.get("ANTHROPIC_BASE_URL")
    if base_url:
        client_kwargs["base_url"] = base_url
    timeout_ms = int(os.environ.get("API_TIMEOUT_MS", "60000"))
    client_kwargs["timeout"] = timeout_ms / 1000.0

    # Per user instruction (2026-04-25): all summaries use Opus for highest
    # quality. ``WXBOT_SUMMARY_MODEL`` still overrides if explicitly set.
    model = (
        os.environ.get("WXBOT_SUMMARY_MODEL")
        or os.environ.get("ANTHROPIC_DEFAULT_OPUS_MODEL")
        or "claude-opus-4-7"
    )

    logger.info("obsidian_writer.summarize: model=%s base_url=%s", model, base_url)
    client = anthropic.Anthropic(**client_kwargs)  # type: ignore[arg-type]
    msg = client.messages.create(
        model=model,
        max_tokens=1500,  # Opus tends toward longer structured output
        messages=[{"role": "user", "content": user_prompt}],
    )
    if not msg.content:
        return None
    parts: list[str] = []
    for block in msg.content:
        text = getattr(block, "text", None)
        if text:
            parts.append(text)
    return "\n".join(parts).strip() or None


# ---------------------------------------------------------------- render


def _render_markdown(
    article: ParsedArticle, context: dict[str, Any], summary: str | None
) -> str:
    today = datetime.now().strftime("%Y-%m-%d")
    captured_at = context.get("captured_at") or datetime.now().astimezone().isoformat(
        timespec="seconds"
    )

    # Per-source tag (wechat-mp / youtube / douyin / xiaohongshu) plus the
    # generic "clipping" classifier so existing Obsidian queries keep working.
    source_tag = getattr(article, "tag", None) or "wechat-mp"
    tags = ["clipping", source_tag]
    # Optional: pull a topic tag from group name if it has one (cheap heuristic).
    group = (context.get("group") or "").strip()
    if "AI" in group:
        tags.append("AI")

    # Distinguish 群聊 vs 个人 via the sender-extraction signal:
    # group chats produce notification body like "Sender: text" (sender set);
    # private chats have title = contact, body = bare message (sender is None).
    sender = (context.get("sender") or "").strip() or None
    if sender:
        chat_label = f"【群聊】{group}" if group else f"【群聊】(unknown)"
        share_person = sender
    else:
        # Private chat — the WeChat contact name lives in the notification title.
        chat_label = f"【个人】{group}" if group else "【个人】(unknown)"
        share_person = group or "(unknown)"

    # Frontmatter follows the user's _Message_Bot convention.
    fm_lines = [
        "---",
        "tags:",
        *[f"  - {t}" for t in tags],
        f"source: {article.canonical_url}",
        f"created: {today}",
        f"updated: {today}",
    ]
    if article.account:
        # Per-source label keeps the "原作者: <kind>｜<name>" shape but lets
        # YouTube / Douyin / Xiaohongshu show their own kind word.
        source_label = getattr(article, "source_label", None) or "微信公众号"
        fm_lines.append(f"原作者: {source_label}｜{article.account}")
    fm_lines.append(f"群聊或个人: {chat_label}")
    fm_lines.append(f"分享人: {share_person}")
    fm_lines.append(f"captured_at: {captured_at}")
    fm_lines.append("captured_via: wxbot")
    fm_lines.append(f"status: {'read' if summary else 'pending-summary'}")
    fm_lines.append("---")

    body_parts: list[str] = ["\n".join(fm_lines), "", f"# {article.title}", ""]

    # Capture banner.
    banner_lines = ["> [!info]+ 自动捕获 by wxbot"]
    if article.account:
        banner_label = getattr(article, "source_label", None) or "公众号"
        banner_lines.append(f"> - **{banner_label}**：{article.account}")
    banner_lines.append(f"> - **{'群聊' if sender else '个人'}**：{group or '(unknown)'}")
    if sender:
        banner_lines.append(f"> - **分享人**：{sender}")
    banner_lines.append(f"> - **原文**：[{article.canonical_url[:80]}]({article.canonical_url})")
    body_parts.append("\n".join(banner_lines))
    body_parts.append("")

    # Summary or pending placeholder.
    body_parts.append("## 摘要 / 关键要点")
    body_parts.append("")
    if summary:
        body_parts.append(summary)
    else:
        body_parts.append(
            "<!-- 摘要未生成：anthropic SDK 未装、ANTHROPIC_API_KEY 未设、或 API 调用失败。 -->"
        )
        body_parts.append("_(待补)_")
    body_parts.append("")

    # User notes section.
    body_parts.append("## 我的笔记")
    body_parts.append("")
    body_parts.append("<!-- 留给手写 -->")
    body_parts.append("")

    # Original (truncated to keep file size reasonable; full URL is in frontmatter).
    body_parts.append("---")
    body_parts.append("")
    body_parts.append("## 原文（节选）")
    body_parts.append("")
    snippet = article.body_text[:3000]
    if len(article.body_text) > 3000:
        snippet += "\n\n_…（截断，完整内容见原文链接）_"
    body_parts.append(snippet)

    return "\n".join(body_parts) + "\n"


# ---------------------------------------------------------------- file write


def _write_skeleton(
    target_dir: Path, url: str, context: dict[str, Any], *, error: str
) -> WriteResult:
    """Write a placeholder doc when fetching/parsing fails.

    Uses the title from ``context["title"]`` (set by the trigger pipeline from
    the notification text, e.g. ``[链接] <title>``) so the file is still
    findable / usable even without a successful body fetch.
    """
    today = datetime.now().strftime("%Y-%m-%d")
    captured_at = context.get("captured_at") or datetime.now().astimezone().isoformat(
        timespec="seconds"
    )
    title = (context.get("title") or "").strip() or f"未抓取-{today}"
    group = (context.get("group") or "").strip()
    sender = (context.get("sender") or "").strip() or None
    if sender:
        chat_label = f"【群聊】{group}" if group else "【群聊】(unknown)"
        share_person = sender
    else:
        chat_label = f"【个人】{group}" if group else "【个人】(unknown)"
        share_person = group or "(unknown)"

    fm = [
        "---",
        "tags:",
        "  - clipping",
        "  - wechat-mp",
        "  - pending-manual",
        f"source: {url}",
        f"created: {today}",
        f"updated: {today}",
        f"群聊或个人: {chat_label}",
        f"分享人: {share_person}",
        f"captured_at: {captured_at}",
        "captured_via: wxbot",
        "status: pending-manual",
        "---",
        "",
        f"# {title}",
        "",
        "> [!warning]+ 自动抓取未完成",
        f"> wxbot 检测到了这条卡片消息（{chat_label}，分享人 **{share_person}**），但 mp.weixin 的反爬阻止了正文抓取。",
        ">",
        "> **手动闭环**（约 30 秒）：",
        "> 1. 在微信里**点开这条卡片** → 右上角 ⋯ → **复制链接**",
        "> 2. 用复制到的 URL **替换上面 `source:` 字段**（保持其他字段不变）",
        "> 3. 在终端跑：",
        ">",
        "> ```bash",
        "> cd ~/wechat-link-bot/orchestrator",
        "> set -a && source .env && set +a",
        "> .venv/bin/python -m wxbot refresh \"<本文件的绝对路径>\"",
        "> ```",
        ">",
        "> 也可以用旧脚本 `~/wechat-link-bot/scripts/refresh_doc.py <path>`（同一逻辑）。",
        "> 命令会重新抓正文 + 跑 Opus 摘要，自动覆盖本文件，但保留 `## 我的笔记` 段。",
        "",
        "## 故障详情",
        "",
        "```",
        error,
        "```",
        "",
        "## 我的笔记",
        "",
        "<!-- 即使没有自动摘要，也可以手写笔记 -->",
    ]
    md = "\n".join(fm) + "\n"
    path = _write_unique(target_dir, title, md)
    return WriteResult(path=path, status="error", title=title, summary=None)


def _sanitize_filename(name: str, max_len: int = 80) -> str:
    cleaned = _FILENAME_BANNED.sub("_", name).strip()
    # Trim trailing dots/spaces (Windows would care; harmless on macOS).
    cleaned = cleaned.rstrip(". ")
    if not cleaned:
        cleaned = "untitled"
    return cleaned[:max_len]


def _write_unique(target_dir: Path, title: str, content: str) -> Path:
    """Write content to ``<title>.md`` under target_dir, suffixing on collision."""
    base = _sanitize_filename(title)
    path = target_dir / f"{base}.md"
    n = 1
    while path.exists():
        n += 1
        path = target_dir / f"{base}-{n}.md"
    path.write_text(content, encoding="utf-8")
    return path


__all__ = [
    "ParsedArticle",
    "WriteResult",
    "write_article",
    "refresh_article",
]
