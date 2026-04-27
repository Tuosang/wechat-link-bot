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

    Sensitive routing: when any string in ``sensitive_keywords`` is found as a
    substring of the dispatch context (group / sender / message_text / title /
    url), the markdown is written to ``inner_obsidian_vault`` instead of the
    public vault. If ``inner_obsidian_vault`` is None, sensitive matches fall
    back to the public vault with a WARNING log.
    """

    inbox_path: Path = Path("~/Documents/wxbot-inbox").expanduser()
    obsidian_vault: Path | None = None
    obsidian_subfolder: str = "01-收件箱"
    summarize: bool = True
    inner_obsidian_vault: Path | None = None
    inner_obsidian_subfolder: str = "03-AI日报"
    sensitive_keywords: list[str] = field(
        default_factory=lambda: ["HR", "合同", "客户", "内部", "私"]
    )


@dataclass(frozen=True)
class ReplyConfig:
    """Outbound-reply (active send) coordinates and method.

    See ``wxbot.reply`` for what each field drives. Coordinates default to
    Samsung Galaxy Z Flip5 outer-screen guesses and **must** be calibrated
    per device. Method is one of ``"clipboard"``, ``"adbkeyboard"``,
    ``"accessibility"``, or ``"mac_applescript"``. The accessibility path
    bypasses ADB taps entirely and is the only one that works when the
    screen is dim (BAL kills the foreground transition for the other two).
    The mac_applescript path drives WeChat for Mac directly and ignores
    all phone-side fields (coords, gesture_delay_ms).
    """

    method: str = "clipboard"
    input_field_xy: tuple[int, int] = (540, 2100)
    paste_button_offset: tuple[int, int] = (0, -150)
    send_button_xy: tuple[int, int] = (1000, 2100)
    gesture_delay_ms: int = 350


@dataclass(frozen=True)
class AutoReplyConfig:
    """Settings for auto-replying into the originating chat after capture.

    When ``enabled`` is True and the captured chat name (group name for
    group chats, contact name for DMs) matches ``whitelist_chats``,
    wxbot generates a short Opus summary using the prompt template at
    ``prompt_path`` and sends it back to the chat via
    :func:`wxbot.reply.send_to_current_chat` after driving ``open_chat``
    on the APK to focus the originating thread.

    Conservative defaults: disabled, empty whitelist (= no chats). Both
    must be set in ``config.yaml`` to actually fire.
    """

    enabled: bool = False
    whitelist_chats: list[str] = field(default_factory=list)
    prompt_path: Path = Path("prompts/reply_summary.md")
    vault_label: str = "X Lab 知识库"
    delay_after_open_chat_ms: int = 2000
    # Background flush loop: when device wasn't ready at capture time
    # (screen off / locked / BAL killed ChattingMainUI), the reply lands
    # in ~/Documents/wxbot-inbox/auto_reply_queue.jsonl. The loop wakes
    # every flush_interval_s and tries to send the oldest queued item;
    # if the device still isn't ready, it leaves the queue alone and
    # tries again next cycle. 0 disables the loop entirely (queue still
    # accumulates; user must drain it manually).
    flush_interval_s: int = 30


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
    reply: ReplyConfig = field(default_factory=ReplyConfig)
    auto_reply: AutoReplyConfig = field(default_factory=AutoReplyConfig)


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

    inner_vault_raw = hermes_raw.get("inner_obsidian_vault")
    if inner_vault_raw is not None and not isinstance(inner_vault_raw, str):
        raise ValueError("config: 'hermes.inner_obsidian_vault' must be a string or null")
    inner_obsidian_vault = (
        Path(inner_vault_raw).expanduser() if inner_vault_raw else None
    )

    inner_subfolder_raw = hermes_raw.get("inner_obsidian_subfolder", "03-AI日报")
    if not isinstance(inner_subfolder_raw, str):
        raise ValueError("config: 'hermes.inner_obsidian_subfolder' must be a string")
    inner_obsidian_subfolder = inner_subfolder_raw

    sensitive_default = ["HR", "合同", "客户", "内部", "私"]
    sensitive_raw = hermes_raw.get("sensitive_keywords", sensitive_default)
    if sensitive_raw is None:
        sensitive_keywords = list(sensitive_default)
    else:
        if not isinstance(sensitive_raw, list) or not all(
            isinstance(x, str) for x in sensitive_raw
        ):
            raise ValueError("config: 'hermes.sensitive_keywords' must be a list of strings")
        sensitive_keywords = list(sensitive_raw)

    hermes = HermesConfig(
        inbox_path=inbox,
        obsidian_vault=obsidian_vault,
        obsidian_subfolder=obsidian_subfolder,
        summarize=summarize,
        inner_obsidian_vault=inner_obsidian_vault,
        inner_obsidian_subfolder=inner_obsidian_subfolder,
        sensitive_keywords=sensitive_keywords,
    )

    capture_mode = str(raw.get("capture_mode", "filtered")).strip()
    if capture_mode not in ("filtered", "all"):
        raise ValueError(
            f"config: 'capture_mode' must be 'filtered' or 'all', got {capture_mode!r}"
        )

    reply_raw = raw.get("reply", {}) or {}
    if not isinstance(reply_raw, dict):
        raise ValueError("config: 'reply' must be a mapping")
    reply = _parse_reply(reply_raw)

    auto_reply_raw = raw.get("auto_reply", {}) or {}
    if not isinstance(auto_reply_raw, dict):
        raise ValueError("config: 'auto_reply' must be a mapping")
    auto_reply = _parse_auto_reply(auto_reply_raw)

    return Config(
        auth_token=auth_token,
        target_groups=list(target_groups),
        my_names=list(my_names),
        capture_mode=capture_mode,
        server=server,
        vision=vision,
        hermes=hermes,
        reply=reply,
        auto_reply=auto_reply,
    )


def _parse_reply(raw: dict) -> ReplyConfig:
    """Parse the optional ``reply:`` block. Defaults preserved when omitted."""
    method = str(raw.get("method", "clipboard")).strip()
    # "accessibility" is the third method (APK AccessibilityService); it
    # only works inside auto_reply (needs a WsServer + notification key)
    # and is rejected by the CLI ``wxbot reply`` path. See reply.py +
    # docs/REPLY_DESIGN.md.
    # "mac_applescript" drives WeChat for Mac directly and bypasses the
    # phone entirely (see reply_mac.py).
    if method not in ("clipboard", "adbkeyboard", "accessibility", "mac_applescript"):
        raise ValueError(
            "config: 'reply.method' must be 'clipboard', 'adbkeyboard', "
            f"'accessibility', or 'mac_applescript', got {method!r}"
        )

    def _xy(name: str, default: tuple[int, int]) -> tuple[int, int]:
        val = raw.get(name, list(default))
        if not isinstance(val, list) or len(val) != 2:
            raise ValueError(f"config: 'reply.{name}' must be a [x, y] list of two ints")
        try:
            return (int(val[0]), int(val[1]))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"config: 'reply.{name}' contains non-integer values") from exc

    input_field_xy = _xy("input_field_xy", (540, 2100))
    paste_button_offset = _xy("paste_button_offset", (0, -150))
    send_button_xy = _xy("send_button_xy", (1000, 2100))

    delay = raw.get("gesture_delay_ms", 350)
    try:
        delay_int = int(delay)
    except (TypeError, ValueError) as exc:
        raise ValueError("config: 'reply.gesture_delay_ms' must be an integer") from exc
    if delay_int < 0:
        raise ValueError("config: 'reply.gesture_delay_ms' must be >= 0")

    return ReplyConfig(
        method=method,
        input_field_xy=input_field_xy,
        paste_button_offset=paste_button_offset,
        send_button_xy=send_button_xy,
        gesture_delay_ms=delay_int,
    )


def _parse_auto_reply(raw: dict) -> AutoReplyConfig:
    """Parse the optional ``auto_reply:`` block. Defaults preserved when omitted."""
    enabled = bool(raw.get("enabled", False))

    whitelist_raw = raw.get("whitelist_chats", []) or []
    if not isinstance(whitelist_raw, list) or not all(
        isinstance(x, str) for x in whitelist_raw
    ):
        raise ValueError("config: 'auto_reply.whitelist_chats' must be a list of strings")

    prompt_path_raw = raw.get("prompt_path", "prompts/reply_summary.md")
    if not isinstance(prompt_path_raw, str) or not prompt_path_raw.strip():
        raise ValueError("config: 'auto_reply.prompt_path' must be a non-empty string")

    vault_label = str(raw.get("vault_label", "X Lab 知识库")).strip()
    if not vault_label:
        raise ValueError("config: 'auto_reply.vault_label' must be a non-empty string")

    delay = raw.get("delay_after_open_chat_ms", 2000)
    try:
        delay_int = int(delay)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "config: 'auto_reply.delay_after_open_chat_ms' must be an integer"
        ) from exc
    if delay_int < 0:
        raise ValueError("config: 'auto_reply.delay_after_open_chat_ms' must be >= 0")

    flush = raw.get("flush_interval_s", 30)
    try:
        flush_int = int(flush)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "config: 'auto_reply.flush_interval_s' must be an integer"
        ) from exc
    if flush_int < 0:
        raise ValueError("config: 'auto_reply.flush_interval_s' must be >= 0 (0 disables)")

    return AutoReplyConfig(
        enabled=enabled,
        whitelist_chats=list(whitelist_raw),
        prompt_path=Path(prompt_path_raw),
        vault_label=vault_label,
        delay_after_open_chat_ms=delay_int,
        flush_interval_s=flush_int,
    )
