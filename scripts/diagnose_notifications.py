#!/usr/bin/env python3
"""Notification-pipeline integrity diagnosis.

Answers the question "are we losing messages when WeChat coalesces multiple
new chats under one notification?"

Reads ~/Documents/wxbot-inbox/inbox.jsonl and reports:

  - How many records have a coalesced "[N条]" prefix (means the source
    notification packed multiple bodies — if our APK isn't on the
    EXTRA_MESSAGES code path, all but the latest are lost).
  - Distribution of N (how many messages WeChat coalesced per notification).
  - Whether any record's raw event carries the new ``messages`` array (means
    APK + Mac sides both have the EXTRA_MESSAGES extraction wired).
  - Per-(group, sender) message rate so you can spot bursts that the bot
    might not be keeping up with.

Run:
    python3 scripts/diagnose_notifications.py [path-to-inbox.jsonl]
"""
from __future__ import annotations

import json
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

_COUNT_PREFIX_RE = re.compile(r"\[(\d+)条\]")


def main(argv: list[str]) -> int:
    path = (
        Path(argv[1]).expanduser()
        if len(argv) > 1
        else Path("~/Documents/wxbot-inbox/inbox.jsonl").expanduser()
    )
    if not path.exists():
        print(f"error: {path} not found", file=sys.stderr)
        return 1

    total = 0
    coalesced = 0
    coalesced_n: Counter[int] = Counter()
    has_messages_field = 0
    per_chat: dict[tuple[str, str], list[datetime]] = defaultdict(list)
    parse_errors = 0

    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                parse_errors += 1
                continue
            total += 1

            ctx = rec.get("context") or {}
            msg_text = ctx.get("message_text") or ""
            m = _COUNT_PREFIX_RE.search(msg_text)
            if m:
                coalesced += 1
                coalesced_n[int(m.group(1))] += 1

            # The newer raw_event path may carry messages[] — inbox.jsonl
            # doesn't currently include raw_event, but if a future change
            # flows it through we'll spot it here.
            if "raw_event" in rec or "messages" in (rec.get("data") or {}):
                has_messages_field += 1

            ts = rec.get("ts")
            if ts:
                try:
                    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                    group = (ctx.get("group") or "").strip() or "(unknown)"
                    sender = (ctx.get("sender") or "").strip() or "(unknown)"
                    per_chat[(group, sender)].append(dt)
                except ValueError:
                    pass

    print(f"=== inbox: {path}")
    print(f"records:           {total}")
    print(f"parse errors:      {parse_errors}")
    print(f"coalesced ([N条]): {coalesced} ({_pct(coalesced, total)})")
    if coalesced_n:
        print("coalesce N distribution:")
        for n in sorted(coalesced_n):
            bar = "#" * coalesced_n[n]
            print(f"  N={n:2d}  count={coalesced_n[n]:3d}  {bar}")
        # The lost-messages estimate. For each [N条] record we observed only
        # the latest; the prior N-1 originals were never sent through.
        lost = sum((n - 1) * cnt for n, cnt in coalesced_n.items())
        print(f"estimated lost message bodies (pre-MessagingStyle): {lost}")
    print(f"records carrying messages[]: {has_messages_field}")
    if has_messages_field == 0 and total > 0:
        print(
            "  → no inbox record carries the per-message array yet. After APK "
            "rebuild + redeploy, new captures will include EXTRA_MESSAGES; older "
            "lines stay as-is."
        )

    # Burst detection: find any 60-second window where one (group, sender)
    # produced >=3 records — that's where a coalesced notification is most
    # likely to have eaten messages.
    print()
    print("=== bursts (≥3 records in any 60s window per (group, sender)) ===")
    bursts_found = 0
    for (group, sender), times in per_chat.items():
        times.sort()
        for i in range(len(times) - 2):
            window = [t for t in times[i:] if t - times[i] <= timedelta(seconds=60)]
            if len(window) >= 3:
                print(
                    f"  group={group!r} sender={sender!r}  "
                    f"{len(window)} records starting {times[i].astimezone().isoformat(timespec='seconds')}"
                )
                bursts_found += 1
                break  # one report per (group, sender) is enough
    if not bursts_found:
        print("  (none — bot is keeping up so far)")

    print()
    print("=== interpretation ===")
    if coalesced == 0 and total > 0:
        print("✓ no coalesced notifications observed yet — single-message bodies "
              "all came through cleanly.")
    elif coalesced > 0:
        print("⚠ coalesced records present. Until the APK extracts EXTRA_MESSAGES "
              "(NotificationCompat.MessagingStyle), only the latest message in "
              "each coalesced notification is captured; the prior N-1 bodies are "
              "lost.")
        print("  Mitigation already wired: NotifyService now reads EXTRA_MESSAGES, "
              "decision engine expands per-message bodies. Rebuild + reinstall the "
              "APK to pick up the change (./scripts/install_apk.sh).")
    return 0


def _pct(n: int, total: int) -> str:
    if total == 0:
        return "0.0%"
    return f"{100.0 * n / total:.1f}%"


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
