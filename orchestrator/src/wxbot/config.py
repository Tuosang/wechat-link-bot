"""Configuration model and loader."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass(frozen=True)
class ServerConfig:
    """WebSocket server bind address."""

    host: str = "0.0.0.0"
    port: int = 9876


@dataclass(frozen=True)
class VisionConfig:
    """Vision-pipeline tunables (consumed by the vision module)."""

    ocr_lang: list[str] = field(default_factory=lambda: ["ch_sim", "en"])


@dataclass(frozen=True)
class HermesConfig:
    """Downstream-agent bridge configuration.

    The dispatch pipeline always appends a JSONL audit line to ``inbox_path``.
    When ``obsidian_vault`` is set, the orchestrator also fetches the article,
    parses it, optionally summarizes (if ``summarize=True`` and an
    ``ANTHROPIC_API_KEY`` is set in the environment), and writes a structured
    Markdown file under ``<obsidian_vault>/<obsidian_subfolder>/``.
    """

    inbox_path: Path = Path("~/Documents/wxbot-inbox").expanduser()
    obsidian_vault: Path | None = None
    obsidian_subfolder: str = "01-收件箱"
    summarize: bool = True


@dataclass(frozen=True)
class Config:
    """Top-level orchestrator configuration.

    ``capture_mode`` controls the filter strictness:

    * ``"filtered"`` (legacy default): only chats listed in ``target_groups``,
      and only when the message @-mentions one of ``my_names`` (or @全体成员
      etc). The strictest path; least false positives.
    * ``"all"``: capture every message from every chat (including private
      chats), as long as it has substantive content (URL or card link).
      Drops both the group whitelist and the @-mention requirement.
    """

    auth_token: str
    target_groups: list[str]
    my_names: list[str]
    capture_mode: str = "filtered"
    server: ServerConfig = field(default_factory=ServerConfig)
    vision: VisionConfig = field(default_factory=VisionConfig)
    hermes: HermesConfig = field(default_factory=HermesConfig)


def _require(cfg: dict, key: str, ctx: str) -> object:
    if key not in cfg:
        raise ValueError(f"config: missing required key '{ctx}.{key}'" if ctx else f"config: missing required key '{key}'")
    return cfg[key]


def load_config(path: Path) -> Config:
    """Load and validate a YAML config file.

    Raises ``FileNotFoundError`` if the path does not exist and ``ValueError``
    on schema problems (missing required keys, wrong types).
    """
    path = Path(path).expanduser()
    if not path.exists():
        raise FileNotFoundError(f"config file not found: {path}")

    with path.open("r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    if not isinstance(raw, dict):
        raise ValueError(f"config: top-level must be a mapping, got {type(raw).__name__}")

    auth_token = _require(raw, "auth_token", "")
    if not isinstance(auth_token, str) or not auth_token.strip():
        raise ValueError("config: 'auth_token' must be a non-empty string")

    target_groups = raw.get("target_groups", []) or []
    if not isinstance(target_groups, list) or not all(isinstance(x, str) for x in target_groups):
        raise ValueError("config: 'target_groups' must be a list of strings")

    my_names = raw.get("my_names", []) or []
    if not isinstance(my_names, list) or not all(isinstance(x, str) for x in my_names):
        raise ValueError("config: 'my_names' must be a list of strings")

    server_raw = raw.get("server", {}) or {}
    if not isinstance(server_raw, dict):
        raise ValueError("config: 'server' must be a mapping")
    server = ServerConfig(
        host=str(server_raw.get("host", "0.0.0.0")),
        port=int(server_raw.get("port", 9876)),
    )

    vision_raw = raw.get("vision", {}) or {}
    if not isinstance(vision_raw, dict):
        raise ValueError("config: 'vision' must be a mapping")
    ocr_lang = vision_raw.get("ocr_lang", ["ch_sim", "en"]) or ["ch_sim", "en"]
    if not isinstance(ocr_lang, list) or not all(isinstance(x, str) for x in ocr_lang):
        raise ValueError("config: 'vision.ocr_lang' must be a list of strings")
    vision = VisionConfig(ocr_lang=list(ocr_lang))

    hermes_raw = raw.get("hermes", {}) or {}
    if not isinstance(hermes_raw, dict):
        raise ValueError("config: 'hermes' must be a mapping")
    inbox = Path(str(hermes_raw.get("inbox_path", "~/Documents/wxbot-inbox"))).expanduser()
    obsidian_vault_raw = hermes_raw.get("obsidian_vault")
    obsidian_vault = (
        Path(str(obsidian_vault_raw)).expanduser() if obsidian_vault_raw else None
    )
    obsidian_subfolder = str(hermes_raw.get("obsidian_subfolder", "01-收件箱"))
    summarize = bool(hermes_raw.get("summarize", True))
    hermes = HermesConfig(
        inbox_path=inbox,
        obsidian_vault=obsidian_vault,
        obsidian_subfolder=obsidian_subfolder,
        summarize=summarize,
    )

    capture_mode = str(raw.get("capture_mode", "filtered")).strip()
    if capture_mode not in ("filtered", "all"):
        raise ValueError(
            f"config: 'capture_mode' must be 'filtered' or 'all', got {capture_mode!r}"
        )

    return Config(
        auth_token=auth_token,
        target_groups=list(target_groups),
        my_names=list(my_names),
        capture_mode=capture_mode,
        server=server,
        vision=vision,
        hermes=hermes,
    )
