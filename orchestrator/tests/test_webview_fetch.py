"""Tests for the APK-WebView mp.weixin fallback path.

When Mac-side curl returns the throttle / error page for an mp.weixin
signed URL, the fetcher should call back into the supplied
``webview_fetcher`` callable (which IRL wraps a WS request to the APK)
and use its rendered HTML instead.

These tests exercise:

  1. ``_should_use_webview_fallback`` heuristic.
  2. ``fetch_mp_weixin`` invokes ``webview_fetcher`` when curl response is
     throttle-shaped, AND uses the WebView HTML for parsing.
  3. ``write_article`` (end to end, no anthropic) plumbs webview_fetcher
     through and produces a successful doc instead of a skeleton when the
     WebView fallback returns a real article.
  4. ``write_article`` writes a skeleton (status=error / pending-manual)
     when both curl and WebView return throttle-shaped HTML.
  5. ``hermes_bridge.configure_obsidian`` accepts ``webview_fetcher`` and
     forwards it to ``write_article``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from wxbot import hermes_bridge
from wxbot.fetchers import mp_weixin
from wxbot.obsidian_writer import write_article


# ---------------------------------------------------------------- helpers

# A canonical-looking throttle response (≈ what mp.weixin serves to non-
# whitelisted IP / UA combos): tiny, mentions error-legacy.js, no js_content.
_THROTTLE_HTML = (
    "<html><head><title>error</title></head>"
    "<body><script src='/error-legacy.js'></script></body></html>"
)

# A "real" article response — large enough to bypass the size heuristic
# and containing the WeChat-specific selectors fetch_mp_weixin keys off.
_REAL_HTML = (
    "<html><head>"
    "<meta property='og:title' content='大模型最新进展'>"
    "</head><body>"
    "<h1 id='activity-name'> 大模型最新进展 </h1>"
    "<a id='js_name'>机器之心</a>"
    "<div id='js_content'>"
    + ("<p>本文介绍了大模型最新进展。" * 200 + "</p>")  # ~10 KB Chinese
    + "</div></body></html>"
) + ("<!-- pad -->" * 5000)  # >> 50 KB total to bypass size heuristic


# ---------------------------------------------------------------- unit


def test_should_use_webview_fallback_recognises_error_page() -> None:
    assert mp_weixin._should_use_webview_fallback(_THROTTLE_HTML) is True


def test_should_use_webview_fallback_recognises_short_body() -> None:
    short = "<html><body>" + ("x" * 1000) + "</body></html>"
    assert mp_weixin._should_use_webview_fallback(short) is True


def test_should_use_webview_fallback_passes_real_article() -> None:
    assert mp_weixin._should_use_webview_fallback(_REAL_HTML) is False


def test_should_use_webview_fallback_treats_empty_as_throttled() -> None:
    assert mp_weixin._should_use_webview_fallback("") is True


def test_should_use_webview_fallback_recognises_empty_body_shell() -> None:
    """Large HTML with empty #js_content — mp.weixin's JS-gated shell.
    Slips past the 50 KB size check; only the body-extraction fallback
    catches it."""
    shell = (
        "<html><head>"
        "<meta property='og:title' content='被 JS 网关挡住的文章'>"
        "</head><body>"
        "<h1 id='activity-name'>被 JS 网关挡住的文章</h1>"
        "<div id='js_content'></div>"
        "</body></html>"
    ) + ("<!-- pad -->" * 5000)  # >> 50 KB total
    assert len(shell) > 50_000
    assert mp_weixin._should_use_webview_fallback(shell) is True
    assert mp_weixin._webview_fallback_reason(shell) == "empty_body"


# ---------------------------------------------------------------- fetcher


def test_fetch_mp_weixin_uses_webview_when_curl_throttled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When curl returns throttle HTML and a webview_fetcher is supplied,
    the fetcher should call the WebView path and parse THAT html."""
    monkeypatch.setattr(
        "wxbot.fetchers.mp_weixin._fetch_via_curl",
        lambda url, *, timeout: (_THROTTLE_HTML, url),
    )
    calls: list[str] = []

    def fake_webview(url: str) -> tuple[str, str]:
        calls.append(url)
        return (_REAL_HTML, "https://mp.weixin.qq.com/s/canonical-token")

    article = mp_weixin.fetch_mp_weixin(
        "https://mp.weixin.qq.com/s/abc?signature=expired",
        timeout=5.0,
        webview_fetcher=fake_webview,
    )
    assert calls == ["https://mp.weixin.qq.com/s/abc?signature=expired"]
    assert article.title == "大模型最新进展"
    assert article.account == "机器之心"
    assert "本文介绍了" in article.body_text
    # Final URL should be updated to whatever WebView resolved to.
    assert article.canonical_url == "https://mp.weixin.qq.com/s/canonical-token"


def test_fetch_mp_weixin_skips_webview_when_curl_already_succeeded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If curl already returned a healthy article, webview_fetcher MUST NOT
    be invoked — saves a round-trip and avoids double-loading."""
    monkeypatch.setattr(
        "wxbot.fetchers.mp_weixin._fetch_via_curl",
        lambda url, *, timeout: (_REAL_HTML, url),
    )
    calls: list[str] = []

    def fake_webview(url: str) -> tuple[str, str]:
        calls.append(url)
        return (_REAL_HTML, url)

    article = mp_weixin.fetch_mp_weixin(
        "https://mp.weixin.qq.com/s/abc",
        timeout=5.0,
        webview_fetcher=fake_webview,
    )
    assert calls == [], "webview_fetcher must not run when curl is healthy"
    assert article.title == "大模型最新进展"


def test_fetch_mp_weixin_falls_through_when_webview_returns_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the WebView path itself fails, the fetcher must not crash — it
    should parse whatever curl produced (likely yielding a partial body
    that the caller's _looks_like_partial_body will catch)."""
    monkeypatch.setattr(
        "wxbot.fetchers.mp_weixin._fetch_via_curl",
        lambda url, *, timeout: (_THROTTLE_HTML, url),
    )

    def fake_webview(url: str) -> None:
        return None

    article = mp_weixin.fetch_mp_weixin(
        "https://mp.weixin.qq.com/s/abc",
        timeout=5.0,
        webview_fetcher=fake_webview,
    )
    # Title falls back to <title> from the throttle page.
    assert "error" in article.title.lower() or article.title == "Untitled"


def test_fetch_mp_weixin_swallows_webview_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A throw inside webview_fetcher must not propagate — it's a fallback,
    not a hard dependency."""
    monkeypatch.setattr(
        "wxbot.fetchers.mp_weixin._fetch_via_curl",
        lambda url, *, timeout: (_THROTTLE_HTML, url),
    )

    def boom(url: str) -> tuple[str, str]:
        raise RuntimeError("WS connection dropped")

    article = mp_weixin.fetch_mp_weixin(
        "https://mp.weixin.qq.com/s/abc",
        timeout=5.0,
        webview_fetcher=boom,
    )
    # We still get a ParsedArticle (parsed from the throttle HTML).
    assert article.tag == "wechat-mp"


# ---------------------------------------------------------------- end-to-end


def test_write_article_uses_webview_fallback_to_succeed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end: curl returns throttle HTML, webview returns real HTML,
    write_article should produce a non-skeleton doc with the article body."""
    monkeypatch.setattr(
        "wxbot.fetchers.mp_weixin._fetch_via_curl",
        lambda url, *, timeout: (_THROTTLE_HTML, url),
    )

    def fake_webview(url: str) -> tuple[str, str]:
        return (_REAL_HTML, "https://mp.weixin.qq.com/s/canonical")

    result = write_article(
        "https://mp.weixin.qq.com/s/abc?signature=expired",
        {"group": "Tech", "sender": "Alice", "title": "大模型最新进展"},
        vault_root=tmp_path,
        subfolder="_Message_Bot",
        summarize=False,  # bypass anthropic
        webview_fetcher=fake_webview,
    )
    assert result.status == "no_summary", (
        f"expected non-skeleton write, got status={result.status}"
    )
    text = result.path.read_text(encoding="utf-8")
    assert "大模型最新进展" in text
    assert "原作者: 微信公众号｜机器之心" in text
    # Skeleton-only markers should be absent.
    assert "pending-manual" not in text
    assert "自动抓取未完成" not in text


def test_write_article_skeleton_when_webview_also_throttled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If both curl and WebView return throttle HTML, fall through to the
    pending-manual skeleton — the user can still manually fix it."""
    monkeypatch.setattr(
        "wxbot.fetchers.mp_weixin._fetch_via_curl",
        lambda url, *, timeout: (_THROTTLE_HTML, url),
    )

    def fake_webview(url: str) -> tuple[str, str]:
        return (_THROTTLE_HTML, url)

    result = write_article(
        "https://mp.weixin.qq.com/s/abc?signature=expired",
        {"group": "Tech", "sender": "Alice", "title": "Throttled article"},
        vault_root=tmp_path,
        subfolder="_Message_Bot",
        summarize=False,
        webview_fetcher=fake_webview,
    )
    assert result.status == "error"
    text = result.path.read_text(encoding="utf-8")
    assert "pending-manual" in text


# ---------------------------------------------------------------- bridge


def test_configure_obsidian_forwards_webview_fetcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``configure_obsidian(webview_fetcher=...)`` must end up at
    ``write_article(webview_fetcher=...)`` via ``hermes_bridge.dispatch``."""
    captured: dict[str, object] = {}

    def fake_write_article(url, context, vault_root, subfolder, *, summarize, webview_fetcher=None):  # noqa: ANN001
        captured["url"] = url
        captured["webview_fetcher"] = webview_fetcher

        from wxbot.obsidian_writer import WriteResult
        # Pretend success so dedup gets recorded.
        return WriteResult(
            path=Path(vault_root) / "fake.md",
            status="no_summary",
            title="fake",
            summary=None,
            article=None,
        )

    monkeypatch.setattr(
        "wxbot.obsidian_writer.write_article",
        fake_write_article,
    )

    sentinel_calls: list[str] = []

    def my_webview(url: str) -> tuple[str, str]:
        sentinel_calls.append(url)
        return (_REAL_HTML, url)

    # Re-route the inbox + dedup paths into tmp_path so this test is hermetic.
    monkeypatch.setenv("WXBOT_INBOX_DIR", str(tmp_path / "inbox"))
    # Reset dedup cache so we don't pick up state from other tests.
    from wxbot import dedup
    dedup._reset_for_tests() if hasattr(dedup, "_reset_for_tests") else None

    hermes_bridge.configure_obsidian(
        vault=tmp_path / "vault",
        subfolder="_Message_Bot",
        summarize=False,
        webview_fetcher=my_webview,
    )

    try:
        hermes_bridge.dispatch(
            "https://mp.weixin.qq.com/s/configtest",
            {"group": "G", "sender": "S"},
        )
    finally:
        hermes_bridge.configure_obsidian(vault=None)  # restore

    assert captured.get("url") == "https://mp.weixin.qq.com/s/configtest"
    assert captured.get("webview_fetcher") is my_webview
