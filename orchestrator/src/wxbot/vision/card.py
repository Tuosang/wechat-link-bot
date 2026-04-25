"""Heuristic detection of WeChat 公众号文章 cards in chat screenshots.

A 公众号 article card in WeChat looks roughly like:

    +------------------------------------------+
    |                                  +----+  |
    |   <bold article title, 1–2 lines>|thumb|  |
    |                                  +----+  |
    |   [来源公众号名]                          |
    +------------------------------------------+

Compared to the surrounding chat background, the card body uses a
slightly different shade (lighter on dark mode, slightly off-white on
light mode), takes up most of the chat-bubble width, and is wider than
it is tall. We exploit those properties with classical computer vision —
no ML model — because:

  * It only has to be *good enough* to crop a region for OCR. The OCR
    pass is the actual "read the title" step.
  * Heavy CV models would dominate startup cost.

This module is **best-effort** and heuristic. WeChat's UI changes,
screen resolutions vary, and the brightness threshold cannot tell a
card apart from e.g. a quoted-message bubble in every theme. Treat the
result as candidate regions ranked by ``confidence``; downstream code
should usually try the highest-confidence card first.
"""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass
from typing import Union

import cv2
import numpy as np
from PIL import Image

logger = logging.getLogger(__name__)

ImageInput = Union[bytes, np.ndarray, Image.Image]

# Cards are wider than they are tall. We saw 2.5–4:1 on Z Flip5 (1080×).
_MIN_ASPECT = 2.5
_MAX_ASPECT = 6.0  # very long single-line titles can stretch wider

# Cards take up most of the chat-bubble width; chat bubbles take most of
# the screen width. Require at least 40% of the screen width.
_MIN_WIDTH_FRACTION = 0.40

# Reject anything smaller than ~3% of total screen area: avoids tiny
# UI chrome rectangles slipping through.
_MIN_AREA_FRACTION = 0.03


@dataclass
class CardRegion:
    """A candidate card region inside a screenshot.

    Attributes:
        bbox: ``(x, y, w, h)`` of the card's outer rectangle.
        thumbnail_bbox: ``(x, y, w, h)`` of the small square thumbnail
            on the right side of the card if one was located, else
            ``None``.
        confidence: Heuristic score in ``[0.0, 1.0]`` — higher means the
            region matches the expected card shape and color profile
            more closely. Not a probability.
    """

    bbox: tuple[int, int, int, int]
    thumbnail_bbox: tuple[int, int, int, int] | None
    confidence: float


def _to_bgr(image: ImageInput) -> np.ndarray:
    """Coerce supported inputs into an OpenCV-style BGR ``np.ndarray``."""
    if isinstance(image, np.ndarray):
        if image.ndim == 2:
            return cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
        if image.ndim == 3 and image.shape[2] == 4:
            return cv2.cvtColor(image, cv2.COLOR_RGBA2BGR)
        if image.ndim == 3 and image.shape[2] == 3:
            # Assume caller passed RGB (matches OcrEngine's convention).
            return cv2.cvtColor(image, cv2.COLOR_RGB2BGR)
        raise ValueError(f"CardDetector: unsupported ndarray shape {image.shape}")
    if isinstance(image, Image.Image):
        return cv2.cvtColor(np.asarray(image.convert("RGB")), cv2.COLOR_RGB2BGR)
    if isinstance(image, (bytes, bytearray, memoryview)):
        buf = np.frombuffer(bytes(image), dtype=np.uint8)
        decoded = cv2.imdecode(buf, cv2.IMREAD_COLOR)
        if decoded is None:
            raise ValueError("CardDetector: failed to decode image bytes")
        return decoded
    raise TypeError(
        f"CardDetector.detect: unsupported image type {type(image)!r}; "
        "expected bytes, numpy.ndarray, or PIL.Image.Image"
    )


def _is_dark_background(gray: np.ndarray) -> bool:
    """Decide whether the screenshot looks like WeChat dark mode."""
    return float(np.median(gray)) < 96.0


def _color_threshold(gray: np.ndarray) -> np.ndarray:
    """Mask out pixels whose brightness differs from the chat background.

    In dark mode the card body sits a few values brighter than the chat
    background; in light mode it's a few values darker. We use the
    median brightness as a rough background estimate and mark anything
    notably off from it.
    """
    median = float(np.median(gray))
    if _is_dark_background(gray):
        # Card body is lighter than dark chat bg.
        # Loose lower bound to capture the card while excluding pure
        # black background; upper bound excludes white text.
        return cv2.inRange(gray, max(0, int(median) + 8), 220)
    # Light mode: card is slightly darker than the near-white bg.
    return cv2.inRange(gray, 0, max(0, int(median) - 6))


def _find_thumbnail(
    gray: np.ndarray, card_bbox: tuple[int, int, int, int]
) -> tuple[int, int, int, int] | None:
    """Locate a roughly-square thumbnail in the right portion of a card."""
    x, y, w, h = card_bbox
    if w <= 0 or h <= 0:
        return None
    # Thumbnails sit on the right ~30% of the card.
    right_x = x + int(w * 0.65)
    right_w = w - (right_x - x)
    if right_w <= 0:
        return None
    sub = gray[y : y + h, right_x : right_x + right_w]
    if sub.size == 0:
        return None

    edges = cv2.Canny(sub, 60, 180)
    contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    best: tuple[int, int, int, int] | None = None
    best_score = 0.0
    for cnt in contours:
        tx, ty, tw, th = cv2.boundingRect(cnt)
        if tw < 10 or th < 10:
            continue
        # Thumbnails are roughly square: aspect ratio close to 1.
        aspect = tw / float(th)
        if aspect < 0.7 or aspect > 1.4:
            continue
        # Should occupy a meaningful portion of card height.
        if th < h * 0.4:
            continue
        score = min(tw, th) / float(max(tw, th)) * (th / float(h))
        if score > best_score:
            best_score = score
            best = (right_x + tx, y + ty, tw, th)
    return best


class CardDetector:
    """Heuristic detector for WeChat 公众号 article cards.

    The detector uses a combination of Canny-edge contour finding and
    color thresholding (relative to the background median brightness).
    It returns candidate :class:`CardRegion` s sorted by confidence,
    highest first.

    Note:
        This is intentionally a *heuristic*. False positives are
        expected on layouts with prominent quoted-message bubbles, large
        emoji stickers, or unusual themes. Callers should validate the
        result by, for example, running OCR and checking that the
        extracted text looks like a title.
    """

    def __init__(
        self,
        *,
        min_aspect: float = _MIN_ASPECT,
        max_aspect: float = _MAX_ASPECT,
        min_width_fraction: float = _MIN_WIDTH_FRACTION,
        min_area_fraction: float = _MIN_AREA_FRACTION,
    ) -> None:
        self.min_aspect = min_aspect
        self.max_aspect = max_aspect
        self.min_width_fraction = min_width_fraction
        self.min_area_fraction = min_area_fraction

    def detect(self, image: ImageInput) -> list[CardRegion]:
        """Detect candidate card regions in ``image``.

        Args:
            image: PNG/JPEG bytes or an ``np.ndarray`` (RGB or BGR) or a
                :class:`PIL.Image.Image`.

        Returns:
            A list of :class:`CardRegion`, sorted by descending
            ``confidence``. Empty if nothing matched.
        """
        bgr = _to_bgr(image)
        h_img, w_img = bgr.shape[:2]
        if h_img == 0 or w_img == 0:
            return []
        screen_area = float(h_img * w_img)

        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        # Slight blur kills JPEG / screen noise without erasing card edges.
        blurred = cv2.GaussianBlur(gray, (5, 5), 0)

        # Two channels of evidence: edge-based contours and color
        # threshold. We dilate then take their union so the card body
        # surfaces as a single connected blob.
        edges = cv2.Canny(blurred, 50, 150)
        color_mask = _color_threshold(blurred)
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7))
        combined = cv2.dilate(cv2.bitwise_or(edges, color_mask), kernel, iterations=1)

        contours, _ = cv2.findContours(
            combined, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
        )

        regions: list[CardRegion] = []
        for cnt in contours:
            x, y, w, h = cv2.boundingRect(cnt)
            if w == 0 or h == 0:
                continue
            aspect = w / float(h)
            width_fraction = w / float(w_img)
            area_fraction = (w * h) / screen_area
            if aspect < self.min_aspect or aspect > self.max_aspect:
                continue
            if width_fraction < self.min_width_fraction:
                continue
            if area_fraction < self.min_area_fraction:
                continue

            # Confidence: blend "good aspect ratio" + "fills enough width".
            # Center the aspect score on the geometric mean of the band.
            band_center = (self.min_aspect * self.max_aspect) ** 0.5
            aspect_score = max(
                0.0,
                1.0 - abs(aspect - band_center) / band_center,
            )
            width_score = min(1.0, width_fraction / 0.8)
            confidence = float(0.6 * aspect_score + 0.4 * width_score)

            thumbnail_bbox = _find_thumbnail(gray, (x, y, w, h))
            if thumbnail_bbox is not None:
                # Found a thumbnail-shaped object on the right edge — a
                # very strong signal that this really is a card.
                confidence = min(1.0, confidence + 0.15)

            regions.append(
                CardRegion(
                    bbox=(int(x), int(y), int(w), int(h)),
                    thumbnail_bbox=thumbnail_bbox,
                    confidence=confidence,
                )
            )

        regions.sort(key=lambda r: r.confidence, reverse=True)
        if not regions:
            logger.debug(
                "CardDetector: no card candidates found in %dx%d image",
                w_img,
                h_img,
            )
        return regions
