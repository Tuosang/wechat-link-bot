"""EasyOCR-backed text extraction.

The EasyOCR reader is *expensive* to construct — it pulls in PyTorch,
loads a detection model and one recognition model per requested language,
and on first use will **download ~100 MB of weights to** ``~/.EasyOCR/``.
That's why the reader is built lazily inside :class:`OcrEngine` rather
than at module import time. Importing this module is cheap; the first
call to :meth:`OcrEngine.extract` is not.
"""

from __future__ import annotations

import io
import logging
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Sequence, Union

import numpy as np
from PIL import Image

if TYPE_CHECKING:  # pragma: no cover - type-only import
    import easyocr

logger = logging.getLogger(__name__)

ImageInput = Union[bytes, np.ndarray, Image.Image]


@dataclass
class OcrResult:
    """A single OCR detection.

    Attributes:
        bbox: Axis-aligned bounding box ``(x, y, w, h)`` in pixels, where
            ``(x, y)`` is the top-left corner.
        text: Recognized text, stripped of surrounding whitespace.
        conf: Recognition confidence in ``[0.0, 1.0]``.
    """

    bbox: tuple[int, int, int, int]
    text: str
    conf: float


def _to_ndarray(image: ImageInput) -> np.ndarray:
    """Normalize the supported input types into an RGB ``np.ndarray``."""
    if isinstance(image, np.ndarray):
        return image
    if isinstance(image, Image.Image):
        return np.asarray(image.convert("RGB"))
    if isinstance(image, (bytes, bytearray, memoryview)):
        with Image.open(io.BytesIO(bytes(image))) as im:
            return np.asarray(im.convert("RGB"))
    raise TypeError(
        f"OcrEngine.extract: unsupported image type {type(image)!r}; "
        "expected bytes, numpy.ndarray, or PIL.Image.Image"
    )


def _polygon_to_bbox(polygon: Sequence[Sequence[float]]) -> tuple[int, int, int, int]:
    """Convert EasyOCR's quadrilateral ``[[x,y], ...]`` to ``(x, y, w, h)``."""
    xs = [float(p[0]) for p in polygon]
    ys = [float(p[1]) for p in polygon]
    x0, y0 = min(xs), min(ys)
    x1, y1 = max(xs), max(ys)
    return (
        int(round(x0)),
        int(round(y0)),
        int(round(max(0.0, x1 - x0))),
        int(round(max(0.0, y1 - y0))),
    )


class OcrEngine:
    """Thin wrapper around :class:`easyocr.Reader` with lazy initialization.

    The underlying reader is created on first use. Construction can take
    several seconds (PyTorch + model load) and the very first run will
    download the model weights for the configured languages to
    ``~/.EasyOCR/`` (~100 MB total for ``ch_sim`` + ``en``).

    The engine is safe to share across threads; ``extract()`` is guarded
    by a lock because EasyOCR's underlying reader is not guaranteed
    thread-safe.
    """

    def __init__(
        self,
        languages: Sequence[str] = ("ch_sim", "en"),
        *,
        gpu: bool = False,
    ) -> None:
        """Configure the engine; the heavy reader is *not* built yet.

        Args:
            languages: Language codes accepted by EasyOCR. Defaults to
                Simplified Chinese + English, which is what WeChat
                screenshots in the China region need.
            gpu: Whether to let EasyOCR use CUDA / MPS. Default ``False``
                keeps the orchestrator portable on the developer Mac.
        """
        self._languages: tuple[str, ...] = tuple(languages)
        self._gpu = gpu
        self._reader: "easyocr.Reader | None" = None
        self._lock = threading.Lock()

    @property
    def languages(self) -> tuple[str, ...]:
        """Languages this engine was configured with."""
        return self._languages

    def _ensure_reader(self) -> "easyocr.Reader":
        if self._reader is not None:
            return self._reader
        with self._lock:
            if self._reader is None:
                # Lazy import: easyocr drags in torch (~hundreds of MB of
                # native code). Keep it out of module import.
                import easyocr  # noqa: WPS433  (intentional local import)

                logger.info(
                    "OcrEngine: initializing EasyOCR reader for languages=%s "
                    "(first run downloads ~100MB of models to ~/.EasyOCR/)",
                    list(self._languages),
                )
                self._reader = easyocr.Reader(list(self._languages), gpu=self._gpu)
        assert self._reader is not None
        return self._reader

    def extract(self, image: ImageInput) -> list[OcrResult]:
        """Run OCR on ``image`` and return one :class:`OcrResult` per line.

        Args:
            image: PNG/JPEG bytes, an RGB ``np.ndarray``, or a
                :class:`PIL.Image.Image`. Any other type raises
                ``TypeError``.

        Returns:
            A list of :class:`OcrResult`, ordered as EasyOCR returned
            them (roughly top-to-bottom, left-to-right).
        """
        arr = _to_ndarray(image)
        reader = self._ensure_reader()

        with self._lock:
            raw: list[Any] = reader.readtext(arr)

        results: list[OcrResult] = []
        for entry in raw:
            # EasyOCR returns (polygon, text, conf) tuples.
            try:
                polygon, text, conf = entry
            except (TypeError, ValueError):
                logger.debug("OcrEngine: skipping unexpected entry %r", entry)
                continue
            text_str = str(text).strip()
            if not text_str:
                continue
            results.append(
                OcrResult(
                    bbox=_polygon_to_bbox(polygon),
                    text=text_str,
                    conf=float(conf),
                )
            )
        return results
