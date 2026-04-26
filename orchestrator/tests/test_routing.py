"""Tests for sensitive-keyword vault routing in hermes_bridge.dispatch."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

import pytest

from wxbot import hermes_bridge
from wxbot.hermes_bridge import configure_obsidian, dispatch


# ----------------------------------------------------------------- spy plumbing


@dataclass
class _FakeWriteResult:
    path: Path
    status: str = "ok"
    title: str = "fake"
    summary: str | None = None


class _WriteSpy:
    """Records each write_article(...) call so the test can assert vault routing."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(
        self,
        url: str,
        context: dict,
        vault_root: Path,
        subfolder: str = "01-收件箱",
        *,
        summarize: bool = True,
        timeout: float = 120.0,
        webview_fetcher=None,
    ) -> _FakeWriteResult:
        self.calls.append(
            {
                "url": url,
                "context": context,
                "vault_root": Path(vault_root),
                "subfolder": subfolder,
                "summarize": summarize,
            }
        )
        return _FakeWriteResult(path=Path(vault_root) / subfolder / "fake.md")


# ----------------------------------------------------------------- fixtures


@pytest.fixture
def vaults(tmp_path: Path) -> tuple[Path, Path]:
    public = tmp_path / "X_Lab_Library"
    inner = tmp_path / "Inner-Library"
    public.mkdir()
    inner.mkdir()
    return public, inner


@pytest.fixture
def inbox_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "inbox"
    d.mkdir()
    monkeypatch.setenv("WXBOT_INBOX_DIR", str(d))
    return d


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> _WriteSpy:
    """Patch wxbot.obsidian_writer.write_article with a recording spy.

    hermes_bridge.dispatch does ``from .obsidian_writer import write_article``
    each call (local import), so patching the module attribute is enough.
    """
    s = _WriteSpy()
    # Ensure the module is importable; patch its attribute.
    import wxbot.obsidian_writer as ow

    monkeypatch.setattr(ow, "write_article", s)
    return s


@pytest.fixture(autouse=True)
def _reset_obsidian_config():
    """Make sure each test starts with a clean module-level config."""
    yield
    # Tear down: disable so a subsequent test that doesn't configure won't
    # accidentally pick up residue.
    hermes_bridge._OBSIDIAN_CONFIG = None


# ----------------------------------------------------------------- tests

URL = "https://mp.weixin.qq.com/s/abc123"


def test_normal_message_routes_to_public_vault(
    vaults: tuple[Path, Path], inbox_dir: Path, spy: _WriteSpy
) -> None:
    public, inner = vaults
    configure_obsidian(
        vault=public,
        subfolder="_Message_Bot",
        summarize=False,
        inner_vault=inner,
        inner_subfolder="03-AI日报",
        sensitive_keywords=["HR", "合同", "客户", "内部", "私"],
    )

    dispatch(
        URL,
        {
            "group": "Bro，AI is coming",
            "sender": "Alice",
            "message_text": "this is a normal article",
            "title": "Some Tech Article",
        },
    )

    assert len(spy.calls) == 1
    assert spy.calls[0]["vault_root"] == public
    assert spy.calls[0]["subfolder"] == "_Message_Bot"


def test_message_text_with_HR_routes_to_inner(
    vaults: tuple[Path, Path], inbox_dir: Path, spy: _WriteSpy
) -> None:
    public, inner = vaults
    configure_obsidian(
        vault=public,
        subfolder="_Message_Bot",
        summarize=False,
        inner_vault=inner,
        inner_subfolder="03-AI日报",
        sensitive_keywords=["HR", "合同", "客户", "内部", "私"],
    )

    dispatch(
        URL,
        {
            "group": "Random Group",
            "sender": "Bob",
            "message_text": "新的 HR policy 来了",
            "title": "policy update",
        },
    )

    assert len(spy.calls) == 1
    assert spy.calls[0]["vault_root"] == inner
    assert spy.calls[0]["subfolder"] == "03-AI日报"


def test_group_with_客户_routes_to_inner(
    vaults: tuple[Path, Path], inbox_dir: Path, spy: _WriteSpy
) -> None:
    public, inner = vaults
    configure_obsidian(
        vault=public,
        subfolder="_Message_Bot",
        summarize=False,
        inner_vault=inner,
        inner_subfolder="03-AI日报",
        sensitive_keywords=["HR", "合同", "客户", "内部", "私"],
    )

    dispatch(
        URL,
        {
            "group": "客户对接群",
            "sender": "Charlie",
            "message_text": "hello",
            "title": "weekly sync",
        },
    )

    assert len(spy.calls) == 1
    assert spy.calls[0]["vault_root"] == inner


def test_title_with_合同_routes_to_inner(
    vaults: tuple[Path, Path], inbox_dir: Path, spy: _WriteSpy
) -> None:
    public, inner = vaults
    configure_obsidian(
        vault=public,
        subfolder="_Message_Bot",
        summarize=False,
        inner_vault=inner,
        inner_subfolder="03-AI日报",
        sensitive_keywords=["HR", "合同", "客户", "内部", "私"],
    )

    dispatch(
        URL,
        {
            "group": "Public Channel",
            "sender": "Dave",
            "message_text": "share this",
            "title": "2026 合同模板分析",
        },
    )

    assert len(spy.calls) == 1
    assert spy.calls[0]["vault_root"] == inner


def test_match_without_inner_vault_falls_back_with_warning(
    vaults: tuple[Path, Path],
    inbox_dir: Path,
    spy: _WriteSpy,
    caplog: pytest.LogCaptureFixture,
) -> None:
    public, _ = vaults
    configure_obsidian(
        vault=public,
        subfolder="_Message_Bot",
        summarize=False,
        inner_vault=None,
        inner_subfolder="03-AI日报",
        sensitive_keywords=["HR", "合同", "客户", "内部", "私"],
    )

    with caplog.at_level(logging.WARNING, logger="wxbot.hermes_bridge"):
        dispatch(
            URL,
            {
                "group": "Some Group",
                "sender": "Eve",
                "message_text": "HR notice",
                "title": "",
            },
        )

    assert len(spy.calls) == 1
    assert spy.calls[0]["vault_root"] == public
    assert any(
        "sensitive_no_inner_vault" in rec.message and "HR" in rec.message
        for rec in caplog.records
    ), f"expected fallback warning; got: {[r.message for r in caplog.records]}"
