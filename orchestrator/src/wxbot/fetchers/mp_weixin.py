"""mp.weixin.qq.com article fetcher.

Moved out of ``obsidian_writer`` so the router in ``fetchers/__init__.py`` can
dispatch on host. The actual curl call still lives in
``obsidian_writer._fetch_via_curl`` because:

* it's needed by other fetchers too (douyin / xhs may want it for HTML pages)
* the ``shell=True`` curl invocation has subtle Python-3.14 reasons we don't
  want to fork (see the comment in that function)

This file owns: WeChat-specific selectors (``h1#activity-name``,
``a#js_name``, ``div#js_content``) and the partial-body / error-page
heuristics. Everything else delegates.

Also owns the **APK-WebView fallback**: when curl returns the mp.weixin
error/throttle page (~30 KB shell loading ``error-legacy.js``), we ask the
APK to render the URL in a real Android WebView and parse that HTML
instead. Real WebView execution carries cookies + runs the JS challenge
mp.weixin gates non-browser clients on, so the second attempt usually
returns the full article. See ``apk/.../svc/WebViewFetcher.kt``.
"""

from __future__ import annotations

from typing import Callable

import structlog
from bs4 import BeautifulSoup, Tag

from ..obsidian_writer import (
    ParsedArticle,
    _fetch_via_curl,
    _looks_like_mpweixin_error,
)

log = structlog.get_logger(__name__)

# Below this size, an mp.weixin response is suspect — full articles are
# typically 200 KB+ HTML. The error/challenge page is ~32 KB. We use 50 KB
# as a generous threshold so even a short article triggers the WebView
# fallback (worst case: redundant successful fetch, never a regression).
_MPWX_SUSPECT_BYTES = 50_000

# Body-text floor used to detect the "100 KB legitimate-looking shell with
# empty #js_content" failure mode mp.weixin started returning in 2026 —
# the HTML is large enough to slip past the size check but the article
# body is gated behind a JS challenge that curl can't run. A real
# article body is several thousand characters minimum.
_MPWX_MIN_BODY_CHARS = 200


def is_mp_weixin_url(url: str) -> bool:
    return "mp.weixin.qq.com" in url


def fetch_mp_weixin(
    url: str,
    *,
    timeout: float,
    webview_fetcher: Callable[[str], "tuple[str, str] | None"] | None = None,
) -> ParsedArticle:
    """Fetch + parse a WeChat public-account article.

    When ``webview_fetcher`` is provided and either the curl response looks
    throttle-shaped *or* the parsed body is suspiciously short, retry
    through the APK-side WebView before returning.
    """
    html_text, final_url = _fetch_via_curl(url, timeout=timeout)

    if webview_fetcher is not None:
        reason = _webview_fallback_reason(html_text)
        if reason is not None:
            log.info(
                "fetch_mp_weixin.webview_fallback_attempted",
                bytes=len(html_text),
                reason=reason,
                url=url,
            )
            try:
                webview_result = webview_fetcher(url)
            except Exception as exc:  # noqa: BLE001 — never let fallback break us
                log.warning("fetch_mp_weixin.webview_fetcher_raised", error=str(exc))
                webview_result = None
            if webview_result is not None:
                wv_html, wv_final_url = webview_result
                wv_reason = _webview_fallback_reason(wv_html or "")
                if wv_html and wv_reason is None:
                    log.info(
                        "fetch_mp_weixin.webview_fallback_succeeded",
                        bytes=len(wv_html),
                        final_url=wv_final_url,
                    )
                    html_text = wv_html
                    final_url = wv_final_url or final_url
                else:
                    log.warning(
                        "fetch_mp_weixin.webview_fallback_still_thin",
                        bytes=len(wv_html or ""),
                        reason=wv_reason,
                    )
            else:
                log.warning("fetch_mp_weixin.webview_fallback_returned_none")

    soup = BeautifulSoup(html_text, "lxml")

    title = (
        _text_of(soup.select_one("h1#activity-name"))
        or _meta_content(soup, "og:title")
        or _text_of(soup.select_one("title"))
        or "Untitled"
    )
    account = (
        _text_of(soup.select_one("a#js_name"))
        or _meta_content(soup, "og:site_name")
        or _text_of(soup.select_one(".rich_media_meta_link"))
    )
    description = _meta_content(soup, "description") or _meta_content(soup, "og:description")

    body_text = _extract_body_text(soup) or html_text[:5000]

    return ParsedArticle(
        title=title.strip(),
        account=account.strip() if account else None,
        description=description.strip() if description else None,
        body_text=body_text,
        canonical_url=final_url or url,
        source_label="微信公众号",
        tag="wechat-mp",
    )


def _extract_body_text(soup: BeautifulSoup) -> str:
    """Pull the article body from a parsed mp.weixin doc.

    Returns "" when no body container is present or when the container is
    empty (mp.weixin's JS-gated shell). Distinct from the curl-stage check
    because the gated shell can be large enough to pass the size threshold.
    """
    body_el = (
        soup.select_one("div#js_content")
        or soup.select_one("article")
        or soup.select_one("main")
        or soup.select_one(".rich_media_content")
    )
    if body_el is None:
        return ""
    return body_el.get_text("\n", strip=True)


def _webview_fallback_reason(html_text: str) -> str | None:
    """If a curl-stage HTML payload should trigger the APK-WebView retry,
    return a short reason string; otherwise return ``None``.

    Three signals, any one is sufficient:
      * empty / missing payload
      * 32 KB error shell (loads ``error-legacy.js``)
      * body container empty or shorter than ``_MPWX_MIN_BODY_CHARS``
        (the JS-gated shell — large HTML, no article)
      * total HTML smaller than ``_MPWX_SUSPECT_BYTES`` (truncated stream)
    """
    if not html_text:
        return "empty_response"
    if _looks_like_mpweixin_error(html_text):
        return "error_shell"
    if len(html_text) < _MPWX_SUSPECT_BYTES:
        return "small_response"

    body_text = _extract_body_text(BeautifulSoup(html_text, "lxml"))
    if len(body_text) < _MPWX_MIN_BODY_CHARS:
        return "empty_body"
    return None


def _should_use_webview_fallback(html_text: str) -> bool:
    """Backwards-compatible wrapper around :func:`_webview_fallback_reason`."""
    return _webview_fallback_reason(html_text) is not None


def _text_of(el: Tag | None) -> str | None:
    return el.get_text(strip=True) if el is not None else None


def _meta_content(soup: BeautifulSoup, key: str) -> str | None:
    el = soup.select_one(f'meta[property="{key}"]') or soup.select_one(f'meta[name="{key}"]')
    if el is None:
        return None
    val = el.get("content")
    return val.strip() if isinstance(val, str) and val.strip() else None
