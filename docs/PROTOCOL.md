# Wire Protocol — Companion APK ↔ Mac Orchestrator

This document is the **canonical contract** between the Android companion APK
and the Mac orchestrator. All implementations must conform to it.

## Transport

- **Channel**: WebSocket over plain TCP (LAN only)
- **Direction of connection**: APK is the client, Mac is the server
- **Default endpoint**: `ws://<mac-host>:9876/`
- **Encoding**: Each WebSocket text frame = one JSON message
- **Reconnection**: APK retries with exponential backoff: 1s, 2s, 5s, 10s, 30s (capped). On every reconnect, APK MUST re-send `hello` event before any other event.

## Authentication

LAN trust is established via a pre-shared token configured on both sides.

- Mac orchestrator has `auth_token` in `config.yaml`
- APK has `auth_token` in SharedPreferences (set via Settings UI)
- The first frame APK sends on every connection is the `hello` event, which includes `auth_token`
- If token mismatch, Mac sends a `hello.rejected` response and closes the socket

## Message Envelope

Every message is a JSON object with these required fields:

```json
{
  "id": "<uuidv4 string>",
  "type": "event" | "request" | "response",
  "ts_ms": 1777107816232
}
```

Additional fields depend on `type`.

---

## APK → Mac: Events

Events do not expect a response. They are fire-and-forget.

### `hello` (sent on every connect, FIRST)

```json
{
  "id": "...",
  "type": "event",
  "kind": "hello",
  "ts_ms": 1777107816232,
  "data": {
    "auth_token": "shared-secret-string",
    "device_model": "SM-F731U",
    "android_version": "13",
    "apk_version": "0.1.0"
  }
}
```

Mac responds with a synthetic `hello.ack` response (id matches hello.id):

```json
{
  "id": "<same as hello>",
  "type": "response",
  "ok": true,
  "data": { "server_version": "0.1.0" }
}
```

If `ok=false`, APK closes the socket and stops reconnecting until restarted.

### `notification.posted`

Sent on every `NotificationListenerService.onNotificationPosted` for the configured packages (default: `com.tencent.mm`).

```json
{
  "id": "...",
  "type": "event",
  "kind": "notification.posted",
  "ts_ms": 1777107816232,
  "data": {
    "key": "0|com.tencent.mm|-1314398918|null|10360",
    "package": "com.tencent.mm",
    "post_time_ms": 1777107816232,
    "title": "Bro，AI is coming",
    "text": "[5条]Kevin Yan: @Bot 看看这个内容：https://...",
    "ticker": "Kevin Yan: @Bot ...",
    "sub_text": null,
    "channel_id": "message_channel_new_id",
    "category": "msg",
    "number": 5,
    "extras_keys": ["android.title", "android.text", "android.bigText", ...],
    "messages": [
      { "text": "看看这个", "time_ms": 1777107814000, "sender": "Kevin Yan" },
      { "text": "https://mp.weixin.qq.com/s/abc", "time_ms": 1777107816000, "sender": "Kevin Yan" }
    ]
  }
}
```

Notes:
- `text` comes from `extras.getString(Notification.EXTRA_TEXT)`. If null, fall back to `bigText`, then `tickerText`.
- WeChat coalesces multiple messages from the same chat under one `key`. The APK MUST forward EVERY `onNotificationPosted` call (including updates), not just the latest, to avoid the polling-loss problem.
- `messages` is extracted from `Notification.EXTRA_MESSAGES` (NotificationCompat.MessagingStyle). When non-empty, it preserves each per-message body in the chat thread — even when WeChat coalesces them under one key and `text` only shows the aggregate `[N条]X: latest` summary. Empty array if the source app does not use MessagingStyle. Orchestrator prefers `messages` for trigger expansion when non-empty (each entry becomes its own decision-engine pass).
- Each entry in `messages`: `text` is required; `time_ms` is the message epoch in ms (may be `null`); `sender` is the display name from the bundled `Person` (`null` for self-sent messages or pre-Person APIs).
- **Cold-start replay**: when `NotificationListenerService.onListenerConnected` fires (after APK boot / system rebind / user re-enabling notification access), the APK additionally replays every active notification in `watchedPackages` (filtered by `postTime` within the last 6 h, capped at the most recent 50, paced 100 ms each) as a synthetic `notification.posted` event. Receivers should rely on their own dedup (we recommend `(key, text)` hash with 30s TTL) since the same notification may then be delivered twice (once on cold-start replay, once on the next live `onNotificationPosted`).

### `notification.removed`

```json
{
  "id": "...",
  "type": "event",
  "kind": "notification.removed",
  "ts_ms": 1777107816232,
  "data": { "key": "0|com.tencent.mm|-1314398918|null|10360" }
}
```

### `clipboard.changed`

Sent when `ClipboardManager.OnPrimaryClipChangedListener` fires AND the clip is text. APK MUST debounce: if same text was sent within last 500ms, drop the duplicate.

```json
{
  "id": "...",
  "type": "event",
  "kind": "clipboard.changed",
  "ts_ms": 1777107816232,
  "data": {
    "text": "https://mp.weixin.qq.com/s/abcdef",
    "label": null
  }
}
```

---

## Mac → APK: Requests (with responses)

### `ping`

```json
{
  "id": "...",
  "type": "request",
  "cmd": "ping",
  "ts_ms": 1777107816232,
  "args": {}
}
```

Response:

```json
{
  "id": "...",
  "type": "response",
  "ok": true,
  "ts_ms": 1777107816300,
  "data": { "uptime_ms": 12345 }
}
```

### `open_chat`

Triggers the `PendingIntent` stored from a prior `notification.posted` event. The APK keeps a small in-memory cache mapping `key` → `PendingIntent` (cache size: last 50 keys).

```json
{
  "id": "...",
  "type": "request",
  "cmd": "open_chat",
  "ts_ms": 1777107816232,
  "args": { "key": "0|com.tencent.mm|-1314398918|null|10360" }
}
```

Response on success:

```json
{
  "id": "...",
  "type": "response",
  "ok": true,
  "ts_ms": 1777107816300,
  "data": null
}
```

Response on failure:

```json
{
  "id": "...",
  "type": "response",
  "ok": false,
  "error": { "code": "key_not_found" | "pending_intent_canceled", "message": "..." }
}
```

### `send_text_to_chat`

Combo of `open_chat` + automated text injection + send-button tap, executed
entirely on the APK via the `WxbotAccessibilityService`. Bypasses Android 13
BAL kills of `PendingIntent`-launched Activities when the screen is dim,
because the AccessibilityService operates on the live AccessibilityNodeInfo
tree without needing the launched app to take focus.

```json
{
  "id": "...",
  "type": "request",
  "cmd": "send_text_to_chat",
  "ts_ms": 1777107816232,
  "args": {
    "key": "0|com.tencent.mm|-1314398918|null|10360",
    "text": "已收录到 X Lab 知识库 ✓"
  }
}
```

Behavior on the APK side (in this exact order):

1. Look up `args.key` in the `PendingIntentCache`. Reply with
   `key_not_found` if missing.
2. Fire the cached PendingIntent (`pi.send(ctx, 0, fillIn)` — same as
   `open_chat`). Reply with `pending_intent_canceled` if the PI raised
   `CanceledException`.
3. Wait ~1.1 s for ChattingMainUI to render its input pane.
4. Look up `WxbotAccessibilityService.instance`. If null (the user has
   not granted Accessibility access in Settings), reply with
   `accessibility_not_enabled`.
5. Call `service.sendTextToCurrentChat(args.text)`, which BFS-walks
   `rootInActiveWindow` for an editable `EditText`, performs
   `ACTION_SET_TEXT`, then BFS-walks again for a clickable node whose
   `text` or `contentDescription` matches `"发送"` (or `"Send"` for
   non-zh-CN locales) and performs `ACTION_CLICK`.
6. On success reply `ok=true` with `data: { ok: true }`. On any node
   lookup or action failure reply with `node_not_found`.

Response on success:

```json
{
  "id": "...",
  "type": "response",
  "ok": true,
  "ts_ms": 1777107816300,
  "data": { "ok": true }
}
```

Response on failure:

```json
{
  "id": "...",
  "type": "response",
  "ok": false,
  "error": {
    "code": "accessibility_not_enabled" | "node_not_found" |
            "key_not_found" | "pending_intent_canceled",
    "message": "..."
  }
}
```

Limits (also documented in `docs/REPLY_DESIGN.md`):

- The screen must be ON. `rootInActiveWindow` returns null when the panel
  is asleep / folded; that surfaces as `node_not_found`. scrcpy holding
  a wake-lock remains the workaround until we add a `setShowWhenLocked`
  + keyguard-dismiss pre-step.
- The send-button match relies on the visible label. Default WeChat
  (`zh-CN`) is `"发送"`; we accept `"Send"` as a fallback. Other locales
  will need additional candidates.
- WeChat doesn't expose stable view-id-resource-names for the chat input,
  so we identify it by `isEditable` + `EditText` className. A WeChat
  redesign that swaps the EditText for a custom view without forwarding
  `isEditable` will require a selector update.

### `fetch_via_webview`

Renders `args.url` in a real Android WebView (via `WebViewFetcher.kt`) and
returns the resulting HTML to the orchestrator. Used as a fallback for
mp.weixin signed share URLs that the Mac-side curl path consistently gets
the 32 KB error/challenge page for: a real Android WebView executes
mp.weixin's JS challenge and carries the right cookies, so the second
attempt usually returns the full article (200–700 KB).

```json
{
  "id": "...",
  "type": "request",
  "cmd": "fetch_via_webview",
  "ts_ms": 1777107816232,
  "args": {
    "url": "https://mp.weixin.qq.com/s/...?timestamp=...&signature=...",
    "timeout_ms": 25000
  }
}
```

`args.timeout_ms` is optional (default 25000 on the APK side).

Response on success:

```json
{
  "id": "...",
  "type": "response",
  "ok": true,
  "ts_ms": 1777107816300,
  "data": {
    "html": "<!doctype html><html ...> ... </html>",
    "final_url": "https://mp.weixin.qq.com/s/abc"
  }
}
```

Response on failure (codes: `fetch_failed`, `timeout`):

```json
{
  "id": "...",
  "type": "response",
  "ok": false,
  "error": { "code": "timeout", "message": "WebView load timed out after 25000ms" }
}
```

Notes:
- The HTML payload is the WebView's `document.documentElement.outerHTML`
  captured ~1.5 s after `onPageFinished` to let lazy-loaded body content
  populate. Frames may carry several hundred KB of UTF-8 text — well within
  WebSocket text-frame limits but callers should expect larger-than-usual
  responses.
- The APK MUST use the same User-Agent as the Mac-side curl path
  (WeChat in-app browser UA) so mp.weixin's per-UA fingerprint stays
  consistent — what differs is the JS execution + cookie chain.
- This endpoint is invoked only by the Mac-side `obsidian_writer` /
  `fetchers.mp_weixin` fallback when curl returns the throttle page; it is
  not in the hot path of every notification.

### `get_clipboard`

Returns the current clipboard text. May return `null` data if clipboard is empty or non-text.

```json
{
  "id": "...",
  "type": "request",
  "cmd": "get_clipboard",
  "ts_ms": 1777107816232,
  "args": {}
}
```

Response:

```json
{
  "id": "...",
  "type": "response",
  "ok": true,
  "ts_ms": 1777107816300,
  "data": { "text": "https://...", "label": null }
}
```

---

## Error Codes

| code | meaning |
|------|---------|
| `auth_failed` | hello.auth_token mismatch |
| `key_not_found` | open_chat key not in PendingIntent cache |
| `pending_intent_canceled` | the cached PendingIntent was canceled by the source app |
| `clipboard_empty` | clipboard has no text |
| `accessibility_not_enabled` | send_text_to_chat: WxbotAccessibilityService not bound (user must grant Accessibility access) |
| `node_not_found` | send_text_to_chat: input field or send button not located in active window (screen off / layout / locale) |
| `fetch_failed` | fetch_via_webview: WebView load failed (network error, HTML extract failure) |
| `timeout` | fetch_via_webview: WebView did not finish loading within the requested timeout |
| `internal` | unhandled exception on APK side |

---

## Versioning

- Protocol version is implicit and tied to `apk_version` / `server_version`
- Breaking changes require bumping both sides
- For MVP (0.1.x), no compatibility guarantees across versions

---

## Reference: full session example

```
APK → Mac : { "kind": "hello", "data": { "auth_token": "secret123", ... } }
Mac → APK : { "type": "response", "ok": true, "data": { "server_version": "0.1.0" } }
APK → Mac : { "kind": "notification.posted", "data": { "key": "K1", "title": "Bro，AI is coming", "text": "[1条]Kevin: @Bot https://example.com" } }
Mac → APK : { "cmd": "open_chat", "args": { "key": "K1" } }
APK → Mac : { "type": "response", "ok": true, "data": null }
APK → Mac : { "kind": "clipboard.changed", "data": { "text": "https://mp.weixin.qq.com/s/abc" } }
```
