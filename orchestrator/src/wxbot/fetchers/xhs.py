"""小红书 (Xiaohongshu) fetcher.

Strategy:

1. ``xhslink.com`` short links 302 to ``www.xiaohongshu.com/explore/<id>``
   (or ``/discovery/item/<id>`` on older shares). Follow with ``requests``.
2. The note page inlines ``window.__INITIAL_STATE__ = {...}`` which carries
   ``noteData.title`` / ``noteData.desc`` / ``user.nickname``. Extract via
   regex + ``json.loads``.

Limitations:

* Xiaohongshu aggressively blocks non-mobile UAs; we use an iPhone Safari
  UA which works for unauthenticated note views as of 2026-04.
* Some notes are gated behind a login (especially older ones). When
  ``__INITIAL_STATE__`` is missing or empty, we surface the failure mode
  instead of silently producing an empty body.
* Future TODO: playwright fallback for login-gated notes — out of scope.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlparse

import requests

from ..obsidian_writer import ParsedArticle

_XHS_HOSTS = {
    "xhslink.com",
    "www.xhslink.com",
    "xiaohongshu.com",
    "www.xiaohongshu.com",
    "xhs.cn",
    "www.xhs.cn",
}

_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1"
)

_INITIAL_STATE_RE = re.compile(
    r"window\.__INITIAL_STATE__\s*=\s*(?P<payload>\{.*?\})\s*(?:;|</script>)", re.S
)


def is_xhs_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in _XHS_HOSTS


def _resolve(url: str, *, timeout: float) -> tuple[str, str]:
    resp = requests.get(
        url,
        headers={"User-Agent": _UA, "Accept-Language": "zh-CN,zh;q=0.9"},
        allow_redirects=True,
        timeout=timeout,
    )
    return resp.url, resp.text


def _extract_initial_state(html: str) -> Any:
    m = _INITIAL_STATE_RE.search(html)
    if not m:
        return None
    raw = m.group("payload")
    # Xiaohongshu sometimes uses `undefined` literals which json.loads rejects.
    # Cheap normalization: replace bare `undefined` with `null`.
    raw = re.sub(r":\s*undefined\b", ": null", raw)
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None


def _walk_for_keys(node: Any, wanted: set[str]) -> dict[str, Any]:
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


def fetch_xhs(url: str, *, timeout: float) -> ParsedArticle:
    canonical = url
    html_text = ""
    try:
        canonical, html_text = _resolve(url, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        return ParsedArticle(
            title="小红书笔记",
            account=None,
            description=None,
            body_text=f"(failed to resolve Xiaohongshu link: {exc})",
            canonical_url=url,
            source_label="小红书",
            tag="xiaohongshu",
        )

    data = _extract_initial_state(html_text)
    title = "小红书笔记"
    nickname: str | None = None
    desc: str | None = None

    if data is not None:
        keys = _walk_for_keys(data, {"title", "desc", "nickname", "user_nickname"})
        if "title" in keys:
            title = str(keys["title"]).strip() or title
        elif "desc" in keys:
            t = str(keys["desc"]).strip()
            title = (t[:60] + "…") if len(t) > 60 else (t or title)
        nickname = (
            str(keys.get("nickname", "")).strip()
            or str(keys.get("user_nickname", "")).strip()
            or None
        )
        desc = str(keys.get("desc", "")).strip() or None

    body_text = desc or (
        "(could not extract Xiaohongshu note body — __INITIAL_STATE__ missing "
        "or login-gated. Try opening the link in a browser to confirm.)"
    )

    return ParsedArticle(
        title=title,
        account=nickname,
        description=desc,
        body_text=body_text,
        canonical_url=canonical or url,
        source_label="小红书",
        tag="xiaohongshu",
    )
