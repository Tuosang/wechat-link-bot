# wxbot-bridge (Android companion APK)

The Android side of the `wechat-link-bot` system. A NotificationListenerService
captures every WeChat (`com.tencent.mm`) notification in real-time and forwards
it to a Mac orchestrator over WebSocket. See `../docs/PROTOCOL.md` for the wire
contract.

## Components

| File | Role |
| --- | --- |
| `MainActivity` | Compose settings screen — host, port, auth_token, packages, start/stop |
| `BridgeApp` | `Application` subclass; registers the foreground notification channel |
| `svc/NotifyService` | `NotificationListenerService`. Captures every `onNotificationPosted`/`onNotificationRemoved` for the watched packages. Caches each notification's `contentIntent` so `open_chat` can re-fire it. |
| `svc/ClipboardWatcher` | `OnPrimaryClipChangedListener`. Emits `clipboard.changed` events with 500ms same-text debounce. |
| `svc/BridgeService` | Foreground service that owns the WebSocket lifecycle: connect, hello, retry, request handler, persistent foreground notification. |
| `net/WsClient` | OkHttp WebSocket wrapper with exponential backoff (1s / 2s / 5s / 10s / 30s). |
| `net/Envelope` | JSON frame builders + parser conforming to `PROTOCOL.md`. |
| `store/PendingIntentCache` | LRU `<key, PendingIntent>` cache, cap 50, used by `open_chat`. |
| `store/Prefs` | DataStore-backed settings. |

## Build prerequisites

You need:

1. **JDK 17+** (Temurin / OpenJDK 17 or 21 both work).
2. **Android SDK** with platform `android-34` and build-tools 34.0.0+.
   - Easiest: install Android Studio Iguana / Jellyfish; it brings the SDK.
   - Or use `cmdline-tools`:
     ```sh
     # set ANDROID_HOME / ANDROID_SDK_ROOT
     sdkmanager "platforms;android-34" "build-tools;34.0.0" "platform-tools"
     ```
3. **Gradle 8.7** (only needed once to generate the wrapper jar).

### One-time wrapper bootstrap

This repository ships the `gradlew` / `gradlew.bat` scripts and
`gradle/wrapper/gradle-wrapper.properties`, but **not** the
`gradle-wrapper.jar` binary (Claude Code cannot create binary blobs).

Generate it once with a system Gradle:

```sh
cd apk
gradle wrapper --gradle-version 8.7 --distribution-type bin
```

Alternatively, opening the `apk/` folder in Android Studio will do this for you
on first import.

After that, ordinary commands work:

```sh
./gradlew assembleDebug          # build apk/app/build/outputs/apk/debug/app-debug.apk
./gradlew installDebug           # adb install on a connected device
./gradlew :app:lint              # static analysis
```

## Installing on the Z Flip5 (Android 13)

```sh
# 1. Build
./gradlew assembleDebug

# 2. Install via adb (Developer Options > USB debugging must be on)
adb install -r app/build/outputs/apk/debug/app-debug.apk

# 3. Open the app, configure host/port/token, then SAVE.
# 4. Tap "Open Notification Access settings" and toggle wxbot bridge ON.
#    (Required: BIND_NOTIFICATION_LISTENER_SERVICE is system-only, the
#     user MUST grant it via Settings.)
# 5. Tap "Grant POST_NOTIFICATIONS" if Android 13+ asks.
# 6. Flip the Start switch.
```

You should now see the persistent foreground notification "wxbot bridge:
Connected" (or "Connecting…" / "Disconnected (n)" depending on whether the
Mac orchestrator is up).

## Permissions explainer

| Permission | Why |
| --- | --- |
| `android.permission.BIND_NOTIFICATION_LISTENER_SERVICE` | Declared by the listener service, only granted via Settings UI. |
| `android.permission.INTERNET` | Outbound WebSocket on the LAN. |
| `android.permission.ACCESS_NETWORK_STATE` | Inspect network availability for reconnect heuristics. |
| `android.permission.FOREGROUND_SERVICE` + `FOREGROUND_SERVICE_DATA_SYNC` | Foreground service requirement on API 34+. The service syncs notification data with the orchestrator. |
| `android.permission.POST_NOTIFICATIONS` | Required from API 33+ to show the persistent foreground notification. |
| `android.permission.WAKE_LOCK` | Conservative; kept for future use if we promote network keepalives. |
| `android.permission.RECEIVE_BOOT_COMPLETED` | Reserved for a future auto-start receiver. |

`android:usesCleartextTraffic="true"` is set because the LAN endpoint is
plain `ws://`. If you later switch to `wss://` you can drop that flag.

## Expected first-run flow

1. Launch app → settings screen.
2. Enter Mac IP, port (default 9876), and the same `auth_token` that the Mac
   orchestrator has in `config.yaml`.
3. Press **Save**.
4. Press **Open Notification Access settings** → toggle our service on.
5. Press **Grant POST_NOTIFICATIONS** if asked.
6. Toggle the **Start** switch.
7. Foreground notification appears with status; flips to "Authenticated"
   once the Mac responds with `hello.ack`.
8. Send a test message in WeChat that pings the bot — the orchestrator should
   receive a `notification.posted` event within ~10ms.

## Troubleshooting

* **No notifications received** — Notification access not granted, OR the
  package list in settings doesn't match (must include `com.tencent.mm`).
* **`Connecting…` forever** — Mac orchestrator is not bound on the configured
  port, or the phone is on a different LAN. Try `adb shell ping <mac-ip>`.
* **`Auth failed`** — The `auth_token` in app settings does not equal the one
  in `config.yaml` on the Mac side. After fixing, reload Save and toggle
  Start off then on.
* **Service killed by aggressive vendor power management (Samsung)** —
  Settings → Battery → Background usage limits → Never sleeping apps → add
  *wxbot bridge*.
* **Clipboard events stop on Android 10+** — Android restricts clipboard
  reads to the foreground app. The Mac side compensates by re-requesting
  via `get_clipboard` once the user opens the app.

## Caveats

* No tests for the MVP.
* `gradle-wrapper.jar` is NOT committed (binary). See bootstrap step above.
* Compose Compiler is pinned to 1.5.14 (matches Kotlin 1.9.24).
* Min API 24, target 34, compile 34.
