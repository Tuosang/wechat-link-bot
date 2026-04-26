package com.yanxu.wxbot.bridge.svc

import android.app.Notification
import android.os.Bundle
import android.service.notification.NotificationListenerService
import android.service.notification.StatusBarNotification
import android.util.Log
import com.yanxu.wxbot.bridge.BridgeApp
import com.yanxu.wxbot.bridge.net.Frames
import com.yanxu.wxbot.bridge.net.NotificationMessageData
import com.yanxu.wxbot.bridge.net.NotificationPostedData
import com.yanxu.wxbot.bridge.net.NotificationRemovedData
import com.yanxu.wxbot.bridge.net.Wire
import com.yanxu.wxbot.bridge.store.PendingIntentCache
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch

/**
 * Captures EVERY `onNotificationPosted` event from the configured packages
 * (default: `com.tencent.mm`) and forwards it to the BridgeService outbound
 * queue as a `notification.posted` protocol event.
 *
 * Crucially, this runs on the system's notification thread — NOT a polling
 * loop on `dumpsys notification` which would lose intermediate updates when
 * WeChat coalesces messages from the same chat under one key.
 *
 * Side effect: stashes the notification's `contentIntent` PendingIntent in
 * [PendingIntentCache] keyed by `sbn.key` so the orchestrator can request
 * `open_chat` on that key later.
 */
class NotifyService : NotificationListenerService() {

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)

    @Volatile private var watchedPackages: Set<String> = setOf("com.tencent.mm")

    override fun onCreate() {
        super.onCreate()
        Log.i(TAG, "onCreate")
        // Hot-reload the watched-package set whenever prefs change.
        val app = applicationContext as? BridgeApp
        if (app == null) {
            Log.w(TAG, "applicationContext is not BridgeApp; skipping prefs collect")
        } else {
            scope.launch {
                app.prefs.flow.collect { s ->
                    watchedPackages = s.packages.toSet().ifEmpty { setOf("com.tencent.mm") }
                }
            }
        }
    }

    override fun onListenerConnected() {
        super.onListenerConnected()
        Log.i(TAG, "onListenerConnected")
        val now = System.currentTimeMillis()

        // Pull active notifications once. We use this snapshot for both
        // PendingIntent caching (cold-start open_chat) and replay.
        val active = try {
            activeNotifications ?: emptyArray()
        } catch (t: Throwable) {
            Log.w(TAG, "activeNotifications failed: ${t.message}")
            emptyArray()
        }

        // Preserve original behavior: cache PendingIntents synchronously so
        // cold-start `open_chat` works for any currently-visible notification.
        active.forEach { sbn ->
            if (sbn.packageName in watchedPackages) cachePendingIntent(sbn)
        }

        // New behavior: replay historical notifications as synthetic
        // notification.posted events so the orchestrator catches up on
        // anything the user received while we were offline (BridgeService
        // restart / system rebind / re-grant of notification access).
        // Bounded by REPLAY_MAX_AGE_MS and REPLAY_MAX_COUNT; orchestrator
        // dedup (key+text hash, 30s TTL) absorbs any overlap with the next
        // live `onNotificationPosted` for the same notification.
        val candidates = active
            .filter { it.packageName in watchedPackages }
            .filter { now - it.postTime <= REPLAY_MAX_AGE_MS }
            .sortedBy { it.postTime }
            .takeLast(REPLAY_MAX_COUNT)

        if (candidates.isEmpty()) {
            Log.i(TAG, "onListenerConnected: no replay candidates")
            return
        }
        Log.i(TAG, "onListenerConnected: replaying ${candidates.size} historical notifications")

        scope.launch {
            candidates.forEachIndexed { idx, sbn ->
                try {
                    val payload = buildPostedPayload(sbn)
                    val event = Frames.event(
                        kind = "notification.posted",
                        data = Wire.toElement(payload),
                    )
                    BridgeService.enqueue(this@NotifyService, event.toString())
                    Log.d(TAG, "replay ${idx + 1}/${candidates.size}: ${sbn.key}")
                } catch (t: Throwable) {
                    Log.w(TAG, "replay failed for ${sbn.key}: ${t.message}")
                }
                delay(REPLAY_PACING_MS)
            }
            Log.i(TAG, "onListenerConnected: replay done")
        }
    }

    override fun onNotificationPosted(sbn: StatusBarNotification?) {
        if (sbn == null) return
        if (sbn.packageName !in watchedPackages) return

        // Cache the PendingIntent first so a fast follow-up open_chat can find it
        // even if our outbound queue is slow.
        cachePendingIntent(sbn)

        val payload = buildPostedPayload(sbn)
        val event = Frames.event(
            kind = "notification.posted",
            data = Wire.toElement(payload),
        )
        BridgeService.enqueue(this, event.toString())
    }

    override fun onNotificationRemoved(sbn: StatusBarNotification?) {
        if (sbn == null) return
        if (sbn.packageName !in watchedPackages) return

        // Drop from cache — the source app considers this thread closed.
        PendingIntentCache.remove(sbn.key)

        val payload = NotificationRemovedData(key = sbn.key)
        val event = Frames.event(
            kind = "notification.removed",
            data = Wire.toElement(payload),
        )
        BridgeService.enqueue(this, event.toString())
    }

    private fun cachePendingIntent(sbn: StatusBarNotification) {
        val pi = sbn.notification?.contentIntent
        if (pi != null) PendingIntentCache.put(sbn.key, pi)
    }

    private fun buildPostedPayload(sbn: StatusBarNotification): NotificationPostedData {
        val n: Notification = sbn.notification
        val extras: Bundle = n.extras ?: Bundle.EMPTY

        val title = extras.getCharSequence(Notification.EXTRA_TITLE)?.toString()
            ?: extras.getString(Notification.EXTRA_TITLE)

        // Per PROTOCOL.md: text comes from EXTRA_TEXT, fallback bigText, then tickerText.
        val text = extras.getCharSequence(Notification.EXTRA_TEXT)?.toString()
            ?: extras.getCharSequence(Notification.EXTRA_BIG_TEXT)?.toString()
            ?: n.tickerText?.toString()

        val ticker = n.tickerText?.toString()
        val subText = extras.getCharSequence(Notification.EXTRA_SUB_TEXT)?.toString()
        val channelId: String? = try { n.channelId } catch (_: Throwable) { null }
        val category: String? = n.category
        val number = n.number

        // Surface the extras_keys so the orchestrator can decide whether richer
        // parsing is feasible (MessagingStyle, Wear payloads, etc).
        val extrasKeys = try {
            extras.keySet()?.toList().orEmpty()
        } catch (_: Throwable) { emptyList() }

        // EXTRA_MESSAGES carries the MessagingStyle history — every message in
        // the chat thread, not just the latest. Critical for WeChat: when N
        // messages coalesce under one notification key, EXTRA_TEXT only shows
        // the aggregate "[N条]..." summary, but EXTRA_MESSAGES preserves all N
        // original bodies.
        val messages = extractMessages(extras)

        return NotificationPostedData(
            key = sbn.key,
            pkg = sbn.packageName,
            postTimeMs = sbn.postTime,
            title = title,
            text = text,
            ticker = ticker,
            subText = subText,
            channelId = channelId,
            category = category,
            number = number,
            extrasKeys = extrasKeys,
            messages = messages,
        )
    }

    private fun extractMessages(extras: Bundle): List<NotificationMessageData> {
        // EXTRA_MESSAGES is Bundle[]. Each Bundle has keys "text" / "time" /
        // "sender" (legacy) or "sender_person" (Person, API 28+). We accept
        // whichever is present and skip entries with no text.
        val arr = try {
            @Suppress("DEPRECATION")
            extras.getParcelableArray(Notification.EXTRA_MESSAGES)
        } catch (_: Throwable) { null } ?: return emptyList()
        if (arr.isEmpty()) return emptyList()
        val out = ArrayList<NotificationMessageData>(arr.size)
        for (item in arr) {
            val b = item as? Bundle ?: continue
            val text = b.getCharSequence("text")?.toString() ?: continue
            if (text.isBlank()) continue
            val timeMs = if (b.containsKey("time")) b.getLong("time") else null
            // Pre-Person era: "sender" is a CharSequence. Person era: the
            // reflective form is harder; we fall back to the bundle's
            // "sender_person" → name extra if available.
            val senderLegacy = b.getCharSequence("sender")?.toString()
            val senderPerson = try {
                val personBundle = b.getBundle("sender_person")
                personBundle?.getCharSequence("name")?.toString()
            } catch (_: Throwable) { null }
            val sender = senderLegacy ?: senderPerson
            out += NotificationMessageData(text = text, timeMs = timeMs, sender = sender)
        }
        return out
    }

    override fun onDestroy() {
        Log.i(TAG, "onDestroy")
        scope.cancel()
        super.onDestroy()
    }

    companion object {
        private const val TAG = "NotifyService"
        // Cold-start replay budget: only revive notifications that arrived in
        // the last 6 hours and cap the most recent 50, paced 100 ms apart.
        private const val REPLAY_MAX_AGE_MS = 6L * 60 * 60 * 1000
        private const val REPLAY_MAX_COUNT = 50
        private const val REPLAY_PACING_MS = 100L
    }
}

