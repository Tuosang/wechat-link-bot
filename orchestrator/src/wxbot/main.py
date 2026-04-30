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
    auto_reply_cfg=None,
    reply_cfg=None,
    config_dir: Path | None = None,
):
    """Build the real trigger handler closing over runtime dependencies.

    ``ocr`` and ``card_detector`` may be ``None`` when the heavy ML stack
    isn't installed. In that case card-style messages are skipped with a
    warning; plain-URL messages still flow through.

    ``auto_reply_cfg`` / ``reply_cfg`` / ``config_dir`` are passed when the
    auto-reply pipeline (post-dispatch chat reply) is wired in. ``None``
    keeps the old behaviour: dispatch only, no auto-reply.
    """

    async def _maybe_send_no_match_receipt(
        title: str | None,
        reason: str,
        notification_key: str | None,
        ctx: dict[str, Any],
    ) -> None:
        """Send a fallback receipt when the card pipeline can't resolve a
        URL (Sogou no_match / sogou_blocked / vision skipped / etc). No-op
        if auto_reply isn't configured, so behaviour is unchanged for
        users who never opted into auto_reply."""
        if not auto_reply_cfg or not auto_reply_cfg.enabled:
            return
        from .auto_reply import send_no_match_receipt

        try:
            await send_no_match_receipt(
                title=title,
                reason=reason,
                notification_key=notification_key,
                context=ctx,
                auto_reply_cfg=auto_reply_cfg,
                reply_cfg=reply_cfg,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "auto_reply.no_match_unhandled",
                error=str(exc) or type(exc).__name__,
            )

    async def _maybe_auto_reply(
        result, raw_event: dict[str, Any], ctx: dict[str, Any]
    ) -> None:
        """Bridge between hermes_dispatch result and the auto_reply module.

        No-op when auto_reply_cfg is None / disabled, or when the writer
        had no parsed article to summarise from.
        """
        if not auto_reply_cfg or not auto_reply_cfg.enabled:
            return
        if result is None:
            # Dedup hit / non-writable URL / Obsidian disabled. Skip.
            return
        # Both happy path (article present, real Opus summary) and the
        # mp.weixin-throttled skeleton path (article=None, status=error)
        # flow through; auto_reply itself decides which text to send.
        raw_data = raw_event.get("data", {}) if isinstance(raw_event, dict) else {}
        notification_key = raw_data.get("key")
        from .auto_reply import auto_reply_after_dispatch

        await auto_reply_after_dispatch(
            server=server,
            adb=adb,
            notification_key=notification_key,
            article=result.article,
            context=ctx,
            auto_reply_cfg=auto_reply_cfg,
            reply_cfg=reply_cfg,
            config_dir=config_dir or Path.cwd(),
        )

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

        # Path 0: plain-text DM (no URL, no card hint) in a whitelisted
        # private chat — generate a short Opus reply and send it back. No
        # hermes_dispatch, no Obsidian write, no Sogou.
        if event.plain_text:
            if not auto_reply_cfg or not auto_reply_cfg.enabled:
                # decision shouldn't have fired plain_text at all if
                # whitelist was empty, but defend in depth.
                return
            from .auto_reply import auto_reply_plain_text

            try:
                await auto_reply_plain_text(
                    message_text=event.message_text,
                    context=ctx,
                    auto_reply_cfg=auto_reply_cfg,
                    reply_cfg=reply_cfg,
                )
            except Exception as exc:  # noqa: BLE001
                log.warning(
                    "auto_reply.plain_text_unhandled",
                    error=str(exc) or type(exc).__name__,
                )
            return

        # Path 1: plain-text URLs in notification — direct dispatch, no
        # phone interaction needed.
        if event.urls:
            for url in event.urls:
                try:
                    # Off-load the sync dispatch (curl + Opus + write) to a
                    # worker thread so the loop stays free. This is required
                    # for the APK-WebView fallback in obsidian_writer to work:
                    # that path uses run_coroutine_threadsafe(...).result() to
                    # call back into server.send_request, which would deadlock
                    # if dispatch were running on the loop thread itself.
                    loop = asyncio.get_running_loop()
                    result = await loop.run_in_executor(
                        None, hermes_dispatch, url, ctx
                    )
                except Exception as exc:  # noqa: BLE001
                    log.error("hermes.dispatch_failed", url=url, error=str(exc))
                    continue
                try:
                    await _maybe_auto_reply(result, event.raw_event, ctx)
                except Exception as exc:  # noqa: BLE001
                    log.warning("auto_reply.unhandled", url=url, error=str(exc))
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
                card_ctx = {**ctx, "title": event.card_title}
                try:
                    # Off-loop for the same reason as Path 1 — see comment there.
                    loop2 = asyncio.get_running_loop()
                    result = await loop2.run_in_executor(
                        None, hermes_dispatch, resolved, card_ctx
                    )
                except Exception as exc:  # noqa: BLE001
                    log.error("hermes.dispatch_failed", url=resolved, error=str(exc))
                    return
                try:
                    await _maybe_auto_reply(result, event.raw_event, card_ctx)
                except Exception as exc:  # noqa: BLE001
                    log.warning("auto_reply.unhandled", url=resolved, error=str(exc))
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
            # Receipt: tell the human in-chat that we caught the card but
            # couldn't resolve a URL. Only fires when a title was at least
            # in the notification (event.card_title); otherwise we have
            # nothing to reference and stay silent.
            if event.card_title:
                raw_data = (
                    event.raw_event.get("data", {})
                    if isinstance(event.raw_event, dict)
                    else {}
                )
                await _maybe_send_no_match_receipt(
                    title=event.card_title,
                    reason="no_match",
                    notification_key=raw_data.get("key"),
                    ctx=ctx,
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
            card_ctx = {**ctx, "title": resolution.title, "source": resolution.source}
            try:
                # Off-loop for the same reason as Path 1 — see comment there.
                loop3 = asyncio.get_running_loop()
                result = await loop3.run_in_executor(
                    None, hermes_dispatch, resolution.url, card_ctx
                )
            except Exception as exc:  # noqa: BLE001
                log.error("hermes.dispatch_failed", url=resolution.url, error=str(exc))
                return
            try:
                await _maybe_auto_reply(result, event.raw_event, card_ctx)
            except Exception as exc:  # noqa: BLE001
                log.warning("auto_reply.unhandled", url=resolution.url, error=str(exc))
            return

        # Path 2b failed (no_match / sogou_blocked / no_card_detected /
        # ocr_empty / adb_error) — send a receipt so the human at least
        # knows we caught the card. Prefer the OCR'd title from
        # resolve_card; fall back to the notification card_title (Path 2a
        # had a title but Sogou returned no match for it).
        await _maybe_send_no_match_receipt(
            title=resolution.title or event.card_title,
            reason=resolution.reason,
            notification_key=notification_key,
            ctx=ctx,
        )

    return _handle


async def _async_main(config: Config, *, config_dir: Path | None = None) -> None:
    server = WsServer(
        host=config.server.host,
        port=config.server.port,
        auth_token=config.auth_token,
    )
    # Plain-text DM auto-reply: only chats in auto_reply.whitelist_chats fire
    # plain_text triggers. Empty whitelist (or auto_reply disabled) ⇒ no
    # behaviour change vs. before this feature.
    plain_text_chats: set[str] = (
        set(config.auto_reply.whitelist_chats)
        if config.auto_reply.enabled
        else set()
    )
    engine = DecisionEngine(
        target_groups=config.target_groups,
        my_names=config.my_names,
        capture_mode=config.capture_mode,
        plain_text_reply_chats=plain_text_chats,
    )

    # Capture the running event loop so the (synchronous) mp.weixin fetcher
    # can call back into ``server.send_request`` from inside a worker thread.
    main_loop = asyncio.get_running_loop()

    def _webview_fetcher_sync(url: str) -> tuple[str, str] | None:
        """Bridge: run ``server.send_request("fetch_via_webview", ...)`` from
        the synchronous fetcher path.

        ``hermes_bridge.dispatch`` is sync and (when called from the trigger
        handler) executes on the main event loop's thread; we cannot
        ``loop.run_until_complete`` from there. We rely on
        ``asyncio.run_coroutine_threadsafe``: it schedules the coroutine on
        ``main_loop`` and blocks the *calling* thread on the resulting
        ``concurrent.futures.Future``. That works iff the caller is NOT on
        ``main_loop`` itself — i.e. we must always call this from a worker
        thread (via ``loop.run_in_executor``) when invoked from async code.
        Today ``hermes_bridge.dispatch`` is invoked synchronously from the
        trigger handler, so we use a small ``run_in_executor`` shim there if
        we need to keep the loop responsive (currently the dispatch IO is
        already off-loop because curl + Anthropic are blocking, so this is
        moot — but documenting the invariant in case it changes).
        """
        # 30 s overall ceiling — APK WebView default is 25 s + WS round-trip.
        async def _coro() -> tuple[str, str] | None:
            from .ws_server import NotConnectedError, RpcError

            try:
                data = await server.send_request(
                    "fetch_via_webview",
                    {"url": url},
                    timeout=30.0,
                )
            except (NotConnectedError, RpcError, asyncio.TimeoutError) as exc:
                log.warning("webview_fetcher.failed", url=url, error=str(exc))
                return None
            if not isinstance(data, dict):
                return None
            html = data.get("html")
            final_url = data.get("final_url") or url
            if not isinstance(html, str) or not html:
                return None
            return html, final_url

        try:
            future = asyncio.run_coroutine_threadsafe(_coro(), main_loop)
            return future.result(timeout=35.0)
        except Exception as exc:  # noqa: BLE001
            log.warning("webview_fetcher.bridge_failed", url=url, error=str(exc))
            return None

    # Wire the Obsidian writer (no-op if vault is unset in config).
    configure_obsidian(
        vault=config.hermes.obsidian_vault,
        subfolder=config.hermes.obsidian_subfolder,
        summarize=config.hermes.summarize,
        inner_vault=config.hermes.inner_obsidian_vault,
        inner_subfolder=config.hermes.inner_obsidian_subfolder,
        sensitive_keywords=config.hermes.sensitive_keywords,
        webview_fetcher=_webview_fetcher_sync,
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

    engine.set_trigger_handler(
        _make_trigger_handler(
            server,
            adb,
            ocr,
            card_detector,
            auto_reply_cfg=config.auto_reply,
            reply_cfg=config.reply,
            config_dir=config_dir or Path.cwd(),
        )
    )

    async def _on_event(event: dict[str, Any]) -> None:
        await engine.on_event(event)

    server.set_event_handler(_on_event)
    await server.start()

    # Background flush loop for queued auto-replies.
    flush_task: asyncio.Task[None] | None = None
    if config.auto_reply.enabled and config.auto_reply.flush_interval_s > 0:
        from .auto_reply import flush_pending_one
        from . import auto_reply_queue

        async def _flush_loop() -> None:
            interval = config.auto_reply.flush_interval_s
            log.info("auto_reply.flush_loop_started", interval_s=interval)
            while True:
                try:
                    await asyncio.sleep(interval)
                    if auto_reply_queue.depth() == 0:
                        continue
                    status = await flush_pending_one(
                        server=server,
                        adb=adb,
                        reply_cfg=config.reply,
                        delay_after_open_chat_ms=(
                            config.auto_reply.delay_after_open_chat_ms
                        ),
                    )
                    if status and status != "sent":
                        log.warning("auto_reply.flush_skip", status=status)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("auto_reply.flush_loop_error")

        flush_task = asyncio.create_task(_flush_loop(), name="auto-reply-flush")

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
    if flush_task is not None:
        flush_task.cancel()
        try:
            await flush_task
        except (asyncio.CancelledError, Exception):
            pass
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
        # config_dir is the directory containing config.yaml — relative paths
        # in config (e.g. auto_reply.prompt_path = "prompts/reply_summary.md")
        # are resolved against it.
        config_dir = Path(config_path).expanduser().resolve().parent
        asyncio.run(_async_main(config, config_dir=config_dir))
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


@cli.command("refresh-all-pending")
@click.argument(
    "vault_root",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    required=False,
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
    help="curl fetch timeout in seconds, per doc.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="List candidate files without actually re-fetching.",
)
@click.pass_context
def refresh_all_pending_cmd(
    ctx: click.Context,
    vault_root: Path | None,
    no_summarize: bool,
    timeout: float,
    dry_run: bool,
) -> None:
    """Scan the vault for all `status: pending-manual` docs and refresh each.

    Useful after a mp.weixin throttling burst leaves several skeletons. If
    the user has manually pasted fresh permalinks into the `source:` fields,
    this iterates through every pending-manual doc and runs the same pipeline
    as `wxbot refresh`, so the whole batch gets summaries in one shot.

    Without VAULT_ROOT, falls back to the obsidian vault from the active
    config (config.yaml under `hermes.obsidian_vault`).

    Counts and prints success / pending-manual / error per file at the end.
    """
    from .obsidian_writer import refresh_article

    if vault_root is None:
        # Fall back to config so users don't have to remember the path.
        config_path: Path = ctx.obj.get("config_path") if ctx.obj else Path(
            "./config.yaml"
        )
        try:
            config = load_config(config_path)
        except (FileNotFoundError, ValueError) as exc:
            click.echo(f"error: cannot load config to find vault: {exc}", err=True)
            sys.exit(2)
        vault_from_cfg = config.hermes.obsidian_vault
        if vault_from_cfg is None:
            click.echo(
                "error: no VAULT_ROOT given and config has no hermes.obsidian_vault",
                err=True,
            )
            sys.exit(2)
        vault_root = Path(vault_from_cfg).expanduser()
        click.echo(f"using vault from config: {vault_root}")

    vault_root = vault_root.expanduser().resolve()
    if not vault_root.exists():
        click.echo(f"error: vault not found: {vault_root}", err=True)
        sys.exit(2)

    # Find all .md files whose frontmatter contains 'status: pending-manual'.
    # We do a cheap text match rather than full YAML parse — frontmatter is
    # the first thing in the file, and `status: pending-manual` is unique
    # enough that false positives are negligible.
    candidates: list[Path] = []
    for path in sorted(vault_root.rglob("*.md")):
        try:
            head = path.read_text(encoding="utf-8", errors="replace")[:4096]
        except OSError:
            continue
        if "status: pending-manual" in head:
            candidates.append(path)

    if not candidates:
        click.echo(f"no pending-manual docs under {vault_root}")
        return

    click.echo(f"found {len(candidates)} pending-manual doc(s) under {vault_root}:")
    for path in candidates:
        click.echo(f"  - {path.relative_to(vault_root)}")

    if dry_run:
        click.echo("(dry-run, exiting)")
        return

    ok_count = 0
    still_throttled: list[tuple[Path, str]] = []
    other_errors: list[tuple[Path, str]] = []

    for path in candidates:
        click.echo("")
        click.echo(f"refreshing: {path.relative_to(vault_root)}")
        try:
            result = refresh_article(
                path,
                summarize=not no_summarize,
                timeout=timeout,
            )
        except RuntimeError as exc:
            # mp.weixin still throttling — most common case. Skip and
            # report at the end so user knows which URLs need manual swap.
            click.echo(f"  still throttled: {exc}")
            still_throttled.append((path, str(exc)))
            continue
        except (ValueError, Exception) as exc:  # noqa: BLE001
            click.echo(f"  error: {type(exc).__name__}: {exc}")
            other_errors.append((path, f"{type(exc).__name__}: {exc}"))
            continue
        click.echo(f"  -> status={result.status} title={result.title!r}")
        if result.summary:
            click.echo(f"     summary: {len(result.summary)} chars")
        ok_count += 1

    click.echo("")
    click.echo("=" * 60)
    click.echo(
        f"summary: {ok_count} ok, "
        f"{len(still_throttled)} still throttled, "
        f"{len(other_errors)} errored"
    )
    if still_throttled:
        click.echo("")
        click.echo("still pending-manual (paste a fresh canonical permalink and re-run):")
        for path, _ in still_throttled:
            click.echo(f"  - {path}")
    if other_errors:
        click.echo("")
        click.echo("errored:")
        for path, err in other_errors:
            click.echo(f"  - {path}: {err}")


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
