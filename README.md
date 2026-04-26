# wechat-link-bot

A WeChat notification monitor: every link / 公众号文章 / 抖音 / 小红书 / YouTube share that
hits the user's phone is captured, fetched, summarized (Anthropic Claude Opus), and
written into an Obsidian vault as a structured Markdown clipping.

The phone-side companion APK reads notifications via `NotificationListenerService` (so
WeChat's coalesced-notification message loss doesn't apply); the Mac orchestrator
runs the fetch/summarize/write pipeline and exposes a small CLI for batch refresh
and active reply.

## Features

- **Realtime capture** of every WeChat notification (`NotificationListenerService`,
  not `dumpsys` polling) — including each individual message inside a coalesced
  `[N条]` notification, via `NotificationCompat.MessagingStyle` extraction.
- **Multi-source fetching** with automatic per-host routing:
  - 公众号 articles (`mp.weixin.qq.com`) — full-body fetch via WeChat UA + curl.
  - YouTube — title via oembed, transcript via `youtube-transcript-api`.
  - 抖音 — `RENDER_DATA` JSON extraction.
  - 小红书 — `__INITIAL_STATE__` extraction.
- **Sogou reverse-lookup** for 公众号 cards that arrive without a URL (resolves
  notification title → canonical permalink).
- **Anthropic Claude Opus summarization** through the user's private proxy
  (5-bullet summary, 1500 max tokens).
- **Obsidian writer** with stable frontmatter (`source` / `原作者` / `分享人` /
  `captured_at` / `status`) under `<vault>/_Message_Bot/<YY-MM-DD>/<title>.md`.
- **24h cross-day deduplication** — same canonical URL inside 24 h won't generate
  a second clipping (audit JSONL is still written).
- **Sensitive-keyword routing** — messages mentioning configurable keywords (HR /
  合同 / 客户 / 内部 / 私 by default) get routed to a separate Inner-Library vault.
- **Active reply MVP** — `wxbot reply --text "..."` injects text into the chat
  currently open on the phone (clipboard-paste or ADBKeyBoard IME).
- **Pending-manual recovery** — when mp.weixin's per-URL throttling blocks the
  auto fetch, a skeleton doc is written with `status: pending-manual`; user pastes
  a fresh canonical permalink and runs `wxbot refresh` (or `refresh-all-pending`
  in batch).

## Architecture

```
┌────────────────── 三星 Z Flip5 (Android 13) ──────────────────┐
│                                                                │
│  Companion APK (com.yanxu.wxbot.bridge)                        │
│  ├─ NotificationListenerService (+ MessagingStyle extraction)  │
│  ├─ ClipboardManager.OnPrimaryClipChangedListener              │
│  ├─ OkHttp WebSocket client → Mac orchestrator                 │
│  └─ PendingIntent cache → enables "open_chat" command          │
│                                                                │
└──────────────────────────┬─────────────────────────────────────┘
                           │ WebSocket (LAN, port 9876)
                           │ JSON envelopes — see docs/PROTOCOL.md
┌──────────────────────────▼─────────────────────────────────────┐
│  Mac Orchestrator (Python 3.11+, uv)                           │
│                                                                │
│  ├─ ws_server.py       : WebSocket server (auth, routing)      │
│  ├─ decision.py        : capture filter, per-message expansion │
│  ├─ fetchers/          : mp_weixin / youtube / douyin / xhs    │
│  ├─ obsidian_writer.py : fetch + summarize + frontmatter write │
│  ├─ dedup.py           : 24h URL-key dedup                     │
│  ├─ reply.py           : active reply (clipboard / ADBKeyBoard)│
│  ├─ vision/sogou.py    : 搜狗微信 反查 (card → URL)             │
│  ├─ vision/{ocr,card}  : EasyOCR + cv2 (lazy, optional)        │
│  └─ main.py            : CLI entrypoint                        │
└────────────────────────────────────────────────────────────────┘
```

## Quick start

### Phone side (APK)

Requires: Android Studio with SDK 34, USB-debugging-enabled phone connected.

```bash
cd apk
./gradlew assembleDebug
adb install -r app/build/outputs/apk/debug/app-debug.apk
```

After install, on phone:
1. Open the app once → set Mac orchestrator address (e.g. `127.0.0.1:9876` over
   `adb reverse`, or `192.168.x.x:9876` over LAN) and `auth_token`.
2. Settings → Apps → Special access → **Notification access** → enable for
   "wxbot bridge".
3. Pull notification panel — you should see "wxbot bridge: connected".

### Mac side (orchestrator)

Requires: Python 3.11+, [uv](https://github.com/astral-sh/uv).

```bash
cd orchestrator
cp config.example.yaml config.yaml
# Edit config.yaml: auth_token, my_names, hermes.obsidian_vault, ...
uv sync
uv run python -m wxbot --config config.yaml
```

The orchestrator binds to `0.0.0.0:9876` and waits for the APK to connect.

For the canonical run command (loads `.env` for `ANTHROPIC_AUTH_TOKEN` and pins
`PYTHONPATH`), use `scripts/run_orchestrator.sh`.

## CLI

`python -m wxbot` is a Click group. Without a subcommand it runs the orchestrator
(unchanged from before). Subcommands:

| Command | What it does |
|---|---|
| `wxbot` (no subcommand) | Run the orchestrator (WS server + decision engine). |
| `wxbot refresh <md-path>` | Re-fetch + re-summarize one capture doc by its `source:` URL. Preserves `created`, `captured_at`, and the user's `## 我的笔记` block. |
| `wxbot refresh-all-pending [VAULT]` | Scan a vault for every `status: pending-manual` doc and refresh in batch. Falls back to `hermes.obsidian_vault` from config. `--dry-run` lists candidates. |
| `wxbot reply --text "..."` | Inject text into whichever chat is currently open on the phone. Requires coords from `config.yaml::reply` to be calibrated. See [docs/REPLY_SETUP.md](docs/REPLY_SETUP.md). |

All subcommands accept the global `--config <path>` and `-v`/`--verbose` flags.

## Configuration (`orchestrator/config.yaml`)

Key sections (full example: `config.example.yaml`):

```yaml
auth_token: "set-this-to-something-random"

# "all"  : capture every notification carrying URL / card hint (default).
# "filtered": only capture target_groups + my_names @-mentions.
capture_mode: "all"
target_groups: ["..."]   # only used when capture_mode == "filtered"
my_names: ["Bot", "Kevin", "凯文"]

server:
  host: "0.0.0.0"
  port: 9876

hermes:
  inbox_path: "~/Documents/wxbot-inbox"
  obsidian_vault: "~/Workspaces/X_Lab_Library"
  obsidian_subfolder: "_Message_Bot"
  summarize: true

  # Optional: route messages containing sensitive_keywords to a separate vault.
  inner_obsidian_vault: "~/Workspaces/Inner-Library"
  inner_obsidian_subfolder: "03-AI日报"
  sensitive_keywords: ["HR", "合同", "客户", "内部", "私"]

# Used only by `wxbot reply` (see docs/REPLY_SETUP.md).
reply:
  method: "clipboard"        # or "adbkeyboard"
  input_field_xy: [540, 2100]
  paste_button_offset: [0, -150]
  send_button_xy: [1000, 2100]
  gesture_delay_ms: 350
```

## Sources supported

| Source | Path | Notes / limits |
|---|---|---|
| `mp.weixin.qq.com` | `fetchers/mp_weixin.py` | Full body via curl + WeChat UA + `shell=True`. Per-URL anti-scrape happens; falls back to `pending-manual` skeleton. |
| YouTube | `fetchers/youtube.py` | Title from oembed; transcript via `youtube-transcript-api` (optional dep — falls back to title-only if missing or no captions). |
| 抖音 (Douyin) | `fetchers/douyin.py` | Short-link follow + `RENDER_DATA` extraction. Best-effort: page structure changes break parsing. |
| 小红书 (Xiaohongshu) | `fetchers/xhs.py` | `__INITIAL_STATE__` extraction. Best-effort: signed URLs may stop working from server-side IPs. |
| Generic URL | `obsidian_writer` fallback | Plain `<article>` / `<main>` extraction. Quality varies. |

## Replying

`wxbot reply --text "..."` sends text to **whichever chat is currently open on
the phone**. wxbot does NOT navigate to a chat — the user opens the right chat,
then runs the command.

Two channels:

- **clipboard**: `pbcopy` + ADB long-press paste. No sideload, but Mac↔Android
  clipboard sync is the user's responsibility (Universal Clipboard / scrcpy
  Cmd-V / etc).
- **adbkeyboard**: ADBKeyBoard IME broadcast (full Unicode). Requires sideloading
  ADBKeyBoard.apk and switching the default IME.

Both require calibrating `reply.input_field_xy`, `paste_button_offset`,
`send_button_xy` for your specific phone. See [docs/REPLY_SETUP.md](docs/REPLY_SETUP.md).

## Diagnostics

`scripts/diagnose_notifications.py [inbox.jsonl]` scans the audit log and reports:

- How many records arrived as coalesced `[N条]` notifications (signals lost
  bodies on the old EXTRA_TEXT-only code path).
- Distribution of `N` per coalesced notification.
- Whether the new `messages` array is being populated (confirms APK-side
  MessagingStyle extraction is in effect).
- Per-(group, sender) burst rate.

`scripts/smoke_test.sh` is a one-shot environment-health check: runs `pytest`,
verifies all critical imports resolve, and confirms the CLI subcommands wire
up. Pass `--with-network` to additionally probe YouTube oembed (validates the
fetcher's network path is alive). Exits non-zero on any failure.

## Repository layout

```
wechat-link-bot/
├── README.md              ← this file
├── CLAUDE.md              ← agent / future-session context (decisions, constraints)
├── docs/
│   ├── PROTOCOL.md        ← APK ↔ Mac wire protocol (canonical contract)
│   ├── REPLY_DESIGN.md
│   └── REPLY_SETUP.md
├── apk/                   ← Android Studio project (Kotlin)
├── orchestrator/          ← Python uv project
│   ├── pyproject.toml
│   ├── config.example.yaml
│   ├── src/wxbot/
│   └── tests/
└── scripts/
    ├── install_apk.sh
    ├── run_orchestrator.sh
    ├── refresh_doc.py
    ├── diagnose_notifications.py
    └── smoke_test.sh
```

## See also

- `docs/PROTOCOL.md` — wire protocol between APK and orchestrator.
- `docs/REPLY_SETUP.md` — calibrating + sideloading for active reply.
- `CLAUDE.md` — architecture decisions, constraints, known issues.
