"""Per-source article fetchers.

The router :func:`fetch_for_url` inspects the URL host and dispatches to the
appropriate per-site fetcher. Each fetcher returns a
:class:`wxbot.obsidian_writer.ParsedArticle`-compatible dataclass; if the URL
isn't supported here, ``fetch_for_url`` returns ``None`` and the caller falls
back to its generic ``article``/``main`` extractor.

Currently supported:

* **mp.weixin.qq.com** — moved out of obsidian_writer, same behaviour as before
  (curl + WeChat UA + ``shell=True`` — see ``obsidian_writer._fetch_via_curl``).
* **YouTube** — title via oembed, transcript via ``youtube_transcript_api``.
* **抖音 (Douyin)** — short-link follow + ``RENDER_DATA`` JSON extraction.
* **小红书 (Xiaohongshu)** — short-link follow + ``__INITIAL_STATE__`` extraction.

The routing is intentionally cheap (host substring) so importing the package
is side-effect-free and never hits the network.
"""

from __future__ import annotations

from urllib.parse import urlparse

from .douyin import fetch_douyin, is_douyin_url
from .mp_weixin import fetch_mp_weixin, is_mp_weixin_url
from .xhs import fetch_xhs, is_xhs_url
from .youtube import fetch_youtube, is_youtube_url


def fetch_for_url(url: str, *, timeout: float, webview_fetcher=None):
    """Route ``url`` to the right per-site fetcher.

    Returns a :class:`ParsedArticle` on success, or ``None`` when no fetcher
    claims the URL (caller falls back to the generic path).

    ``webview_fetcher`` is the optional APK-WebView fallback used by the
    mp.weixin fetcher when its curl response looks like a throttle / error
    page. Other fetchers ignore it.
    """
    if is_mp_weixin_url(url):
        return fetch_mp_weixin(url, timeout=timeout, webview_fetcher=webview_fetcher)
    if is_youtube_url(url):
        return fetch_youtube(url, timeout=timeout)
    if is_douyin_url(url):
        return fetch_douyin(url, timeout=timeout)
    if is_xhs_url(url):
        return fetch_xhs(url, timeout=timeout)
    return None


def host_of(url: str) -> str:
    """Return the lowercased hostname for ``url`` (or empty string on parse failure)."""
    try:
        return (urlparse(url).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return ""


__all__ = [
    "fetch_for_url",
    "host_of",
    "is_mp_weixin_url",
    "is_youtube_url",
    "is_douyin_url",
    "is_xhs_url",
]
