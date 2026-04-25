"""抖音 (Douyin) fetcher.

Strategy:

1. ``v.douyin.com`` short links 302 to ``www.iesdouyin.com/share/video/<id>/``
   (or sometimes to a webcast page for live rooms — we ignore those).
2. The share page embeds a ``<script id="RENDER_DATA">…</script>`` whose
   contents are URL-encoded JSON. Decode + parse → grab description / title /
   author nickname.
3. For www.douyin.com the same data is occasionally inlined as
   ``window._ROUTER_DATA = {...}`` — we try that as a fallback.

Limitations:

* Some pages block non-browser UAs and serve a near-empty splash page. We
  surface that in the body so the user sees what happened.
* No comment / play-count enrichment — just the post body. Future TODO
  could shell out to playwright if Douyin tightens further.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import unquote, urlparse

import requests

from ..obsidian_writer import ParsedArticle

_DOUYIN_HOSTS = {
    "v.douyin.com",
    "www.douyin.com",
    "douyin.com",
    "iesdouyin.com",
    "www.iesdouyin.com",
}

# Mobile Safari UA — Douyin's share page works for it without a login wall.
_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1"
)


def is_douyin_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in _DOUYIN_HOSTS


def _resolve_short_link(url: str, *, timeout: float) -> tuple[str, str]:
    """Follow redirects, return (final_url, html_text)."""
    resp = requests.get(
        url,
        headers={"User-Agent": _UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
        allow_redirects=True,
        timeout=timeout,
    )
    return resp.url, resp.text


_RENDER_DATA_RE = re.compile(
    r'<script[^>]*id="RENDER_DATA"[^>]*>(?P<payload>[^<]+)</script>'
)
_ROUTER_DATA_RE = re.compile(
    r"window\._ROUTER_DATA\s*=\s*(?P<payload>\{.*?\})\s*;\s*</script>", re.S
)


def _extract_render_data(html: str) -> Any:
    m = _RENDER_DATA_RE.search(html)
    if m:
        try:
            return json.loads(unquote(m.group("payload")))
        except (json.JSONDecodeError, ValueError):
            pass
    m = _ROUTER_DATA_RE.search(html)
    if m:
        try:
            return json.loads(m.group("payload"))
        except (json.JSONDecodeError, ValueError):
            pass
    return None


def _walk_for_keys(node: Any, wanted: set[str]) -> dict[str, Any]:
    """Depth-first walk; collect first non-empty value for each key in ``wanted``."""
    found: dict[str, Any] = {}
    stack: list[Any] = [node]
    while stack and not all(k in found for k in wanted):
        cur = stack.pop()
        if isinstance(cur, dict):
            for k, v in cur.items():
                if k in wanted and k not in found and isinstance(v, (str, int, float)) and str(v).strip():
                    found[k] = v
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(cur, list):
            stack.extend(cur)
    return found


def fetch_douyin(url: str, *, timeout: float) -> ParsedArticle:
    """Resolve + parse a Douyin share URL."""
    canonical = url
    html_text = ""
    try:
        canonical, html_text = _resolve_short_link(url, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        return ParsedArticle(
            title="抖音视频",
            account=None,
            description=None,
            body_text=f"(failed to resolve Douyin short link: {exc})",
            canonical_url=url,
            source_label="抖音",
            tag="douyin",
        )

    data = _extract_render_data(html_text)
    title = "抖音视频"
    nickname: str | None = None
    desc: str | None = None

    if data is not None:
        # Common keys across the various Douyin page shapes.
        keys = _walk_for_keys(data, {"desc", "nickname", "aweme_title", "title", "share_title"})
        # Title: prefer aweme_title, then desc (truncated), then share_title.
        if "aweme_title" in keys:
            title = str(keys["aweme_title"]).strip() or title
        elif "title" in keys:
            title = str(keys["title"]).strip() or title
        elif "desc" in keys:
            t = str(keys["desc"]).strip()
            title = (t[:60] + "…") if len(t) > 60 else (t or title)
        elif "share_title" in keys:
            title = str(keys["share_title"]).strip() or title
        nickname = str(keys.get("nickname", "")).strip() or None
        desc = str(keys.get("desc", "")).strip() or None

    body_text = desc or "(could not extract Douyin post body — RENDER_DATA missing or schema changed)"

    return ParsedArticle(
        title=title,
        account=nickname,
        description=desc,
        body_text=body_text,
        canonical_url=canonical or url,
        source_label="抖音",
        tag="douyin",
    )
