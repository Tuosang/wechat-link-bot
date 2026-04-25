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
"""

from __future__ import annotations

from bs4 import BeautifulSoup, Tag

from ..obsidian_writer import ParsedArticle, _fetch_via_curl


def is_mp_weixin_url(url: str) -> bool:
    return "mp.weixin.qq.com" in url


def fetch_mp_weixin(url: str, *, timeout: float) -> ParsedArticle:
    """Fetch + parse a WeChat public-account article."""
    html_text, final_url = _fetch_via_curl(url, timeout=timeout)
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


def _text_of(el: Tag | None) -> str | None:
    return el.get_text(strip=True) if el is not None else None


def _meta_content(soup: BeautifulSoup, key: str) -> str | None:
    el = soup.select_one(f'meta[property="{key}"]') or soup.select_one(f'meta[name="{key}"]')
    if el is None:
        return None
    val = el.get("content")
    return val.strip() if isinstance(val, str) and val.strip() else None
