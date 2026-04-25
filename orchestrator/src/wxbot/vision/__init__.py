"""Vision subsystem for the WeChat link bot orchestrator.

This package wraps:
  * :class:`OcrEngine` — EasyOCR-backed text extraction from screenshots.
  * :class:`CardDetector` — heuristic OpenCV detection of WeChat
    "公众号文章" (official-account article) cards inside chat screenshots.
  * :func:`search_article` — recover an ``mp.weixin.qq.com`` URL from an
    article title via Sogou's WeChat search.

Heavy ML / network dependencies (cv2, easyocr) are loaded **lazily on first
attribute access** so that importing :mod:`wxbot.vision` (or just the
:mod:`wxbot.vision.sogou` submodule) stays cheap and does not require
opencv/easyocr to be installed. Code paths that need only Sogou search can
import this package without paying the heavy-stack cost.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

# Sogou is lightweight (only requests + bs4) — eagerly importable.
from .sogou import SogouBlocked, search_article

if TYPE_CHECKING:
    from .card import CardDetector, CardRegion
    from .ocr import OcrEngine, OcrResult

__all__ = [
    "CardDetector",
    "CardRegion",
    "OcrEngine",
    "OcrResult",
    "SogouBlocked",
    "search_article",
]


def __getattr__(name: str):
    """Lazy attribute resolution for heavy ML modules.

    Importing :mod:`wxbot.vision.card` or :mod:`wxbot.vision.ocr` triggers
    ``import cv2`` / ``import easyocr`` respectively. We defer that until
    the symbol is actually requested.
    """
    if name in ("CardDetector", "CardRegion"):
        from .card import CardDetector, CardRegion  # noqa: F401
        globals().update(CardDetector=CardDetector, CardRegion=CardRegion)
        return globals()[name]
    if name in ("OcrEngine", "OcrResult"):
        from .ocr import OcrEngine, OcrResult  # noqa: F401
        globals().update(OcrEngine=OcrEngine, OcrResult=OcrResult)
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
