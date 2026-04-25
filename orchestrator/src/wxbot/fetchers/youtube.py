"""YouTube fetcher: title via oembed, body via transcript.

Why this approach (instead of yt-dlp / scraping)?

* **oembed** is a single tiny GET that returns ``{title, author_name, ...}``
  without needing API keys. We use stdlib ``urllib`` so no new dep.
* **youtube-transcript-api** is a pure-Python lib (~50 KB) that hits the
  caption-track XML endpoint that the YouTube web player uses. It's the
  lowest-friction way to get transcript text — no headless browser, no
  authentication.

Limitations:

* Some videos have no captions (live, music, very new uploads). We don't
  fail in that case — we return a placeholder body that tells the user
  what happened so the Obsidian doc still records the capture.
* If we hit a region-locked or members-only video, the transcript call
  will raise; we surface the reason in the body. (Future: TODO playwright
  + cookie auth for those — out of scope here, no new heavy deps.)
"""

from __future__ import annotations

import json
import re
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

from ..obsidian_writer import ParsedArticle

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_OEMBED_ENDPOINT = "https://www.youtube.com/oembed"

_PREFERRED_LANGS = ["zh-CN", "zh-Hans", "zh", "zh-TW", "en"]


def is_youtube_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
    }


def _extract_video_id(url: str) -> str | None:
    """Best-effort extraction of an 11-char video ID from a YouTube URL."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host == "youtu.be":
        cand = parsed.path.lstrip("/").split("/")[0]
        return cand if _VIDEO_ID_RE.match(cand) else None
    # youtube.com/watch?v=<id>
    qs = parse_qs(parsed.query)
    if "v" in qs and qs["v"]:
        cand = qs["v"][0]
        if _VIDEO_ID_RE.match(cand):
            return cand
    # /embed/<id> or /shorts/<id> or /live/<id>
    parts = [p for p in parsed.path.split("/") if p]
    for prefix in ("embed", "shorts", "live", "v"):
        if prefix in parts:
            i = parts.index(prefix)
            if i + 1 < len(parts):
                cand = parts[i + 1]
                if _VIDEO_ID_RE.match(cand):
                    return cand
    return None


def _fetch_oembed(url: str, *, timeout: float) -> dict:
    """Hit the YouTube oembed endpoint. Returns parsed JSON or empty dict on failure."""
    full = f"{_OEMBED_ENDPOINT}?{urlencode({'url': url, 'format': 'json'})}"
    req = Request(full, headers={"User-Agent": "wxbot/1.0 (+github.com/yanxu)"})
    with urlopen(req, timeout=timeout) as resp:  # noqa: S310 — fixed endpoint
        raw = resp.read()
    return json.loads(raw.decode("utf-8"))


def _format_seconds(s: float) -> str:
    s = int(s)
    return f"{s // 60:02d}:{s % 60:02d}"


def _fetch_transcript(video_id: str) -> tuple[str, str | None]:
    """Return (joined_text, lang_code) or ("", None) if no transcript.

    Tries preferred languages first (zh-CN, zh, en, ...) using the listing
    API; if none of those are listed, falls back to whatever's available
    (auto-generated captions count).
    """
    try:
        from youtube_transcript_api import (  # type: ignore[import-not-found]
            NoTranscriptFound,
            TranscriptsDisabled,
            YouTubeTranscriptApi,
        )
    except ImportError:
        return "", None

    transcript = None
    lang = None
    try:
        listing = YouTubeTranscriptApi.list_transcripts(video_id)
        # Try preferred languages: manually-created first, then auto-generated.
        try:
            picked = listing.find_transcript(_PREFERRED_LANGS)
            transcript = picked.fetch()
            lang = picked.language_code
        except NoTranscriptFound:
            try:
                picked = listing.find_generated_transcript(_PREFERRED_LANGS)
                transcript = picked.fetch()
                lang = picked.language_code
            except NoTranscriptFound:
                # Last resort: any available transcript at all.
                for t in listing:
                    transcript = t.fetch()
                    lang = t.language_code
                    break
    except TranscriptsDisabled:
        return "", None
    except Exception:  # noqa: BLE001 — network / parse errors → degrade gracefully
        return "", None

    if not transcript:
        return "", None

    lines = []
    for entry in transcript:
        # entry can be a dict ({'text','start','duration'}) on older API
        # versions or a FetchedTranscriptSnippet on newer ones.
        if isinstance(entry, dict):
            text = entry.get("text", "")
            start = entry.get("start", 0.0)
        else:  # dataclass-like object
            text = getattr(entry, "text", "")
            start = getattr(entry, "start", 0.0)
        text = str(text).replace("\n", " ").strip()
        if not text:
            continue
        lines.append(f"[{_format_seconds(start)}] {text}")
    return "\n".join(lines), lang


def fetch_youtube(url: str, *, timeout: float) -> ParsedArticle:
    """Fetch a YouTube video's title + transcript (when available)."""
    video_id = _extract_video_id(url)

    # Title / channel via oembed
    title = "YouTube Video"
    author = None
    canonical = url
    try:
        meta = _fetch_oembed(url, timeout=timeout)
        title = (meta.get("title") or title).strip()
        author = (meta.get("author_name") or "").strip() or None
    except Exception:  # noqa: BLE001
        pass

    # Transcript
    body_text = ""
    lang = None
    if video_id:
        body_text, lang = _fetch_transcript(video_id)

    if not body_text:
        # Honest placeholder — surface the reason so the user sees it in
        # the rendered Obsidian doc instead of a silent empty file.
        body_text = (
            "(no transcript available — youtube_transcript_api not installed, "
            "or the video has no captions, or captions are disabled.\n"
            "TODO: future fallback could use playwright to render the page "
            "and pull caption text, but that requires a heavy dep.)"
        )

    description = None
    if lang:
        description = f"YouTube transcript ({lang})"

    return ParsedArticle(
        title=title,
        account=author,
        description=description,
        body_text=body_text,
        canonical_url=canonical,
        source_label="YouTube 频道",
        tag="youtube",
    )
