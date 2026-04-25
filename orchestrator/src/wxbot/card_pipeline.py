"""Card-message resolution pipeline.

When a notification fires that does NOT contain a plain URL but DOES contain
card-suggestive markers (`[链接]`, `[小程序]`, ...), we drive the phone via
ADB to surface the chat, screenshot it, and resolve the article URL by
OCR'ing the card title and querying Sogou WeChat search.

This module is best-effort. Returns ``None`` on any failure; callers are
expected to fall back to "notify the human" rather than retrying blindly.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import structlog

from .adb import AdbDriver, AdbError
from .vision import CardDetector, OcrEngine, SogouBlocked, search_article

log = structlog.get_logger(__name__)

# Wait this long after triggering open_chat before screenshotting,
# to let the chat UI settle.
CHAT_SETTLE_DELAY_SEC = 1.5


@dataclass(frozen=True)
class CardResolution:
    """Outcome of attempting to resolve a card-style message."""

    url: str | None
    title: str | None
    source: str | None
    reason: str  # human-readable: "ok" | "no_card_detected" | "ocr_empty" | "sogou_blocked" | "no_match" | "adb_error"


async def resolve_card(
    adb: AdbDriver,
    ocr: OcrEngine,
    detector: CardDetector,
    *,
    settle_delay: float = CHAT_SETTLE_DELAY_SEC,
) -> CardResolution:
    """Screenshot the current chat, find the latest card, resolve its URL.

    Caller is responsible for having already triggered ``open_chat`` via
    the APK so that the target chat is in the foreground.
    """
    await asyncio.sleep(settle_delay)

    try:
        image_bytes = await adb.screencap()
    except AdbError as exc:
        log.warning("card_pipeline.screencap_failed", error=str(exc))
        return CardResolution(None, None, None, reason="adb_error")

    # Heuristic card detection.
    regions = detector.detect(image_bytes)
    if not regions:
        log.info("card_pipeline.no_card_detected")
        return CardResolution(None, None, None, reason="no_card_detected")

    # Pick the bottom-most card (latest message) — they're sorted by
    # confidence, but we want spatial bottom for "most recent".
    bottom_card = max(regions, key=lambda r: r.bbox[1] + r.bbox[3])
    log.info(
        "card_pipeline.card_picked",
        bbox=bottom_card.bbox,
        confidence=bottom_card.confidence,
    )

    # OCR the full screenshot once and pick out text inside the card bbox.
    # (OCR'ing the whole screen is more reliable than crop+ocr for the
    # heuristic detector's bbox tolerance.)
    try:
        ocr_results = ocr.extract(image_bytes)
    except Exception as exc:  # noqa: BLE001 — best-effort vision
        log.warning("card_pipeline.ocr_failed", error=str(exc))
        return CardResolution(None, None, None, reason="ocr_empty")

    title, source = _extract_title_and_source(ocr_results, bottom_card.bbox)
    if not title:
        log.info("card_pipeline.title_not_found")
        return CardResolution(None, None, None, reason="ocr_empty")

    log.info("card_pipeline.title_extracted", title=title, source=source)

    # Sogou lookup. Run in an executor since it's blocking I/O.
    loop = asyncio.get_running_loop()
    try:
        url = await loop.run_in_executor(None, search_article, title, source)
    except SogouBlocked as exc:
        log.warning("card_pipeline.sogou_blocked", error=str(exc))
        return CardResolution(None, title, source, reason="sogou_blocked")
    except Exception as exc:  # noqa: BLE001
        log.warning("card_pipeline.sogou_error", error=str(exc))
        return CardResolution(None, title, source, reason="sogou_blocked")

    if not url:
        log.info("card_pipeline.no_match", title=title)
        return CardResolution(None, title, source, reason="no_match")

    return CardResolution(url=url, title=title, source=source, reason="ok")


def _extract_title_and_source(
    ocr_results: list,
    card_bbox: tuple[int, int, int, int],
) -> tuple[str | None, str | None]:
    """Pick the longest text inside the card bbox as the title; find ``[XXX]`` as source."""
    cx, cy, cw, ch = card_bbox
    inside: list = []
    for r in ocr_results:
        rx, ry, rw, rh = r.bbox
        # Center of OCR result must lie inside the card bbox.
        rcx, rcy = rx + rw // 2, ry + rh // 2
        if cx <= rcx <= cx + cw and cy <= rcy <= cy + ch:
            inside.append(r)

    if not inside:
        return None, None

    # Title heuristic: longest text that doesn't look like a source tag.
    candidates = [r for r in inside if not (r.text.startswith("[") and r.text.endswith("]"))]
    if not candidates:
        return None, None
    title_result = max(candidates, key=lambda r: len(r.text))

    # Source heuristic: any "[XXX]" tag inside the bbox.
    source: str | None = None
    for r in inside:
        t = r.text.strip()
        if t.startswith("[") and t.endswith("]") and 2 < len(t) < 25:
            source = t.strip("[]").strip()
            break

    return title_result.text.strip(), source


__all__ = ["CardResolution", "resolve_card"]
