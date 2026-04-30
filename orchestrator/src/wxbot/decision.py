"""Decision engine: filters incoming notifications and fires triggers.

Pipeline for ``notification.posted``:

1. **Group filter** — accept only notifications whose ``data.title`` exactly
   matches one of the configured ``target_groups``.
2. **@me detect** — true iff any of ``my_names`` appears as a substring in
   ``data.text``.  We require @me to fire a trigger.
3. **URL extraction** — pull plain-text URLs from ``data.text`` with a
   permissive regex (covers ``http(s)://``, ``xhslink://``, etc).
4. **TTL dedup** — WeChat coalesces messages and re-posts the same
   notification with updated counts.  We hash ``key + text`` and skip if seen
   in the last 30s.
5. **Trigger** — invoke the registered :class:`TriggerHandler` with a
   :class:`TriggerEvent`.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import structlog

log = structlog.get_logger(__name__)

# Permissive URL regex: http(s) and a handful of useful schemes WeChat passes
# through (xhslink, weixin-redirect-style links).  We trim trailing punctuation
# that commonly hugs the end of a URL in chat text.
_URL_RE = re.compile(
    r"(?P<url>(?:https?|xhslink|weixin)://[^\s　，。、！？「」『』《》【】（）()\[\]<>'\"]+)",
    re.IGNORECASE,
)

# Markers that suggest a card / non-text payload the OCR pipeline may want.
_CARD_HINT_MARKERS = ("[图片]", "[链接]", "[小程序]", "[文件]", "[视频号]", "[音乐]")

# WeChat notification format for shared cards puts the article title right
# after `[链接]` (sometimes other markers). When we can pull the title out of
# notification text we can skip the screenshot+OCR route entirely and just
# Sogou-search the title.
_LINK_TITLE_RE = re.compile(r"\[链接\]\s*(?P<title>.{4,80})$", re.DOTALL)

# Group-wide @ mentions ("@全体成员", "@所有人", etc.) are treated as @me.
_GROUP_AT_PATTERNS: tuple[str, ...] = ("@全体成员", "@所有人", "@everyone", "@all")

# How long a coalesced notification re-post is suppressed.
DEDUP_TTL_SECONDS = 30.0

# After someone @-mentions us in a group, how long their subsequent messages
# in the same group are treated as still @-targeted (covers "@Bot" message #1
# followed by a card / URL message #2 a few seconds later — WeChat shows them
# as separate notifications and the second has no @ in the text).
AT_CONTEXT_TTL_SECONDS = 60.0

# Backward look-back window. When @ fires, we replay any messages from the
# same sender in the same group within this window that had processable
# content (URL or card title) but were not @-tagged at the time. This covers
# "user shares the link first, @s the bot afterwards" pattern.
LOOKBACK_TTL_SECONDS = 60.0
# Cap per-sender buffer length so a chatty user can't grow it unboundedly.
LOOKBACK_BUFFER_PER_SENDER_MAX = 32

# Sender prefix in WeChat notification text, e.g. "Kevin Yan: hello".
# Group notifications often look like "[5条]Kevin Yan: hello".
_COUNT_PREFIX_RE = re.compile(r"^\[\d+条\]")
_SENDER_RE = re.compile(r"^(?P<sender>[^:：]{1,40})[:：]\s*(?P<body>.*)$", re.DOTALL)


@dataclass(frozen=True)
class TriggerEvent:
    """Payload handed to the trigger handler when a target message fires.

    Attributes:
        group_name: The group name that matched ``target_groups`` (= ``data.title``).
        sender: Best-effort sender extraction from the notification text. May
            be ``None`` if the text did not have a parseable ``"Name:"`` prefix.
        message_text: Notification body with the ``[N条]`` count prefix and
            any leading sender prefix stripped. Falls back to the raw text.
        urls: Plain-text URLs extracted from the message body, in order.
        at_target_name: Which entry from ``my_names`` matched (the first hit).
        raw_event: The full ``notification.posted`` envelope, untouched, for
            downstream consumers that need ``data.key``, ``data.ticker``, etc.
        has_card_hint: True when no plain URL was found but the text contains
            a card-suggestive marker (e.g. ``[图片]``, ``[链接]``). Vision +
            ADB pipeline should pick these up.
    """

    group_name: str
    sender: str | None
    message_text: str
    urls: list[str]
    at_target_name: str
    raw_event: dict[str, Any]
    has_card_hint: bool
    # When the notification text was a "[链接] <title>" share, the parsed title
    # is here. Lets the dispatcher Sogou-search by title instead of running
    # the screenshot+OCR fallback.
    card_title: str | None = None
    # True when this trigger fired purely for a plain-text DM (no URL, no
    # card hint). Routed to auto_reply_plain_text — bypasses hermes_dispatch
    # / Obsidian / Sogou entirely. Only set in capture_mode="all" for chats
    # in plain_text_reply_chats.
    plain_text: bool = False


TriggerHandler = Callable[[TriggerEvent], Awaitable[None]]


@dataclass
class _DedupCache:
    ttl_seconds: float
    _store: dict[str, float] = field(default_factory=dict)

    def seen(self, key: str) -> bool:
        now = time.monotonic()
        # Opportunistically evict.
        if len(self._store) > 256:
            self._evict(now)
        prev = self._store.get(key)
        self._store[key] = now
        if prev is None:
            return False
        return (now - prev) < self.ttl_seconds

    def _evict(self, now: float) -> None:
        cutoff = now - self.ttl_seconds
        for k, ts in list(self._store.items()):
            if ts < cutoff:
                self._store.pop(k, None)


@dataclass
class _BufferedMessage:
    """One past message kept for backward replay when @ fires later."""

    ts: float
    body: str
    urls: list[str]
    has_card_hint: bool
    card_title: str | None
    raw_event: dict[str, Any]
    consumed: bool = False  # set True once an @ trigger has replayed this

    def has_processable_content(self) -> bool:
        """Truthy when this message has something the dispatcher can act on."""
        return bool(self.urls) or (self.has_card_hint and self.card_title is not None)


class DecisionEngine:
    """Stateful filter that turns notification events into trigger calls."""

    def __init__(
        self,
        target_groups: list[str],
        my_names: list[str],
        *,
        capture_mode: str = "filtered",
        dedup_ttl_seconds: float = DEDUP_TTL_SECONDS,
        at_context_ttl_seconds: float = AT_CONTEXT_TTL_SECONDS,
        lookback_ttl_seconds: float = LOOKBACK_TTL_SECONDS,
        plain_text_reply_chats: set[str] | None = None,
    ) -> None:
        self._target_groups: set[str] = set(target_groups)
        self._my_names: list[str] = list(my_names)
        self._capture_mode = capture_mode
        self._plain_text_reply_chats: set[str] = set(plain_text_reply_chats or ())
        self._dedup = _DedupCache(ttl_seconds=dedup_ttl_seconds)
        self._handler: TriggerHandler | None = None
        self._handler_lock = asyncio.Lock()
        # (group, sender) -> (timestamp, at_target_name): when someone @s us,
        # we remember it briefly so their next URL/card message also triggers.
        self._at_context: dict[tuple[str, str], tuple[float, str]] = {}
        self._at_context_ttl = at_context_ttl_seconds
        # (group, sender) -> [_BufferedMessage]: rolling buffer of every message
        # in target groups, used for backward replay when an @ arrives later.
        self._lookback_buffer: dict[tuple[str, str], list[_BufferedMessage]] = {}
        self._lookback_ttl = lookback_ttl_seconds
        # Pre-compile a single regex matching `@<name>` followed by a CJK-safe
        # word boundary. `\b` alone is unreliable for CJK names.
        names = [n for n in self._my_names if n]
        if names:
            self._at_re: re.Pattern[str] | None = re.compile(
                r"@(" + "|".join(re.escape(n) for n in names) + r")(?=\b|[^\w]|$)"
            )
        else:
            self._at_re = None

    def set_trigger_handler(self, handler: TriggerHandler) -> None:
        """Register the async callback invoked on every trigger-worthy message.

        Replaces any previously set handler.
        """
        self._handler = handler

    # ----------------------------------------------------------------- pipeline

    async def on_event(self, event: dict[str, Any]) -> None:
        """Generic dispatcher: routes ``kind`` to the right hook."""
        kind = event.get("kind")
        if kind == "notification.posted":
            await self.on_notification_posted(event)
        elif kind == "notification.removed":
            # Nothing to do today; reserve for future state-tracking.
            log.debug("decision.notification_removed", key=(event.get("data") or {}).get("key"))
        elif kind == "clipboard.changed":
            log.debug("decision.clipboard_changed")
        else:
            log.debug("decision.unknown_kind", kind=kind)

    async def on_notification_posted(self, event: dict[str, Any]) -> None:
        """Handle a single ``notification.posted`` event.

        When the APK extracted ``data.messages`` from EXTRA_MESSAGES
        (MessagingStyle), we process each per-message entry independently.
        That recovers the original N message bodies even when ``data.text``
        has been coalesced by WeChat into a "[N条]X: latest" summary that
        already lost the prior N-1 messages.

        When ``messages`` is empty (older APK or apps not using
        MessagingStyle), we fall back to the single-text path.
        """
        data = event.get("data") or {}
        messages = data.get("messages") or []
        # `_from_messages_expansion` marker keeps recursion bounded.
        if messages and not data.get("_from_messages_expansion"):
            log.debug(
                "decision.notification_posted.expand_messages",
                count=len(messages),
                key=data.get("key"),
            )
            for msg in messages:
                if not isinstance(msg, dict):
                    continue
                virt_text = (msg.get("text") or "").strip()
                if not virt_text:
                    continue
                sender = msg.get("sender")
                # Re-prefix with sender so the existing _split_sender logic
                # works unchanged (group notifications normally look like
                # "Kevin Yan: hello"). If the message body already starts with
                # the sender, leave it.
                if sender and not virt_text.startswith(sender):
                    virt_text = f"{sender}: {virt_text}"
                virt_data = {
                    **data,
                    "text": virt_text,
                    "messages": [],
                    "_from_messages_expansion": True,
                }
                virt_event = {**event, "data": virt_data}
                await self._on_notification_posted_single(virt_event)
            return
        await self._on_notification_posted_single(event)

    async def _on_notification_posted_single(self, event: dict[str, Any]) -> None:
        """Inner: process exactly one notification body (post-expansion)."""
        data = event.get("data") or {}
        title = data.get("title") or ""
        text = data.get("text") or ""
        key = data.get("key") or ""

        # Group/chat filter — bypassed in "all" capture mode.
        if self._capture_mode != "all" and title not in self._target_groups:
            log.debug("decision.skip.not_target", title=title)
            return

        sender, body = self._split_sender(text)
        urls = extract_urls(body)
        has_card_hint = (not urls) and self._contains_card_hint(body)
        card_title = self._extract_card_title(body) if has_card_hint else None

        # In "all" capture mode, we don't require an @-mention. Every message
        # with substantive content (URL or card title) gets dispatched. This
        # naturally covers private chats too — they have a contact name as
        # `title`, no group concept.
        if self._capture_mode == "all":
            await self._handle_all_mode(
                event=event,
                title=title,
                sender=sender,
                body=body,
                urls=urls,
                has_card_hint=has_card_hint,
                card_title=card_title,
                key=key,
                text=text,
            )
            return

        # Determine @-context: either the message has @<name> in it, or this
        # sender @-mentioned us recently in this same group (within TTL).
        at_match = self._match_at_me(text)
        from_context = False
        if at_match is None and sender is not None:
            at_match = self._lookup_at_context(title, sender)
            if at_match is not None:
                from_context = True

        # Always buffer every target-group message so a *future* @ can replay
        # it. Buffered AFTER the at_match decision (so the same message isn't
        # both a current trigger AND a backward-replay candidate).
        if sender is not None and at_match is None:
            self._buffer_message(
                title, sender,
                _BufferedMessage(
                    ts=time.monotonic(),
                    body=body,
                    urls=urls,
                    has_card_hint=has_card_hint,
                    card_title=card_title,
                    raw_event=event,
                ),
            )

        if at_match is None:
            log.debug("decision.skip.not_at_me", title=title)
            return

        # If THIS message is the @-mention itself (explicit @ in text), record
        # the context so a follow-up URL/card from the same sender still fires.
        if not from_context and sender is not None:
            self._record_at_context(title, sender, at_match)

        # Fire the current message's trigger (if not deduplicated).
        dedup_key = self._dedup_key(key, text)
        if self._dedup.seen(dedup_key):
            log.debug("decision.skip.dedup", title=title)
        else:
            current = TriggerEvent(
                group_name=title,
                sender=sender,
                message_text=body,
                urls=urls,
                at_target_name=at_match,
                raw_event=event,
                has_card_hint=has_card_hint,
                card_title=card_title,
            )
            log.info(
                "decision.trigger",
                group=title,
                sender=sender,
                url_count=len(urls),
                has_card_hint=has_card_hint,
                at=at_match,
                via_at_context=from_context,
            )
            await self._fire(current)

        # Backward replay: any unconsumed buffered messages from this sender
        # in the same group, within lookback TTL, that have processable content.
        if sender is not None:
            replay_count = await self._replay_lookback(title, sender, at_match)
            if replay_count:
                log.info(
                    "decision.lookback.replayed",
                    group=title,
                    sender=sender,
                    count=replay_count,
                )

    # ------------------------------------------------------------------ helpers

    def _match_at_me(self, text: str) -> str | None:
        # Group-wide @ mentions count as @me — explicit "everyone" sweep.
        for pat in _GROUP_AT_PATTERNS:
            if pat in text:
                return pat.lstrip("@")
        if self._at_re is None:
            return None
        m = self._at_re.search(text)
        return m.group(1) if m else None

    @staticmethod
    def _extract_card_title(text: str) -> str | None:
        """Pull the article title out of a "[链接] <title>" notification body."""
        m = _LINK_TITLE_RE.search(text)
        if not m:
            return None
        title = m.group("title").strip()
        # Defensive: drop trailing ellipsis WeChat sometimes appends
        return title.rstrip("…").rstrip(".") or None

    def _record_at_context(self, group: str, sender: str, at_target: str) -> None:
        """Remember that ``sender`` @-mentioned us in ``group`` so a follow-up
        URL/card message from the same sender still triggers."""
        self._at_context[(group, sender)] = (time.monotonic(), at_target)

    def _lookup_at_context(self, group: str, sender: str) -> str | None:
        """Return the at_target_name if ``sender`` recently @-mentioned us in
        ``group`` (within ``_at_context_ttl``). None otherwise.

        Opportunistically evicts any expired entries to keep the dict bounded.
        """
        now = time.monotonic()
        # Evict expired entries (cheap, dict is small in practice).
        cutoff = now - self._at_context_ttl
        expired = [k for k, (ts, _) in self._at_context.items() if ts < cutoff]
        for k in expired:
            self._at_context.pop(k, None)

        entry = self._at_context.get((group, sender))
        if entry is None:
            return None
        ts, at_target = entry
        if (now - ts) >= self._at_context_ttl:
            return None
        return at_target

    async def _handle_all_mode(
        self,
        *,
        event: dict[str, Any],
        title: str,
        sender: str | None,
        body: str,
        urls: list[str],
        has_card_hint: bool,
        card_title: str | None,
        key: str,
        text: str,
    ) -> None:
        """Wildcard mode: fire on every message with substantive content,
        regardless of group whitelist or @ mention.

        "Substantive content" = at least one URL OR a card hint with a title.
        Plain text/sticker messages still get dropped to keep noise out of the
        knowledge base — except for plain-text DMs in
        ``plain_text_reply_chats``, which fire a separate ``plain_text=True``
        trigger so the auto-reply pipeline can respond conversationally.
        """
        if not urls and not (has_card_hint and card_title):
            # Plain-text DM auto-reply branch: only for whitelisted private
            # chats. Group plain text is intentionally still dropped (the
            # @Bot ±60s lookahead is a separate P2 task).
            is_plain_text_dm = (
                bool(self._plain_text_reply_chats)
                and title in self._plain_text_reply_chats
                and not has_card_hint  # exclude [图片] / [视频] / 小程序 etc.
                and bool(body.strip())
                # DM heuristic: WeChat DMs don't carry a "Name: msg" prefix,
                # so _split_sender returns sender=None. Group messages have
                # a parsed sender that differs from title.
                and (sender is None or sender == title)
            )
            if is_plain_text_dm:
                dedup_key = self._dedup_key(key, text)
                if self._dedup.seen(dedup_key):
                    log.debug("decision.skip.dedup_plain_text", title=title)
                    return
                at_target = self._my_names[0] if self._my_names else "*all*"
                trig = TriggerEvent(
                    group_name=title,
                    sender=sender,
                    message_text=body,
                    urls=[],
                    at_target_name=at_target,
                    raw_event=event,
                    has_card_hint=False,
                    card_title=None,
                    plain_text=True,
                )
                log.info(
                    "decision.trigger",
                    group=title,
                    sender=sender,
                    mode="all-plain-text-dm",
                )
                await self._fire(trig)
                return
            log.debug("decision.skip.no_content", title=title)
            return

        # Dedup: same chat + same text within 30s collapses to one trigger.
        dedup_key = self._dedup_key(key, text)
        if self._dedup.seen(dedup_key):
            log.debug("decision.skip.dedup_all", title=title)
            return

        # Synthesize an at_target_name even when there's no @ — pick the first
        # configured my_name as a stable label, or "*all*" if none configured.
        at_target = self._my_names[0] if self._my_names else "*all*"

        trig = TriggerEvent(
            group_name=title,
            sender=sender,
            message_text=body,
            urls=urls,
            at_target_name=at_target,
            raw_event=event,
            has_card_hint=has_card_hint,
            card_title=card_title,
        )
        log.info(
            "decision.trigger",
            group=title,
            sender=sender,
            url_count=len(urls),
            has_card_hint=has_card_hint,
            mode="all",
        )
        await self._fire(trig)

    async def _fire(self, trig: TriggerEvent) -> None:
        """Invoke the registered trigger handler under the engine lock."""
        handler = self._handler
        if handler is None:
            log.warning("decision.no_trigger_handler")
            return
        async with self._handler_lock:
            try:
                await handler(trig)
            except Exception:
                log.exception("decision.handler_error", group=trig.group_name)

    def _buffer_message(
        self, group: str, sender: str, msg: _BufferedMessage
    ) -> None:
        """Append a message to the per-(group, sender) lookback buffer."""
        bucket = self._lookback_buffer.setdefault((group, sender), [])
        bucket.append(msg)
        # Evict expired entries while we're here.
        cutoff = time.monotonic() - self._lookback_ttl
        bucket[:] = [m for m in bucket if m.ts >= cutoff]
        if len(bucket) > LOOKBACK_BUFFER_PER_SENDER_MAX:
            # Drop the oldest. Cheap O(N) since N is bounded.
            del bucket[: len(bucket) - LOOKBACK_BUFFER_PER_SENDER_MAX]

    async def _replay_lookback(
        self, group: str, sender: str, at_target: str
    ) -> int:
        """Fire trigger for any buffered messages from ``sender`` in ``group``
        that have processable content and haven't been consumed yet.

        Returns the number of messages replayed.
        """
        bucket = self._lookback_buffer.get((group, sender))
        if not bucket:
            return 0
        cutoff = time.monotonic() - self._lookback_ttl
        replayed = 0
        for msg in bucket:
            if msg.ts < cutoff:
                continue
            if msg.consumed:
                continue
            if not msg.has_processable_content():
                # No URL or card title — nothing to dispatch on. Mark consumed
                # so we don't keep re-checking it on subsequent @s.
                msg.consumed = True
                continue
            trig = TriggerEvent(
                group_name=group,
                sender=sender,
                message_text=msg.body,
                urls=msg.urls,
                at_target_name=at_target,
                raw_event=msg.raw_event,
                has_card_hint=msg.has_card_hint,
                card_title=msg.card_title,
            )
            log.info(
                "decision.trigger.lookback",
                group=group,
                sender=sender,
                age_seconds=round(time.monotonic() - msg.ts, 1),
                url_count=len(msg.urls),
                has_card_hint=msg.has_card_hint,
                card_title=msg.card_title,
            )
            await self._fire(trig)
            msg.consumed = True
            replayed += 1
        # Trim consumed/expired now that we've iterated.
        bucket[:] = [m for m in bucket if m.ts >= cutoff and not m.consumed]
        return replayed

    @staticmethod
    def _dedup_key(key: str, text: str) -> str:
        h = hashlib.sha256()
        h.update(key.encode("utf-8"))
        h.update(b"\x00")
        h.update(text.encode("utf-8"))
        return h.hexdigest()

    @staticmethod
    def _split_sender(text: str) -> tuple[str | None, str]:
        stripped = _COUNT_PREFIX_RE.sub("", text, count=1).lstrip()
        m = _SENDER_RE.match(stripped)
        if not m:
            return None, stripped
        sender = m.group("sender").strip()
        body = m.group("body").strip()
        # Reject "senders" that look like sentences (commas, long, etc).
        # Spaces are allowed because English names commonly contain them.
        if len(sender) > 32 or any(ch in sender for ch in ("，", "。", "！", "？")):
            return None, stripped
        return sender, body

    @staticmethod
    def _contains_card_hint(text: str) -> bool:
        return any(marker in text for marker in _CARD_HINT_MARKERS)


def extract_urls(text: str) -> list[str]:
    """Return all URLs found in ``text``, deduplicated, in first-seen order."""
    seen: set[str] = set()
    out: list[str] = []
    for m in _URL_RE.finditer(text):
        url = m.group("url")
        # Strip trailing punctuation that the regex didn't catch (e.g. "url.").
        url = url.rstrip(".,;:!?")
        if url and url not in seen:
            seen.add(url)
            out.append(url)
    return out
