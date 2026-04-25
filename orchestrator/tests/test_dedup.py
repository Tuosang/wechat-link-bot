"""Tests for wxbot.dedup — cross-day URL dedup for Obsidian writes."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from wxbot.dedup import recently_captured, record_capture


@pytest.fixture(autouse=True)
def _hermetic_inbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point WXBOT_INBOX_DIR at a tmp dir so each test is isolated."""
    monkeypatch.setenv("WXBOT_INBOX_DIR", str(tmp_path))
    return tmp_path


def test_no_file_no_hit(_hermetic_inbox: Path) -> None:
    """Missing dedup.jsonl => no match, no error."""
    assert recently_captured("https://mp.weixin.qq.com/s/abc") is None


def test_record_then_hit_within_window(_hermetic_inbox: Path) -> None:
    url = "https://mp.weixin.qq.com/s/Token123?chksm=aaa"
    path = Path("/tmp/foo.md")
    base = datetime(2026, 4, 26, 12, 0, 0, tzinfo=timezone.utc)
    record_capture(url, path, ts=base)

    # 1h later: should hit.
    later = base + timedelta(hours=1)
    hit = recently_captured(url, now=later)
    assert hit == path


def test_outside_window_misses(_hermetic_inbox: Path) -> None:
    url = "https://mp.weixin.qq.com/s/Token123?chksm=aaa"
    base = datetime(2026, 4, 26, 12, 0, 0, tzinfo=timezone.utc)
    record_capture(url, Path("/tmp/foo.md"), ts=base)

    # 25h later: outside the default 24h window.
    later = base + timedelta(hours=25)
    assert recently_captured(url, now=later) is None


def test_mp_weixin_same_token_different_query_hits(_hermetic_inbox: Path) -> None:
    """Two mp.weixin URLs with same /s/<token> but different query => same key."""
    url1 = "https://mp.weixin.qq.com/s/AbCdEfGh?chksm=signature1&__biz=foo"
    url2 = "https://mp.weixin.qq.com/s/AbCdEfGh?chksm=signature2&from=groupmessage"
    base = datetime(2026, 4, 26, 12, 0, 0, tzinfo=timezone.utc)
    record_capture(url1, Path("/tmp/article.md"), ts=base)

    later = base + timedelta(hours=2)
    hit = recently_captured(url2, now=later)
    assert hit == Path("/tmp/article.md")


def test_mp_weixin_different_tokens_miss(_hermetic_inbox: Path) -> None:
    url1 = "https://mp.weixin.qq.com/s/TokenAAA"
    url2 = "https://mp.weixin.qq.com/s/TokenBBB"
    base = datetime(2026, 4, 26, 12, 0, 0, tzinfo=timezone.utc)
    record_capture(url1, Path("/tmp/a.md"), ts=base)

    later = base + timedelta(hours=1)
    assert recently_captured(url2, now=later) is None


def test_generic_url_full_match(_hermetic_inbox: Path) -> None:
    """Non-mp.weixin URL: identity comparison after stripping fragment."""
    url_with_frag = "https://example.com/article?id=42#section-3"
    url_no_frag = "https://example.com/article?id=42"
    different = "https://example.com/article?id=99"
    base = datetime(2026, 4, 26, 12, 0, 0, tzinfo=timezone.utc)

    record_capture(url_with_frag, Path("/tmp/g.md"), ts=base)
    later = base + timedelta(hours=1)

    # Fragment ignored => same URL hits.
    assert recently_captured(url_no_frag, now=later) == Path("/tmp/g.md")
    # Different query => miss.
    assert recently_captured(different, now=later) is None


def test_corrupt_line_skipped(_hermetic_inbox: Path) -> None:
    """A half-written JSON line shouldn't blow up the dedup check."""
    dedup_path = _hermetic_inbox / "dedup.jsonl"
    dedup_path.parent.mkdir(parents=True, exist_ok=True)
    base = datetime(2026, 4, 26, 12, 0, 0, tzinfo=timezone.utc)

    # Write: a good record, a corrupt line, another good record.
    good_old = (
        '{"url_key": "mp.weixin:OLD", "ts": "'
        + base.isoformat()
        + '", "path": "/tmp/old.md"}\n'
    )
    corrupt = '{"url_key": "mp.weixin:BROKEN", "ts": "no-end\n'
    good_new = (
        '{"url_key": "mp.weixin:NEW", "ts": "'
        + (base + timedelta(minutes=10)).isoformat()
        + '", "path": "/tmp/new.md"}\n'
    )
    dedup_path.write_text(good_old + corrupt + good_new, encoding="utf-8")

    later = base + timedelta(hours=1)
    # The good "NEW" record is still findable.
    assert recently_captured(
        "https://mp.weixin.qq.com/s/NEW", now=later
    ) == Path("/tmp/new.md")
    # And so is the older one.
    assert recently_captured(
        "https://mp.weixin.qq.com/s/OLD", now=later
    ) == Path("/tmp/old.md")


def test_multiple_records_same_key_returns_most_recent(_hermetic_inbox: Path) -> None:
    """If a URL was captured twice (rare), the most recent within window wins."""
    url = "https://mp.weixin.qq.com/s/Same"
    base = datetime(2026, 4, 26, 12, 0, 0, tzinfo=timezone.utc)
    record_capture(url, Path("/tmp/old.md"), ts=base)
    record_capture(url, Path("/tmp/newer.md"), ts=base + timedelta(hours=2))

    later = base + timedelta(hours=3)
    assert recently_captured(url, now=later) == Path("/tmp/newer.md")


def test_recent_match_outside_window_returns_none(_hermetic_inbox: Path) -> None:
    """Most recent match for a key is outside window => no hit (don't keep walking)."""
    url = "https://mp.weixin.qq.com/s/X"
    base = datetime(2026, 4, 26, 12, 0, 0, tzinfo=timezone.utc)
    record_capture(url, Path("/tmp/x.md"), ts=base)

    # 30h later: outside the 24h window. Should miss.
    assert recently_captured(url, now=base + timedelta(hours=30)) is None


def test_inbox_dir_override_isolates_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WXBOT_INBOX_DIR controls where dedup.jsonl lands."""
    monkeypatch.setenv("WXBOT_INBOX_DIR", str(tmp_path))
    record_capture(
        "https://mp.weixin.qq.com/s/IsoCheck",
        Path("/tmp/iso.md"),
        ts=datetime(2026, 4, 26, tzinfo=timezone.utc),
    )
    assert (tmp_path / "dedup.jsonl").exists()
