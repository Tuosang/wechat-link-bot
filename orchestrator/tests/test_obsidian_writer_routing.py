"""Verify obsidian_writer renders correct frontmatter for non-mp.weixin sources.

We patch :func:`wxbot.fetchers.fetch_for_url` to return a fixed ParsedArticle
for a YouTube URL, then drive ``write_article`` end-to-end (no network, no
Anthropic call) and assert the rendered Markdown contains the per-source
``原作者: YouTube 频道｜...`` prefix and the ``youtube`` frontmatter tag.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from wxbot.obsidian_writer import ParsedArticle, write_article


def test_youtube_url_renders_with_youtube_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ParsedArticle(
        title="AI Future Talk",
        account="Acme Channel",
        description="A short talk",
        body_text="(transcript)\n[00:00] hello\n[00:05] world",
        canonical_url="https://www.youtube.com/watch?v=abcdefghijk",
        source_label="YouTube 频道",
        tag="youtube",
    )
    monkeypatch.setattr(
        "wxbot.fetchers.fetch_for_url",
        lambda url, *, timeout, webview_fetcher=None: fake,
    )

    result = write_article(
        "https://www.youtube.com/watch?v=abcdefghijk",
        {"group": "Tech Group", "sender": "Alice"},
        vault_root=tmp_path,
        subfolder="_Message_Bot",
        summarize=False,
    )
    text = result.path.read_text(encoding="utf-8")
    assert "原作者: YouTube 频道｜Acme Channel" in text
    assert "  - youtube" in text  # frontmatter list item
    assert "  - wechat-mp" not in text  # must not leak the default wechat tag
    assert "AI Future Talk" in text


def test_douyin_url_renders_with_douyin_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ParsedArticle(
        title="AI 工具分享",
        account="小李老师",
        description="抖音 desc",
        body_text="今天学会了新的AI工具，分享一下…",
        canonical_url="https://www.iesdouyin.com/share/video/123/",
        source_label="抖音",
        tag="douyin",
    )
    monkeypatch.setattr(
        "wxbot.fetchers.fetch_for_url",
        lambda url, *, timeout, webview_fetcher=None: fake,
    )

    result = write_article(
        "https://v.douyin.com/abc/",
        {"group": "Bro，AI is coming", "sender": "Bob"},
        vault_root=tmp_path,
        subfolder="_Message_Bot",
        summarize=False,
    )
    text = result.path.read_text(encoding="utf-8")
    assert "原作者: 抖音｜小李老师" in text
    assert "  - douyin" in text


def test_mp_weixin_default_labels_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ParsedArticle constructed without explicit source_label/tag still
    renders with the legacy '微信公众号' / 'wechat-mp' values."""
    fake = ParsedArticle(
        title="一篇旧式 mp 文章",
        account="某公众号",
        description=None,
        body_text="正文" * 200,  # avoid partial-body trip
        canonical_url="https://mp.weixin.qq.com/s/abc",
    )
    monkeypatch.setattr(
        "wxbot.fetchers.fetch_for_url",
        lambda url, *, timeout, webview_fetcher=None: fake,
    )
    result = write_article(
        "https://mp.weixin.qq.com/s/abc",
        {"group": "Test", "sender": "Alice"},
        vault_root=tmp_path,
        subfolder="_Message_Bot",
        summarize=False,
    )
    text = result.path.read_text(encoding="utf-8")
    assert "原作者: 微信公众号｜某公众号" in text
    assert "  - wechat-mp" in text
