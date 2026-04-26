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
     * Caller must have already focused ChattingMainUI on screen (typically
     * via the same PendingIntent as `open_chat`); this method only operates
     * on rootInActiveWindow.
     */
    fun sendTextToCurrentChat(text: String): Boolean {
        val root = rootInActiveWindow
        if (root == null) {
            Log.w(TAG, "sendTextToCurrentChat: rootInActiveWindow is null (screen off / no active window)")
            return false
        }

        // 1. Locate the chat input field.
        val edit = findFirstEditable(root)
        if (edit == null) {
            Log.w(TAG, "sendTextToCurrentChat: editable input field not found in active window")
            return false
        }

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

        // 3. Locate and tap the send button. Re-fetch the root because the
        //    node tree may have re-laid-out after ACTION_SET_TEXT (the send
        //    button frequently goes from disabled-grey to enabled-green
        //    once the EditText is non-empty).
        val rootAfter = rootInActiveWindow ?: root
        val send = findFirstSendButton(rootAfter)
        if (send == null) {
            Log.w(TAG, "sendTextToCurrentChat: send button not found")
            return false
        }
        return send.performAction(AccessibilityNodeInfo.ACTION_CLICK)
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
     * BFS for a clickable node whose visible text or content description
     * matches one of [SEND_BUTTON_LABELS]. We exclude EditText nodes so a
     * user typing the literal "发送" inside the message field doesn't get
     * mis-tapped.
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
            if (!isEdit && node.isClickable) {
                val text = node.text?.toString()?.trim().orEmpty()
                val desc = node.contentDescription?.toString()?.trim().orEmpty()
                if (text in SEND_BUTTON_LABELS || desc in SEND_BUTTON_LABELS) {
                    return node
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

        @Volatile
        var instance: WxbotAccessibilityService? = null
    }
}
