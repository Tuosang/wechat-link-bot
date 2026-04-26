"""Tests for per-source article fetchers.

Each per-site fetcher is exercised with a mocked network layer:

* YouTube: stub ``urlopen`` (oembed) + stub ``YouTubeTranscriptApi``.
* Douyin / Xiaohongshu: stub ``requests.get`` to return canned HTML.

The router test confirms host-based dispatch picks the right fetcher.
"""

from __future__ import annotations

import io
import json
from urllib.parse import unquote

import pytest

from wxbot import fetchers
from wxbot.fetchers import douyin, mp_weixin, xhs, youtube


# ---------------------------------------------------------------- YouTube


class _FakeUrlopenResponse:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> "_FakeUrlopenResponse":
        return self

    def __exit__(self, *exc) -> None:  # noqa: ANN001
        return None


class _FakeTranscriptList:
    def __init__(self, snippets: list[dict]) -> None:
        self._snippets = snippets

    def find_transcript(self, langs):  # noqa: ANN001
        return self  # pretend we found a 'zh-CN' track

    def find_generated_transcript(self, langs):  # noqa: ANN001
        return self

    def fetch(self):
        return self._snippets

    @property
    def language_code(self) -> str:
        return "zh-CN"

    def __iter__(self):
        yield self


class _FakeTranscriptApi:
    snippets: list[dict] = [
        {"text": "大家好今天聊聊", "start": 0.0, "duration": 2.5},
        {"text": "AI 编程的未来", "start": 2.5, "duration": 3.0},
    ]

    @classmethod
    def list_transcripts(cls, video_id: str):
        return _FakeTranscriptList(cls.snippets)


def test_youtube_fetcher_oembed_and_transcript(monkeypatch: pytest.MonkeyPatch) -> None:
    oembed_payload = json.dumps(
        {"title": "AI Coding Future", "author_name": "Acme Channel"}
    ).encode("utf-8")
    monkeypatch.setattr(
        youtube,
        "urlopen",
        lambda req, timeout: _FakeUrlopenResponse(oembed_payload),
    )
    # Stub out the transcript module by injecting it into sys.modules.
    import sys
    import types

    fake_mod = types.ModuleType("youtube_transcript_api")
    fake_mod.YouTubeTranscriptApi = _FakeTranscriptApi  # type: ignore[attr-defined]

    class _NoTranscriptFound(Exception):
        pass

    class _TranscriptsDisabled(Exception):
        pass

    fake_mod.NoTranscriptFound = _NoTranscriptFound  # type: ignore[attr-defined]
    fake_mod.TranscriptsDisabled = _TranscriptsDisabled  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "youtube_transcript_api", fake_mod)

    article = youtube.fetch_youtube(
        "https://www.youtube.com/watch?v=abcdefghijk", timeout=5.0
    )
    assert article.title == "AI Coding Future"
    assert article.account == "Acme Channel"
    assert article.tag == "youtube"
    assert article.source_label == "YouTube 频道"
    assert "[00:00]" in article.body_text
    assert "AI 编程的未来" in article.body_text


def test_youtube_fetcher_handles_missing_transcript(monkeypatch: pytest.MonkeyPatch) -> None:
    oembed_payload = json.dumps(
        {"title": "Cat Video", "author_name": "CatTube"}
    ).encode("utf-8")
    monkeypatch.setattr(
        youtube,
        "urlopen",
        lambda req, timeout: _FakeUrlopenResponse(oembed_payload),
    )
    # Block import of youtube_transcript_api to simulate "not installed".
    import sys

    monkeypatch.setitem(sys.modules, "youtube_transcript_api", None)

    article = youtube.fetch_youtube("https://youtu.be/abcdefghijk", timeout=5.0)
    assert article.title == "Cat Video"
    # Honest failure surfaced in body — not silent empty
    assert "no transcript available" in article.body_text


def test_youtube_video_id_extraction() -> None:
    assert youtube._extract_video_id("https://www.youtube.com/watch?v=abcdefghijk") == "abcdefghijk"
    assert youtube._extract_video_id("https://youtu.be/abcdefghijk?si=foo") == "abcdefghijk"
    assert youtube._extract_video_id("https://www.youtube.com/shorts/zyxwvutsrqp") == "zyxwvutsrqp"
    assert youtube._extract_video_id("https://www.youtube.com/embed/qponmlkjihg") == "qponmlkjihg"
    assert youtube._extract_video_id("https://example.com/foo") is None


# ---------------------------------------------------------------- Douyin


class _FakeRequestsResponse:
    def __init__(self, url: str, text: str) -> None:
        self.url = url
        self.text = text


_DOUYIN_HTML_OK = """
<html><body>
<script id="RENDER_DATA" type="application/json">%7B%22aweme%22%3A%7B%22aweme_detail%22%3A%7B%22desc%22%3A%22%E4%BB%8A%E5%A4%A9%E5%AD%A6%E4%BC%9A%E4%BA%86%E6%96%B0%E7%9A%84AI%E5%B7%A5%E5%85%B7%22%2C%22aweme_title%22%3A%22AI%20%E5%B7%A5%E5%85%B7%E5%88%86%E4%BA%AB%22%2C%22author%22%3A%7B%22nickname%22%3A%22%E5%B0%8F%E6%9D%8E%E8%80%81%E5%B8%88%22%7D%7D%7D%7D</script>
</body></html>
"""


def test_douyin_render_data_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, str] = {}

    def fake_get(url, headers=None, allow_redirects=True, timeout=None):  # noqa: ANN001
        captured["url"] = url
        return _FakeRequestsResponse(
            url="https://www.iesdouyin.com/share/video/12345/", text=_DOUYIN_HTML_OK
        )

    monkeypatch.setattr(douyin.requests, "get", fake_get)
    article = douyin.fetch_douyin("https://v.douyin.com/abc/", timeout=5.0)
    assert article.tag == "douyin"
    assert article.source_label == "抖音"
    assert article.account == "小李老师"
    assert article.title == "AI 工具分享"
    assert "学会了新的AI工具" in article.body_text


def test_douyin_handles_missing_render_data(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        douyin.requests,
        "get",
        lambda *a, **kw: _FakeRequestsResponse(
            url="https://www.iesdouyin.com/x", text="<html>nope</html>"
        ),
    )
    article = douyin.fetch_douyin("https://v.douyin.com/zzz/", timeout=5.0)
    assert article.tag == "douyin"
    assert "could not extract" in article.body_text.lower() or "render_data" in article.body_text.lower()


# ---------------------------------------------------------------- Xiaohongshu


_XHS_HTML_OK = """
<html><body>
<script>
window.__INITIAL_STATE__ = {"note":{"noteData":{"title":"周末徒步攻略","desc":"周末和朋友去爬山，路线分享","user":{"nickname":"户外小王"}}}};
</script>
</body></html>
"""


def test_xhs_initial_state_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        xhs.requests,
        "get",
        lambda *a, **kw: _FakeRequestsResponse(
            url="https://www.xiaohongshu.com/explore/abc", text=_XHS_HTML_OK
        ),
    )
    article = xhs.fetch_xhs("https://xhslink.com/abc", timeout=5.0)
    assert article.tag == "xiaohongshu"
    assert article.source_label == "小红书"
    assert article.title == "周末徒步攻略"
    assert article.account == "户外小王"
    assert "爬山" in article.body_text


def test_xhs_handles_missing_initial_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        xhs.requests,
        "get",
        lambda *a, **kw: _FakeRequestsResponse(
            url="https://www.xiaohongshu.com/explore/x", text="<html>blocked</html>"
        ),
    )
    article = xhs.fetch_xhs("https://xhslink.com/x", timeout=5.0)
    assert article.tag == "xiaohongshu"
    assert "could not extract" in article.body_text.lower() or "__initial_state__" in article.body_text.lower()


# ---------------------------------------------------------------- Router


def test_router_dispatches_by_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """The router picks the right fetcher based on URL host alone."""
    calls: list[str] = []

    def stub(name: str):
        def fn(url, *, timeout, **_kwargs):  # noqa: ANN001
            # ``**_kwargs`` swallows webview_fetcher (only mp_weixin uses it
            # in production; the router forwards regardless of fetcher).
            calls.append(name)
            from wxbot.obsidian_writer import ParsedArticle

            return ParsedArticle(
                title=name, account=None, description=None,
                body_text="ok", canonical_url=url,
                source_label=name, tag=name,
            )
        return fn

    monkeypatch.setattr(fetchers, "fetch_mp_weixin", stub("mp"))
    monkeypatch.setattr(fetchers, "fetch_youtube", stub("yt"))
    monkeypatch.setattr(fetchers, "fetch_douyin", stub("dy"))
    monkeypatch.setattr(fetchers, "fetch_xhs", stub("xhs"))

    fetchers.fetch_for_url("https://mp.weixin.qq.com/s/abc", timeout=1.0)
    fetchers.fetch_for_url("https://www.youtube.com/watch?v=abcdefghijk", timeout=1.0)
    fetchers.fetch_for_url("https://youtu.be/abcdefghijk", timeout=1.0)
    fetchers.fetch_for_url("https://v.douyin.com/abc/", timeout=1.0)
    fetchers.fetch_for_url("https://www.xiaohongshu.com/explore/123", timeout=1.0)
    fetchers.fetch_for_url("https://xhslink.com/abc", timeout=1.0)

    assert calls == ["mp", "yt", "yt", "dy", "xhs", "xhs"]

    # Unknown host returns None → caller falls back to generic parser.
    assert fetchers.fetch_for_url("https://example.com/post", timeout=1.0) is None


def test_mp_weixin_unchanged_behavior(monkeypatch: pytest.MonkeyPatch) -> None:
    """Smoke: mp_weixin fetcher still parses h1#activity-name + a#js_name."""
    html = (
        '<html><body>'
        '<h1 id="activity-name"> 大模型最新进展 </h1>'
        '<a id="js_name">机器之心</a>'
        '<div id="js_content"><p>本文介绍了……</p></div>'
        "</body></html>"
    )
    monkeypatch.setattr(
        "wxbot.fetchers.mp_weixin._fetch_via_curl",
        lambda url, *, timeout: (html, url),
    )
    article = mp_weixin.fetch_mp_weixin("https://mp.weixin.qq.com/s/abc", timeout=5.0)
    assert article.title == "大模型最新进展"
    assert article.account == "机器之心"
    assert "本文介绍了" in article.body_text
    assert article.tag == "wechat-mp"
    assert article.source_label == "微信公众号"
