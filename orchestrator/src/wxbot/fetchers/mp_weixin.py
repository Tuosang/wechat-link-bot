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

import logging
from typing import Callable

from bs4 import BeautifulSoup, Tag

from ..obsidian_writer import (
    ParsedArticle,
    _fetch_via_curl,
    _looks_like_mpweixin_error,
)

logger = logging.getLogger(__name__)

# Below this size, an mp.weixin response is suspect — full articles are
# typically 200 KB+ HTML. The error/challenge page is ~32 KB. We use 50 KB
# as a generous threshold so even a short article triggers the WebView
# fallback (worst case: redundant successful fetch, never a regression).
_MPWX_SUSPECT_BYTES = 50_000


def is_mp_weixin_url(url: str) -> bool:
    return "mp.weixin.qq.com" in url


def fetch_mp_weixin(
    url: str,
    *,
    timeout: float,
    webview_fetcher: Callable[[str], "tuple[str, str] | None"] | None = None,
) -> ParsedArticle:
    """Fetch + parse a WeChat public-account article.

    When ``webview_fetcher`` is provided and the curl response looks like
    the throttle / error page (or is suspiciously small), retry through the
    APK-side WebView before parsing.
    """
    html_text, final_url = _fetch_via_curl(url, timeout=timeout)

    if webview_fetcher is not None and _should_use_webview_fallback(html_text):
        logger.info(
            "fetch_mp_weixin: curl response looks throttled "
            "(bytes=%d, error_page=%s); trying APK WebView fallback",
            len(html_text),
            _looks_like_mpweixin_error(html_text),
        )
        try:
            webview_result = webview_fetcher(url)
        except Exception:  # noqa: BLE001 — never let the fallback break us
            logger.exception("fetch_mp_weixin: webview_fetcher raised; using curl response")
            webview_result = None
        if webview_result is not None:
            wv_html, wv_final_url = webview_result
            if wv_html and not _should_use_webview_fallback(wv_html):
                logger.info(
                    "fetch_mp_weixin: WebView fallback succeeded "
                    "(bytes=%d, final_url=%s)",
                    len(wv_html),
                    wv_final_url,
                )
                html_text = wv_html
                final_url = wv_final_url or final_url
            else:
                logger.warning(
                    "fetch_mp_weixin: WebView fallback also returned "
                    "throttle-shaped HTML (bytes=%d); falling through to skeleton",
                    len(wv_html or ""),
                )
        else:
            logger.warning("fetch_mp_weixin: WebView fallback returned None")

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

    body_el = (
        soup.select_one("div#js_content")
        or soup.select_one("article")
        or soup.select_one("main")
        or soup.select_one(".rich_media_content")
    )
    body_text = body_el.get_text("\n", strip=True) if body_el else html_text[:5000]

    return ParsedArticle(
        title=title.strip(),
        account=account.strip() if account else None,
        description=description.strip() if description else None,
        body_text=body_text,
        canonical_url=final_url or url,
        source_label="微信公众号",
        tag="wechat-mp",
    )


def _should_use_webview_fallback(html_text: str) -> bool:
    """Return True iff a fresh curl response is throttle-shaped enough to
    warrant the APK-WebView retry.

    Two signals, either is sufficient:
      * ``_looks_like_mpweixin_error`` — the canonical 32 KB error shell
        loading ``error-legacy.js``.
      * Short body (< ~50 KB) — partial responses we've seen when mp.weixin
        cuts the connection mid-stream still parse but lack the article body.
    """
    if not html_text:
        return True
    if _looks_like_mpweixin_error(html_text):
        return True
    if len(html_text) < _MPWX_SUSPECT_BYTES:
        return True
    return False


def _text_of(el: Tag | None) -> str | None:
    return el.get_text(strip=True) if el is not None else None


def _meta_content(soup: BeautifulSoup, key: str) -> str | None:
    el = soup.select_one(f'meta[property="{key}"]') or soup.select_one(f'meta[name="{key}"]')
    if el is None:
        return None
    val = el.get("content")
    return val.strip() if isinstance(val, str) and val.strip() else None
