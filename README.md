# wechat-link-bot

A WeChat group monitor that captures `@me` messages from selected groups, extracts links, and hands them off to a downstream agent (Hermes / Claude Code) for content summarization and Obsidian ingestion.

**Status: MVP scaffolding.** Wire protocol frozen. APK skeleton + Mac orchestrator + vision module are being built in parallel and will be integrated.

## Architecture

```
┌────────────────── 三星 Z Flip5 (Android 13) ──────────────────┐
│                                                                │
│  Companion APK (com.yanxu.wxbot.bridge)                        │
│  ├─ NotificationListenerService                                │
│  │     captures every onNotificationPosted from com.tencent.mm │
│  │     (avoids the dumpsys-coalescing-loss problem)            │
│  ├─ ClipboardManager.OnPrimaryClipChangedListener              │
│  ├─ OkHttp WebSocket client → Mac orchestrator                 │
│  └─ PendingIntent cache → enables "open_chat" command          │
│                                                                │
└──────────────────────────┬─────────────────────────────────────┘
                           │ WebSocket (LAN, port 9876)
                           │ JSON envelopes
                           │ See docs/PROTOCOL.md
┌──────────────────────────▼─────────────────────────────────────┐
│  Mac Orchestrator (Python 3.11+, uv)                           │
│                                                                │
│  ├─ ws_server.py       : WebSocket server (auth, routing)      │
│  ├─ decision.py        : target groups / @ detection / dedup   │
│  ├─ adb.py             : ADB driver (screencap, input)         │
│  ├─ vision/            : OCR (EasyOCR) + card detection (cv2)  │
│  │   └─ sogou.py       : 搜狗微信搜索 → article URL             │
│  ├─ hermes_bridge.py   : hands URL to downstream agent (stub)  │
│  └─ main.py            : entry point                           │
└────────────────────────────────────────────────────────────────┘
```

## What's in scope (MVP)

- [x] Capture every WeChat notification in real-time (via NotificationListener, not polling)
- [x] Identify target groups by name match, identify @-mention in message text
- [x] Extract plain-text URLs from notification text directly (no card processing needed)
- [ ] For 公众号文章卡片: ADB-driven screencap → OCR title → 搜狗微信搜索 → article URL
- [ ] Plain text links (xhslink, http://...) handled inline, no card flow
- [ ] Hand off URL to downstream summarization agent

## What's out of scope (MVP)

- Image messages (`[图片]` notifications): defer to user manual handling for now
- Voice messages: same
- Reply / send messages back to WeChat: not part of this MVP
- Anti-detection randomization: low frequency makes risk negligible
- Multi-device support: single phone

## Repository layout

```
wechat-link-bot/
├── README.md              ← this file
├── docs/
│   └── PROTOCOL.md        ← APK ↔ Mac wire protocol (canonical contract)
├── apk/                   ← Android Studio project (Kotlin)
├── orchestrator/          ← Python uv project
│   ├── pyproject.toml
│   ├── config.example.yaml
│   └── src/wxbot/
└── scripts/
    ├── install_apk.sh
    └── run_orchestrator.sh
```

## Building and running

### Phone side (APK)

Requires: Android Studio with SDK 34, USB-debugging-enabled phone connected.

```bash
cd apk
./gradlew assembleDebug
adb install -r app/build/outputs/apk/debug/app-debug.apk
```

After install, on phone:
1. Open the app once → set Mac orchestrator address (e.g. `192.168.1.100:9876`) and `auth_token`
2. Settings → Apps → Special access → **Notification access** → enable for "wxbot bridge"
3. Pull notification panel — you should see "wxbot bridge: connected" foreground notification

### Mac side (orchestrator)

Requires: Python 3.11+, uv installed.

```bash
cd orchestrator
cp config.example.yaml config.yaml
# Edit config.yaml: target_groups, my_names, auth_token
uv sync
uv run python -m wxbot
```

The orchestrator binds to `0.0.0.0:9876` and waits for the APK to connect.

## Configuration (`orchestrator/config.yaml`)

```yaml
auth_token: "set-this-to-something-random"

target_groups:
  - "Bro，AI is coming"   # exact match against notification.title
  - "Group B"

my_names:                  # any of these in message text counts as @me
  - "Bot"
  - "Kevin"
  - "凯文"

server:
  host: "0.0.0.0"
  port: 9876

vision:
  ocr_lang: ["ch_sim", "en"]

hermes:
  inbox_path: "~/Documents/wxbot-inbox"
```

## See also

- `docs/PROTOCOL.md` — wire protocol between APK and orchestrator
