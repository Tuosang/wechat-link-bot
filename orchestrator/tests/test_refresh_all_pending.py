"""Tests for the `wxbot refresh-all-pending` CLI subcommand."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from wxbot.main import cli
from wxbot.obsidian_writer import WriteResult


_PENDING_FRONTMATTER = """---
tags:
  - clipping
  - wechat-mp
  - pending-manual
source: https://mp.weixin.qq.com/s?src=11&xxx
created: 2026-04-25
updated: 2026-04-25
群聊或个人: 【群聊】Bro，AI is coming
分享人: Kevin Yan
captured_at: 2026-04-25T23:24:55+08:00
captured_via: wxbot
status: pending-manual
---

# Test article

Body placeholder.
"""

_OK_FRONTMATTER = """---
tags:
  - clipping
status: read
source: https://mp.weixin.qq.com/s/foo
---

# Already done
"""


def _make_vault(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    day = vault / "_Message_Bot" / "26-04-25"
    day.mkdir(parents=True)
    (day / "pending-a.md").write_text(_PENDING_FRONTMATTER, encoding="utf-8")
    (day / "pending-b.md").write_text(_PENDING_FRONTMATTER, encoding="utf-8")
    (day / "ok.md").write_text(_OK_FRONTMATTER, encoding="utf-8")
    return vault


def test_finds_pending_docs_dry_run(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path)
    runner = CliRunner()
    result = runner.invoke(cli, ["refresh-all-pending", str(vault), "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "found 2 pending-manual doc" in result.output
    assert "pending-a.md" in result.output
    assert "pending-b.md" in result.output
    assert "ok.md" not in result.output  # status: read should be skipped


def test_no_candidates_exits_cleanly(tmp_path: Path) -> None:
    vault = tmp_path / "empty-vault"
    vault.mkdir()
    runner = CliRunner()
    result = runner.invoke(cli, ["refresh-all-pending", str(vault)])
    assert result.exit_code == 0, result.output
    assert "no pending-manual docs" in result.output


def test_refreshes_each_candidate_and_reports_summary(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path)
    runner = CliRunner()

    def fake_refresh(path, *, summarize, timeout):  # noqa: ARG001
        return WriteResult(
            path=Path(path),
            status="ok",
            title="refreshed",
            summary="dummy" * 20,
        )

    with patch("wxbot.obsidian_writer.refresh_article", side_effect=fake_refresh):
        result = runner.invoke(cli, ["refresh-all-pending", str(vault)])

    assert result.exit_code == 0, result.output
    assert "summary: 2 ok" in result.output
    assert "0 still throttled" in result.output


def test_throttled_docs_are_segregated_in_report(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path)
    runner = CliRunner()

    def fake_refresh(path, *, summarize, timeout):  # noqa: ARG001
        raise RuntimeError("fetch returned only framework HTML")

    with patch("wxbot.obsidian_writer.refresh_article", side_effect=fake_refresh):
        result = runner.invoke(cli, ["refresh-all-pending", str(vault)])

    assert result.exit_code == 0, result.output
    assert "0 ok" in result.output
    assert "2 still throttled" in result.output
    assert "still pending-manual" in result.output


def test_other_errors_are_isolated(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path)
    runner = CliRunner()

    def fake_refresh(path, *, summarize, timeout):  # noqa: ARG001
        raise ValueError("malformed frontmatter")

    with patch("wxbot.obsidian_writer.refresh_article", side_effect=fake_refresh):
        result = runner.invoke(cli, ["refresh-all-pending", str(vault)])

    assert result.exit_code == 0, result.output
    assert "2 errored" in result.output
    assert "malformed frontmatter" in result.output


def test_missing_vault_errors_out(tmp_path: Path) -> None:
    """A non-existent path should fail at click validation before anything runs."""
    runner = CliRunner()
    result = runner.invoke(
        cli, ["refresh-all-pending", str(tmp_path / "nope")]
    )
    # click rejects nonexistent dirs with exit code 2.
    assert result.exit_code == 2
