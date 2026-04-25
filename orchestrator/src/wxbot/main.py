"""CLI entry point.

Loads config, spins up the WebSocket server, and wires the decision engine
to a trigger handler that:

  * Dispatches plain-text URLs straight to ``hermes_bridge.dispatch``.
  * For card-style messages, drives the APK to open the chat (``open_chat``
    request), then runs the OCR + Sogou pipeline to recover the article URL
    and dispatches that.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click
import structlog

if TYPE_CHECKING:
    from .vision import CardDetector, OcrEngine

from . import __version__
from .adb import AdbDriver
from .config import Config, load_config
from .decision import DecisionEngine, TriggerEvent
from .hermes_bridge import configure_obsidian, dispatch as hermes_dispatch
from .ws_server import WsServer

# Heavy ML imports (cv2, numpy, easyocr) are deferred until the orchestrator
# actually needs them — see _async_main. This keeps `wxbot --help` and the
# WS-only smoke test path runnable without `uv sync`'ing the full stack.


def _configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        format="%(message)s",
        stream=sys.stderr,
        level=level,
    )
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=False),
            structlog.dev.ConsoleRenderer(colors=sys.stderr.isatty()),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )


log = structlog.get_logger("wxbot.main")


def _make_trigger_handler(
    server: WsServer,
    adb: AdbDriver,
    ocr: "OcrEngine | None",
    card_detector: "CardDetector | None",
):
    """Build the real trigger handler closing over runtime dependencies.

    ``ocr`` and ``card_detector`` may be ``None`` when the heavy ML stack
    isn't installed. In that case card-style messages are skipped with a
    warning; plain-URL messages still flow through.
    """

    async def _handle(event: TriggerEvent) -> None:
        log.info(
            "trigger.fired",
            group=event.group_name,
            sender=event.sender,
            urls=event.urls,
            has_card_hint=event.has_card_hint,
            message=event.message_text[:200],
        )

        ctx = {
            "group": event.group_name,
            "sender": event.sender,
            "at_target_name": event.at_target_name,
            "message_text": event.message_text,
        }

        # Path 1: plain-text URLs in notification — direct dispatch, no
        # phone interaction needed.
        if event.urls:
            for url in event.urls:
                try:
                    hermes_dispatch(url, ctx)
                except Exception as exc:  # noqa: BLE001
                    log.error("hermes.dispatch_failed", url=url, error=str(exc))
            return

        # Path 2: card-style message.
        if not event.has_card_hint:
            log.debug("trigger.no_url_no_card", message=event.message_text[:100])
            return

        # Path 2a: notification text already contains the article title
        # ([链接] <title>) — Sogou-search by title, no screenshot/OCR needed.
        if event.card_title:
            log.info("trigger.card_via_title", title=event.card_title)
            from .vision.sogou import search_article, SogouBlocked
            loop = asyncio.get_running_loop()
            try:
                resolved = await loop.run_in_executor(
                    None, search_article, event.card_title, None
                )
            except SogouBlocked as exc:
                log.warning("trigger.sogou_blocked", error=str(exc))
                resolved = None
            except Exception as exc:  # noqa: BLE001
                log.warning("trigger.sogou_error", error=str(exc))
                resolved = None
            if resolved:
                try:
                    hermes_dispatch(resolved, {**ctx, "title": event.card_title})
                except Exception as exc:  # noqa: BLE001
                    log.error("hermes.dispatch_failed", url=resolved, error=str(exc))
                return
            log.warning(
                "trigger.card_title_unresolved",
                title=event.card_title,
                hint="Sogou returned no match; falling through to vision path",
            )

        # Path 2b: no title in notification (or Sogou couldn't resolve) — try
        # the screenshot + OCR fallback. Requires vision deps.
        if ocr is None or card_detector is None:
            log.warning(
                "trigger.card_skipped_no_vision",
                message="card-style message detected without resolvable title; "
                "vision deps not installed (run `uv sync` to enable)",
            )
            return

        # Defer the heavy import — only loaded the first time a card is hit.
        from .card_pipeline import resolve_card

        # Pull the notification key out of the raw envelope to drive open_chat.
        raw_data = event.raw_event.get("data", {}) if isinstance(event.raw_event, dict) else {}
        notification_key = raw_data.get("key")
        if not notification_key:
            log.warning("trigger.no_key_for_open_chat", group=event.group_name)
            return

        try:
            await server.send_request("open_chat", {"key": notification_key})
        except Exception as exc:  # noqa: BLE001
            log.warning("open_chat.failed", error=str(exc))
            return

        resolution = await resolve_card(adb, ocr, card_detector)
        log.info(
            "card.resolution",
            url=resolution.url,
            title=resolution.title,
            source=resolution.source,
            reason=resolution.reason,
        )

        if resolution.url:
            try:
                hermes_dispatch(
                    resolution.url,
                    {**ctx, "title": resolution.title, "source": resolution.source},
                )
            except Exception as exc:  # noqa: BLE001
                log.error("hermes.dispatch_failed", url=resolution.url, error=str(exc))

    return _handle


async def _async_main(config: Config) -> None:
    server = WsServer(
        host=config.server.host,
        port=config.server.port,
        auth_token=config.auth_token,
    )
    engine = DecisionEngine(
        target_groups=config.target_groups,
        my_names=config.my_names,
        capture_mode=config.capture_mode,
    )

    # Wire the Obsidian writer (no-op if vault is unset in config).
    configure_obsidian(
        vault=config.hermes.obsidian_vault,
        subfolder=config.hermes.obsidian_subfolder,
        summarize=config.hermes.summarize,
        inner_vault=config.hermes.inner_obsidian_vault,
        inner_subfolder=config.hermes.inner_obsidian_subfolder,
        sensitive_keywords=config.hermes.sensitive_keywords,
    )

    adb = AdbDriver()

    # Try to instantiate vision components, but degrade gracefully if cv2/easyocr
    # aren't installed yet. Plain-URL trigger path still works either way.
    ocr: "OcrEngine | None" = None
    card_detector: "CardDetector | None" = None
    try:
        from .vision import CardDetector, OcrEngine

        ocr = OcrEngine(languages=config.vision.ocr_lang)
        card_detector = CardDetector()
        log.info("vision.loaded")
    except ImportError as exc:
        log.warning(
            "vision.unavailable",
            reason=str(exc),
            hint="run `uv sync` in orchestrator/ to install opencv/easyocr",
        )

    engine.set_trigger_handler(_make_trigger_handler(server, adb, ocr, card_detector))

    async def _on_event(event: dict[str, Any]) -> None:
        await engine.on_event(event)

    server.set_event_handler(_on_event)
    await server.start()

    log.info(
        "wxbot.ready",
        version=__version__,
        host=config.server.host,
        port=config.server.port,
        capture_mode=config.capture_mode,
        target_groups=config.target_groups if config.capture_mode == "filtered" else "(ignored in 'all' mode)",
        my_names=config.my_names,
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _request_stop(sig_name: str) -> None:
        log.info("wxbot.signal", signal=sig_name)
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_stop, sig.name)
        except NotImplementedError:
            # Signal handlers aren't supported on this platform (Windows);
            # fall back to KeyboardInterrupt only.
            pass

    serve_task = asyncio.create_task(server.serve_forever(), name="ws-serve")
    stop_task = asyncio.create_task(stop_event.wait(), name="stop-wait")

    done, pending = await asyncio.wait(
        {serve_task, stop_task},
        return_when=asyncio.FIRST_COMPLETED,
    )

    for task in pending:
        task.cancel()
    await server.stop()

    # Surface any error from the serve task.
    for task in done:
        if task is serve_task:
            exc = task.exception()
            if exc:
                raise exc


@click.group(
    invoke_without_command=True,
    context_settings={"help_option_names": ["-h", "--help"]},
)
@click.option(
    "--config",
    "config_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=Path("./config.yaml"),
    show_default=True,
    help="Path to YAML config file.",
)
@click.option("-v", "--verbose", is_flag=True, help="Enable debug logging.")
@click.version_option(__version__, prog_name="wxbot")
@click.pass_context
def cli(ctx: click.Context, config_path: Path, verbose: bool) -> None:
    """wxbot Mac orchestrator.

    With no subcommand, runs the orchestrator (preserves the historical
    `python -m wxbot --config X` invocation used by run_orchestrator.sh).
    """
    _configure_logging(verbose)
    ctx.ensure_object(dict)
    ctx.obj["config_path"] = config_path
    ctx.obj["verbose"] = verbose

    if ctx.invoked_subcommand is not None:
        return

    try:
        config = load_config(config_path)
    except FileNotFoundError as exc:
        click.echo(f"error: {exc}", err=True)
        click.echo("hint: copy config.example.yaml to config.yaml and edit it.", err=True)
        sys.exit(2)
    except ValueError as exc:
        click.echo(f"error: {exc}", err=True)
        sys.exit(2)

    try:
        asyncio.run(_async_main(config))
    except KeyboardInterrupt:
        pass


@cli.command("refresh")
@click.argument(
    "doc_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
)
@click.option(
    "--no-summarize",
    is_flag=True,
    help="Skip the Opus summarization step (just re-fetch and re-render).",
)
@click.option(
    "--timeout",
    type=float,
    default=120.0,
    show_default=True,
    help="curl fetch timeout in seconds.",
)
def refresh_cmd(doc_path: Path, no_summarize: bool, timeout: float) -> None:
    """Re-fetch + re-summarize an existing capture doc using its source URL.

    Reads the `source:` field from frontmatter, runs the same fetch/summary
    pipeline as a fresh capture, and overwrites the doc — preserving
    `created`, `captured_at`, and the user's `## 我的笔记` content.

    Typical use: wxbot wrote a `status: pending-manual` skeleton because
    mp.weixin's anti-scrape blocked the auto URL. Manually paste a fresh
    canonical permalink into `source:` and run this to populate the summary.
    """
    from .obsidian_writer import refresh_article

    click.echo(f"refreshing: {doc_path}")
    try:
        result = refresh_article(
            doc_path.expanduser().resolve(),
            summarize=not no_summarize,
            timeout=timeout,
        )
    except (ValueError, RuntimeError) as exc:
        click.echo(f"error: {exc}", err=True)
        sys.exit(1)
    except Exception as exc:  # noqa: BLE001
        click.echo(f"error: {type(exc).__name__}: {exc}", err=True)
        sys.exit(1)

    click.echo(f"  title:  {result.title}")
    click.echo(f"  status: {result.status}")
    if result.summary:
        click.echo(f"  summary: {len(result.summary)} chars")
    else:
        click.echo("  summary: (none — set --no-summarize or check ANTHROPIC_AUTH_TOKEN)")
    click.echo(f"wrote {result.path}")


@cli.command("reply")
@click.option("--text", required=True, help="Text to send. Use quotes if it contains spaces.")
@click.option(
    "--method",
    type=click.Choice(["clipboard", "adbkeyboard"]),
    default=None,
    help="Override config.reply.method. 'clipboard' uses pbcopy + ADB paste; "
    "'adbkeyboard' uses the ADBKeyBoard IME broadcast (full Unicode).",
)
@click.option(
    "--device",
    "device_serial",
    default=None,
    help="ADB device serial (only needed when multiple devices are attached).",
)
@click.pass_context
def reply_cmd(
    ctx: click.Context,
    text: str,
    method: str | None,
    device_serial: str | None,
) -> None:
    """Send TEXT to whichever WeChat chat is currently open on the phone.

    THIS DOES NOT NAVIGATE TO A CHAT. The user is responsible for opening
    the right chat first. See docs/REPLY_SETUP.md for setup and limits.
    """
    from .reply import ReplyCoords, send_to_current_chat

    config_path: Path = ctx.obj["config_path"]
    try:
        config = load_config(config_path)
    except FileNotFoundError as exc:
        click.echo(f"error: {exc}", err=True)
        sys.exit(2)
    except ValueError as exc:
        click.echo(f"error: {exc}", err=True)
        sys.exit(2)

    coords = ReplyCoords(
        input_field_xy=config.reply.input_field_xy,
        paste_button_offset=config.reply.paste_button_offset,
        send_button_xy=config.reply.send_button_xy,
        gesture_delay_ms=config.reply.gesture_delay_ms,
    )
    chosen_method = method or config.reply.method

    click.echo(
        f"reply: method={chosen_method} chars={len(text)} "
        f"input_xy={coords.input_field_xy} send_xy={coords.send_button_xy}"
    )
    try:
        asyncio.run(
            send_to_current_chat(
                text,
                method=chosen_method,
                coords=coords,
                device_serial=device_serial,
            )
        )
    except ValueError as exc:
        click.echo(f"error: {exc}", err=True)
        sys.exit(1)
    except Exception as exc:  # noqa: BLE001
        click.echo(f"error: {type(exc).__name__}: {exc}", err=True)
        sys.exit(1)
    click.echo("reply: done (verify on the phone — wxbot cannot read send confirmation)")


if __name__ == "__main__":
    cli()
