"""Recover an ``mp.weixin.qq.com`` URL from an article title via Sogou.

Sogou's WeChat search (``weixin.sogou.com``) is the only public, no-auth
way to look up a 公众号 article by title. Hitting it from a script is
adversarial — Sogou *aggressively* rate-limits and serves CAPTCHAs to
clients that look like bots.

Caveats / production hardening notes (intentionally not implemented in
this MVP):

  * **Anti-spider risk.** A few requests in quick succession from the
    same IP commonly triggers a CAPTCHA page (``/antispider/``) or a
    raw 403. Plan to add per-host backoff, request jitter, and ideally
    a proxy pool.
  * **Caching.** Always cache successful (title -> URL) lookups; the
    same article can be queried multiple times across notification
    delivery, retries, and reruns.
  * **Cookies / sessions.** Some Sogou flows want a SUV cookie. We
    don't bother for the MVP, but a real client should keep a session.
  * **HTML drift.** Sogou changes the result-page markup periodically.
    We try to be permissive but treat parser misses as "no result".
"""

from __future__ import annotations

import logging
import re
import urllib.parse
from typing import Final

import requests
from bs4 import BeautifulSoup

# Sogou's /link?url=... endpoint no longer issues an HTTP redirect to
# mp.weixin.qq.com; it returns a tiny HTML page whose <script> body builds
# the destination URL by concatenating string chunks ("split-URL" anti-bot
# trick). We reassemble it client-side.
_JS_URL_CHUNK_RE: Final = re.compile(r"url\s*\+=\s*'([^']*)'")

logger = logging.getLogger(__name__)

_SEARCH_URL: Final = "https://weixin.sogou.com/weixin"

# A normal desktop Chrome UA. Sogou treats stripped-down python-requests
# UAs as bots more eagerly.
_DEFAULT_UA: Final = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

_BLOCK_MARKERS: Final = (
    "antispider",
    "/antispider/",
    "请输入验证码",
    "用户您好",  # CAPTCHA gate friendly message
)


class SogouBlocked(Exception):
    """Raised when Sogou refuses the request.

    Indicates a CAPTCHA / 403 / empty-result situation distinct from
    "search ran fine, the article just isn't there". Callers should
    typically back off and retry later (or surface the failure).
    """


def _build_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": _DEFAULT_UA,
            "Accept": (
                "text/html,application/xhtml+xml,application/xml;q=0.9,"
                "image/avif,image/webp,*/*;q=0.8"
            ),
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": "https://weixin.sogou.com/",
        }
    )
    return session


def _looks_blocked(text: str, status: int) -> bool:
    if status == 403:
        return True
    lowered = text.lower()
    return any(marker.lower() in lowered for marker in _BLOCK_MARKERS)


def _pick_first_result(
    html: str, source_hint: str | None
) -> str | None:
    """Return the first Sogou redirect URL on the results page."""
    soup = BeautifulSoup(html, "lxml")

    # Result list is normally inside <ul class="news-list"> with <li>s
    # each containing one <a target="_blank" href="/link?url=...">.
    candidates: list[tuple[str, str]] = []  # (anchor_text, redirect_url)
    for anchor in soup.select("a[href]"):
        href = anchor.get("href", "")
        if not isinstance(href, str):
            continue
        # Sogou's redirect links are sometimes absolute, sometimes
        # protocol-relative, sometimes path-relative.
        if href.startswith("/link?url="):
            href = "https://weixin.sogou.com" + href
        elif href.startswith("//weixin.sogou.com/link?url="):
            href = "https:" + href
        elif not href.startswith("https://weixin.sogou.com/link?url="):
            continue
        text = anchor.get_text(" ", strip=True)
        candidates.append((text, href))

    if not candidates:
        return None

    if source_hint:
        hint = source_hint.strip()
        if hint:
            # Prefer a result whose surrounding markup mentions the
            # source 公众号. We cheat: search the whole anchor text and
            # an outer scope (the parent block, if any).
            for anchor in soup.select("a[href]"):
                href = anchor.get("href", "")
                if not isinstance(href, str):
                    continue
                if "/link?url=" not in href:
                    continue
                if href.startswith("/link?url="):
                    href = "https://weixin.sogou.com" + href
                elif href.startswith("//weixin.sogou.com/link?url="):
                    href = "https:" + href
                scope = anchor.find_parent(["li", "div"]) or anchor
                if hint in scope.get_text(" ", strip=True):
                    return href

    return candidates[0][1]


def search_article(
    title: str,
    source_hint: str | None = None,
    timeout: float = 10.0,
) -> str | None:
    """Look up an article title on Sogou and return its ``mp.weixin.qq.com`` URL.

    Args:
        title: Article title, exactly as OCR'd from the card. Leading
            and trailing whitespace is stripped automatically.
        source_hint: Optional 公众号 name (the ``[XXX]`` source label
            at the bottom of the card). When provided, Sogou results
            whose surrounding text mentions this name are preferred.
        timeout: Per-request timeout in seconds, applied to both the
            search request and the redirect resolution.

    Returns:
        The final ``https://mp.weixin.qq.com/...`` URL of the first
        matching result, or ``None`` if Sogou returned no usable result
        (e.g. genuinely no match, or the redirect didn't end on
        ``mp.weixin.qq.com``).

    Raises:
        SogouBlocked: Sogou served a CAPTCHA gate, a 403, or an
            otherwise unparseable response that strongly suggests
            anti-bot interception.
        requests.RequestException: For network-level failures (DNS,
            connection reset, timeout). Callers may treat this the same
            as :class:`SogouBlocked` for retry purposes.
    """
    cleaned = title.strip()
    if not cleaned:
        return None

    params = {"type": "2", "query": cleaned}
    url = f"{_SEARCH_URL}?{urllib.parse.urlencode(params, quote_via=urllib.parse.quote)}"

    session = _build_session()
    logger.debug("sogou: GET %s", url)
    response = session.get(url, timeout=timeout, allow_redirects=True)

    if _looks_blocked(response.text, response.status_code):
        raise SogouBlocked(
            f"Sogou returned anti-spider response (status={response.status_code}, "
            f"final_url={response.url!r})"
        )
    if response.status_code != 200:
        raise SogouBlocked(
            f"Sogou returned unexpected status {response.status_code} for {url!r}"
        )

    redirect_url = _pick_first_result(response.text, source_hint)
    if redirect_url is None:
        logger.info("sogou: no result link found for title=%r", cleaned)
        return None

    logger.debug("sogou: following redirect %s", redirect_url)
    try:
        resolved = session.get(redirect_url, timeout=timeout, allow_redirects=True)
    except requests.RequestException as exc:
        # The redirect endpoint is the second place CAPTCHAs hit. Treat
        # network failures here as a soft signal of blocking.
        raise SogouBlocked(f"Sogou redirect resolution failed: {exc}") from exc

    if _looks_blocked(resolved.text, resolved.status_code):
        raise SogouBlocked(
            f"Sogou redirect served anti-spider page (status={resolved.status_code})"
        )

    final_url = resolved.url or ""
    if "mp.weixin.qq.com" in final_url:
        return final_url

    # Sogou's anti-bot path: the redirect endpoint serves a tiny HTML page
    # whose <script> body concatenates URL chunks via `url += '...'` and then
    # `window.location.replace(url)`. Reassemble it ourselves.
    js_built = _extract_url_from_js(resolved.text)
    if js_built and "mp.weixin.qq.com" in js_built:
        return js_built

    logger.info(
        "sogou: redirect did not land on mp.weixin.qq.com (got %r); "
        "JS-rebuild also failed (yielded %r)",
        final_url,
        js_built,
    )
    return None


def _extract_url_from_js(html: str) -> str | None:
    """Reassemble the destination URL from Sogou's split-URL anti-bot script.

    Sogou's redirect HTML looks like::

        var url = '';
        url += 'https://mp.';
        url += 'weixin.qq.c';
        url += 'om/s?src=11';
        ...
        window.location.replace(url)

    We concatenate every ``url += '...'`` chunk, in order. Returns ``None`` if
    no chunks are found or the result is not a usable HTTP URL.
    """
    chunks = _JS_URL_CHUNK_RE.findall(html or "")
    if not chunks:
        return None
    built = "".join(chunks).strip()
    if not built.startswith("http"):
        return None
    return built
