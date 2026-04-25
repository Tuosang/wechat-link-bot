package com.yanxu.wxbot.bridge.svc

import android.content.ClipboardManager
import android.content.Context
import android.os.Build
import android.util.Log
import com.yanxu.wxbot.bridge.net.ClipboardChangedData
import com.yanxu.wxbot.bridge.net.Frames
import com.yanxu.wxbot.bridge.net.Wire

/**
 * Watches the system primary clipboard. On every change where the clip carries
 * text, emits a `clipboard.changed` event via [BridgeService.enqueue].
 *
 * **Caveats inherited from Android 10+ behavior**:
 * Starting with API 29, only the foreground/IME app or the default OEM
 * accessibility service can read the clipboard. As of Android 13/14 you must
 * either:
 *   - have an active foreground activity in the same task, OR
 *   - rely on the user accepting the privacy-sensitive notification toast.
 *
 * For the wxbot-bridge use case the user typically has the app open or
 * promotes the foreground service to a visible state via the persistent
 * notification, so reads succeed in practice. If `getPrimaryClip()` returns
 * null we silently skip the event rather than spamming logs.
 */
class ClipboardWatcher(
    private val context: Context,
    private val onText: (String) -> Unit,
) {
    private val cm: ClipboardManager? =
        context.getSystemService(Context.CLIPBOARD_SERVICE) as? ClipboardManager

    @Volatile private var lastText: String? = null
    @Volatile private var lastEmitNs: Long = 0L

    /** Thread-safe snapshot of the last emitted text (volatile read). */
    fun snapshotLast(): String? = lastText

    private val listener = ClipboardManager.OnPrimaryClipChangedListener {
        try {
            val clip = cm?.primaryClip ?: return@OnPrimaryClipChangedListener
            if (clip.itemCount == 0) return@OnPrimaryClipChangedListener
            val item = clip.getItemAt(0) ?: return@OnPrimaryClipChangedListener
            val text = item.text?.toString()?.takeIf { it.isNotEmpty() } ?: return@OnPrimaryClipChangedListener

            // Debounce: drop if same text emitted in last 500ms.
            val nowNs = System.nanoTime()
            val sameText = (text == lastText)
            val withinWindow = (nowNs - lastEmitNs) < DEBOUNCE_NS
            if (sameText && withinWindow) return@OnPrimaryClipChangedListener

            lastText = text
            lastEmitNs = nowNs
            onText(text)
        } catch (t: Throwable) {
            // Some OEM clipboards throw SecurityException when not in foreground;
            // we explicitly do NOT crash the host service.
            Log.w(TAG, "clipboard read failed: ${t.message}")
        }
    }

    fun start() {
        if (cm == null) {
            Log.w(TAG, "ClipboardManager unavailable; watcher disabled")
            return
        }
        try {
            cm.addPrimaryClipChangedListener(listener)
            Log.i(TAG, "clipboard watcher attached (API ${Build.VERSION.SDK_INT})")
        } catch (t: Throwable) {
            Log.w(TAG, "addPrimaryClipChangedListener failed: ${t.message}")
        }
    }

    fun stop() {
        try {
            cm?.removePrimaryClipChangedListener(listener)
        } catch (_: Throwable) { /* ignore */ }
    }

    /**
     * Build the event payload for a given text change. Caller decides whether
     * to actually push it (BridgeService routes through its outbound queue).
     */
    fun buildEvent(text: String, label: String? = null): String {
        val data = ClipboardChangedData(text = text, label = label)
        val envelope = Frames.event(
            kind = "clipboard.changed",
            data = Wire.toElement(data),
        )
        return envelope.toString()
    }

    /** Snapshot the current clipboard text for `get_clipboard` requests. */
    fun snapshot(): Pair<String?, String?> {
        return try {
            val clip = cm?.primaryClip ?: return null to null
            if (clip.itemCount == 0) return null to null
            val item = clip.getItemAt(0)
            val text = item.text?.toString()
            val label = clip.description?.label?.toString()
            text to label
        } catch (t: Throwable) {
            Log.w(TAG, "snapshot failed: ${t.message}")
            null to null
        }
    }

    companion object {
        private const val TAG = "ClipboardWatcher"
        private const val DEBOUNCE_NS = 500L * 1_000_000L // 500ms
    }
}

