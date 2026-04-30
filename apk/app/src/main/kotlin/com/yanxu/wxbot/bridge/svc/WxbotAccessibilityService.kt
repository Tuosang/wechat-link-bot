package com.yanxu.wxbot.bridge.svc

import android.accessibilityservice.AccessibilityService
import android.content.Intent
import android.os.Bundle
import android.util.Log
import android.view.accessibility.AccessibilityEvent
import android.view.accessibility.AccessibilityNodeInfo

/**
 * Active-query AccessibilityService used by the wxbot bridge to type into and
 * send messages from a WeChat ChattingMainUI when the standard ADB / clipboard
 * paths fail because BAL killed the foreground transition.
 *
 * Design: we do NOT react to AccessibilityEvent streams. The framework still
 * requires us to declare event types in xml/wxbot_accessibility.xml so that
 * AccessibilityNodeInfo.refresh() and rootInActiveWindow are kept alive, but
 * sendTextToCurrentChat() is invoked synchronously from BridgeService when an
 * incoming `send_text_to_chat` request arrives.
 *
 * Known limits (also surfaced in docs/REPLY_DESIGN.md):
 *   - rootInActiveWindow returns null when the screen is OFF (e.g. Z Flip5
 *     folded with cover). This service only works while the panel is rendered.
 *     scrcpy-held wake lock remains the cheapest workaround until we add
 *     setShowWhenLocked + a system keyguard dismissal flow.
 *   - WeChat doesn't export a stable view-id-resource-name for the input
 *     EditText, so we identify it heuristically by class + isEditable.
 *   - The send button is matched by visible text == "发送" (CN). If the
 *     user's system locale differs we'll need additional candidates (e.g.
 *     "Send" in EN). Returning false from the matcher trips the
 *     "node_not_found" branch on the orchestrator side.
 */
class WxbotAccessibilityService : AccessibilityService() {

    override fun onAccessibilityEvent(event: AccessibilityEvent?) {
        // Active-query model: we don't react to events. Implementations are
        // still required by the framework but a no-op is fine; Android keeps
        // the service alive purely because we declared the event mask.
    }

    override fun onInterrupt() {
        // Nothing to do — no in-flight feedback to cancel.
    }

    override fun onServiceConnected() {
        super.onServiceConnected()
        Log.i(TAG, "onServiceConnected: instance ready")
        instance = this
    }

    override fun onUnbind(intent: Intent?): Boolean {
        Log.i(TAG, "onUnbind: clearing instance")
        instance = null
        return super.onUnbind(intent)
    }

    override fun onDestroy() {
        instance = null
        super.onDestroy()
    }

    /**
     * Set [text] into the currently-focused chat's input field and tap the
     * send button. Returns true on success, false when the relevant nodes
     * couldn't be found or the click action was rejected by the framework.
     *
     * Caller must have already fired the cached chat PendingIntent (with
     * BAL exemption); this method polls rootInActiveWindow for up to
     * [POLL_TIMEOUT_MS] waiting for ChattingMainUI to actually become the
     * active WeChat window before BFS-ing for the EditText.
     *
     * Why poll: on Android 13 even with the BAL fix, the transition from
     * "PendingIntent fired" to "rootInActiveWindow is com.tencent.mm with a
     * populated node tree" can take 600-1500 ms (cold start) and is racy
     * — the framework may briefly report a different active window
     * (system UI, our own MainActivity, or an in-flight transition) before
     * settling. A one-shot BFS at a fixed delay either runs too early
     * (root is not WeChat yet) or too late (added latency). Polling at
     * 200 ms granularity until either we find the EditText or hit the
     * 5 s timeout is the simplest robust answer.
     */
    fun sendTextToCurrentChat(text: String): Boolean {
        Log.i(TAG, "sendTextToCurrentChat: begin chars=${text.length}")
        // 1. Poll for an editable EditText inside a WeChat root.
        val located = waitForChatInput()
        if (located == null) {
            Log.w(TAG, "sendTextToCurrentChat: editable input field not found in active window")
            dumpTreeSnapshot("input-not-found")
            return false
        }
        val (root, edit) = located
        Log.i(TAG, "sendTextToCurrentChat: input found cls=${edit.className} editable=${edit.isEditable}")

        // 2. Set text via ACTION_SET_TEXT. ACTION_SET_TEXT replaces the entire
        //    field contents, which is what we want — we don't append to a
        //    half-typed user draft.
        // The constant AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE_VALUE
        // exists since API 21 but Kotlin's import resolution flakes on it under
        // some AGP versions; the string value is part of the public API contract
        // (documented "Constant Value: ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE_VALUE")
        // so we hard-code it. Stable since 21.
        val args = Bundle().apply {
            putCharSequence(
                "ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE_VALUE",
                text,
            )
        }
        if (!edit.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args)) {
            Log.w(TAG, "sendTextToCurrentChat: ACTION_SET_TEXT rejected")
            return false
        }
        Log.i(TAG, "sendTextToCurrentChat: ACTION_SET_TEXT ok")

        // 3. Locate and tap the send button. Prefer a fresh WeChat root in
        //    case the node tree re-laid-out after ACTION_SET_TEXT (the send
        //    button frequently goes from disabled-grey to enabled-green
        //    once the EditText is non-empty); fall back to the same root we
        //    found the EditText in.
        val rootAfter = findWeChatRoot() ?: root
        val send = findFirstSendButton(rootAfter)
        if (send == null) {
            Log.w(TAG, "sendTextToCurrentChat: send button not found")
            dumpTreeSnapshot("send-not-found")
            return false
        }
        Log.i(TAG, "sendTextToCurrentChat: send button found cls=${send.className} text='${send.text}' desc='${send.contentDescription}'")
        val ok = send.performAction(AccessibilityNodeInfo.ACTION_CLICK)
        Log.i(TAG, "sendTextToCurrentChat: ACTION_CLICK result=$ok")
        return ok
    }

    /**
     * Diagnostic dump of the current WeChat node tree. Logs class + text +
     * desc + clickable + editable for every node up to a hard cap so we can
     * see why findFirstEditable / findFirstSendButton missed. Cheap when
     * tree is small; capped to avoid runaway log spam on giant lists.
     */
    private fun dumpTreeSnapshot(reason: String) {
        val root = findWeChatRoot()
        if (root == null) {
            Log.w(TAG, "dumpTreeSnapshot[$reason]: no WeChat root in active window")
            return
        }
        Log.i(TAG, "dumpTreeSnapshot[$reason]: root cls=${root.className} pkg=${root.packageName} children=${root.childCount}")
        val queue: ArrayDeque<Pair<AccessibilityNodeInfo, Int>> = ArrayDeque()
        queue.addLast(root to 0)
        var visited = 0
        while (queue.isNotEmpty() && visited < 200) {
            val (node, depth) = queue.removeFirst()
            visited += 1
            val cls = node.className?.toString().orEmpty()
            val text = node.text?.toString()?.take(40).orEmpty()
            val desc = node.contentDescription?.toString()?.take(40).orEmpty()
            // Only log nodes that might be candidates: editable, clickable,
            // or have non-empty text/desc. Skips pure layout containers.
            if (node.isEditable || node.isClickable || text.isNotEmpty() || desc.isNotEmpty()) {
                Log.i(TAG, "tree[$depth] cls=$cls editable=${node.isEditable} clickable=${node.isClickable} text='$text' desc='$desc'")
            }
            for (i in 0 until node.childCount) {
                node.getChild(i)?.let { queue.addLast(it to depth + 1) }
            }
        }
        Log.i(TAG, "dumpTreeSnapshot[$reason]: visited=$visited")
    }

    /**
     * Poll [rootInActiveWindow] every [POLL_INTERVAL_MS] until either:
     *   - we land on a com.tencent.mm root containing an editable
     *     EditText (success — return root + edit), or
     *   - we exceed [POLL_TIMEOUT_MS] (return null).
     *
     * Also tries [getWindows] as a fallback near the deadline: if the
     * active window keeps reporting something other than WeChat (system
     * UI overlay, in-flight transition), walk the window list looking for
     * a WeChat window we can BFS instead.
     *
     * Runs synchronously on whatever coroutine BridgeService.workScope
     * scheduled us on (Dispatchers.IO). [Thread.sleep] is fine there —
     * we are not on the main thread, and the AccessibilityService
     * framework uses its own threads for callbacks.
     */
    private fun waitForChatInput(): Pair<AccessibilityNodeInfo, AccessibilityNodeInfo>? {
        val deadline = System.currentTimeMillis() + POLL_TIMEOUT_MS
        while (System.currentTimeMillis() < deadline) {
            val root = findWeChatRoot()
            if (root != null) {
                val edit = findFirstEditable(root)
                if (edit != null) return root to edit
            }
            try {
                Thread.sleep(POLL_INTERVAL_MS)
            } catch (_: InterruptedException) {
                Thread.currentThread().interrupt()
                return null
            }
        }
        return null
    }

    /**
     * Best-effort WeChat-aware root locator. Tries [rootInActiveWindow]
     * first (fast path), then falls back to walking [getWindows] for a
     * com.tencent.mm window. Returns null when WeChat is not currently
     * represented in the a11y tree.
     */
    private fun findWeChatRoot(): AccessibilityNodeInfo? {
        val active = rootInActiveWindow
        if (active != null && active.packageName?.toString() == WECHAT_PKG) {
            return active
        }
        // Fallback: rootInActiveWindow may briefly point at SystemUI / our
        // own activity / an empty transition window even though WeChat is
        // already laid out underneath. getWindows() returns every window
        // the service can see; pick the topmost com.tencent.mm one.
        val windows = try { windows } catch (_: Throwable) { null } ?: return null
        for (w in windows) {
            val r = w?.root ?: continue
            if (r.packageName?.toString() == WECHAT_PKG) return r
        }
        return null
    }

    /**
     * BFS the node tree for the first editable EditText (or any editable
     * subclass — WeChat occasionally uses custom widgets that subclass
     * EditText but report a different className). The chat input is almost
     * always the only editable on screen in ChattingMainUI; if multiple
     * editables exist we take the first-found, which is acceptable for the
     * MVP (the chat field is at the bottom and BFS hits it after the
     * action bar).
     */
    private fun findFirstEditable(root: AccessibilityNodeInfo): AccessibilityNodeInfo? {
        val queue: ArrayDeque<AccessibilityNodeInfo> = ArrayDeque()
        queue.addLast(root)
        var visited = 0
        while (queue.isNotEmpty() && visited < MAX_NODES) {
            val node = queue.removeFirst()
            visited += 1
            // Primary signal: framework reports the node as editable.
            if (node.isEditable) return node
            // Secondary signal: explicit EditText class. Some custom views
            // wrap EditText without forwarding isEditable.
            val cls = node.className?.toString().orEmpty()
            if (cls == "android.widget.EditText" || cls.endsWith(".EditText")) {
                return node
            }
            for (i in 0 until node.childCount) {
                node.getChild(i)?.let { queue.addLast(it) }
            }
        }
        return null
    }

    /**
     * BFS for a node whose visible text or content description matches one
     * of [SEND_BUTTON_LABELS], then walk up parents to the first clickable
     * ancestor. WeChat (and most modern Android UI) frequently puts the
     * label on a TextView child while the click handler lives on a parent
     * container — matching only same-node `text + isClickable` misses the
     * real button. We exclude EditText nodes so a user typing the literal
     * "发送" inside the message field doesn't get mis-tapped.
     */
    private fun findFirstSendButton(root: AccessibilityNodeInfo): AccessibilityNodeInfo? {
        val queue: ArrayDeque<AccessibilityNodeInfo> = ArrayDeque()
        queue.addLast(root)
        var visited = 0
        while (queue.isNotEmpty() && visited < MAX_NODES) {
            val node = queue.removeFirst()
            visited += 1
            val cls = node.className?.toString().orEmpty()
            val isEdit = cls == "android.widget.EditText" || cls.endsWith(".EditText")
            if (!isEdit) {
                val text = node.text?.toString()?.trim().orEmpty()
                val desc = node.contentDescription?.toString()?.trim().orEmpty()
                // Exact match OR prefix match — newer WeChat versions sometimes
                // suffix the label (e.g. "发送 (Enter)" on tablets).
                val matches = text in SEND_BUTTON_LABELS
                    || desc in SEND_BUTTON_LABELS
                    || SEND_BUTTON_LABELS.any { text.startsWith(it) || desc.startsWith(it) }
                if (matches) {
                    var candidate: AccessibilityNodeInfo? = node
                    var hops = 0
                    while (candidate != null && hops < 5) {
                        if (candidate.isClickable) return candidate
                        candidate = candidate.parent
                        hops += 1
                    }
                }
            }
            for (i in 0 until node.childCount) {
                node.getChild(i)?.let { queue.addLast(it) }
            }
        }
        return null
    }

    companion object {
        private const val TAG = "WxbotA11y"

        /** WeChat application package — used to validate the active window. */
        private const val WECHAT_PKG = "com.tencent.mm"

        /**
         * Label candidates for the send button. Default WeChat (zh-CN) shows
         * "发送"; we keep "Send" as a defensive English fallback in case the
         * user's system locale or a future WeChat update changes the visible
         * label. Match is exact (after trim) to avoid catching e.g. a quote
         * card containing the word inside body text.
         */
        private val SEND_BUTTON_LABELS = setOf("发送", "Send")

        /** Hard cap on tree-walk steps to prevent runaway BFS on giant lists. */
        private const val MAX_NODES = 2000

        /**
         * How long to keep polling rootInActiveWindow for a WeChat
         * ChattingMainUI to settle after the PendingIntent fires. 5 s is
         * comfortably above the worst-case cold-start observed (~1.5 s)
         * and well below the Mac-side request timeout (default 15 s).
         * Bumped from 5000 → 10000 because the orchestrator-side timeout
         * is 15 s and we observed cold-start cases where ChattingMainUI
         * was still loading at 5 s.
         */
        private const val POLL_TIMEOUT_MS = 10000L

        /**
         * Polling interval. 200 ms is fast enough that a typical 600-1000 ms
         * settle wastes at most one extra interval, and slow enough to
         * avoid hot-spinning the AccessibilityService thread.
         */
        private const val POLL_INTERVAL_MS = 200L

        @Volatile
        var instance: WxbotAccessibilityService? = null
    }
}
