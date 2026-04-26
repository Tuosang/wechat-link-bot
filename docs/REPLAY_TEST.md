# onListenerConnected Replay — Manual Test

Verifies that the APK re-emits historical notifications as synthetic
`notification.posted` events when the NotificationListener is (re)bound.

## Why this exists

Before this change, anything that arrived in WeChat while
- the BridgeService / orchestrator was offline,
- the user had reinstalled the APK, or
- Android had unbound and rebound the listener,
was silently dropped: `onListenerConnected` only seeded the PendingIntent
cache, it never replayed the bodies.

`activeNotifications` still contains those bodies (visible in
`adb shell dumpsys notification`), so we can drain them on rebind. The
orchestrator's `(key, text)` dedup (30 s TTL) absorbs any overlap when
the next live `onNotificationPosted` arrives for the same notification.

Bounds:
- **age**: only notifications with `postTime` within the last 6 h
- **count**: most recent 50
- **pacing**: 100 ms between events (avoids flooding the WS queue)

## Verify

### 1. Reinstall & connect

```bash
./scripts/install_apk.sh   # builds + adb install -r
# grant Notification access if Android revoked it
```

Confirm the APK side logged the replay:

```bash
adb logcat -d -s NotifyService:* | tail -40
# expect:
#   onListenerConnected
#   onListenerConnected: replaying N historical notifications
#   replay 1/N: 0|com.tencent.mm|...
#   ...
#   onListenerConnected: replay done
```

If `N == 0`, either there are no active WeChat notifications in the
last 6 h, or `watchedPackages` got reset to default and your testing
package is different. Check WeChat is in the watched set.

### 2. End-to-end with orchestrator offline

1. `kill` the orchestrator (`pkill -f 'wxbot.*config.yaml'`).
2. Have someone send 2–3 cards / links to a watched chat (mp.weixin
   article, YouTube link, etc).
3. Restart the orchestrator.
4. `tail -f ~/Documents/wxbot-inbox/inbox.jsonl` and watch for new
   entries — you should see one per message that arrived during step 2.
5. The Obsidian vault (`X_Lab_Library/_Message_Bot/<YY-MM-DD>/`) should
   gain new `.md` files for any URL/card that wasn't dedup'd.

### 3. Dedup verification

Send a card *while* the orchestrator is running, then within 30 s
toggle Notification access off → on (System Settings → Notifications →
Special access → Notification access → wxbot). The listener will
rebind and the just-arrived notification will be in
`activeNotifications`. Expected: orchestrator logs the second arrival
as a duplicate (no second Obsidian write, no second auto_reply).

## Failure modes

- **Empty `messages` array** in replayed events: this is normal. WeChat
  only populates `EXTRA_MESSAGES` (MessagingStyle) for *new* posts;
  notifications surfaced from `activeNotifications` after listener
  rebind sometimes carry only `EXTRA_TEXT`. The Mac decision.py falls
  back to EXTRA_TEXT in that case.
- **Replay floods**: if you see >50 events the cap is misconfigured.
  Check `REPLAY_MAX_COUNT` in `NotifyService.kt`.
