package com.yanxu.wxbot.bridge.svc

import android.app.ActivityOptions
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.Bundle
import android.os.IBinder
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.lifecycle.LifecycleService
import androidx.lifecycle.lifecycleScope
import com.yanxu.wxbot.bridge.BridgeApp
import com.yanxu.wxbot.bridge.BuildConfig
import com.yanxu.wxbot.bridge.MainActivity
import com.yanxu.wxbot.bridge.R
import com.yanxu.wxbot.bridge.net.FetchViaWebViewResponseData
import com.yanxu.wxbot.bridge.net.Frames
import com.yanxu.wxbot.bridge.net.GetClipboardResponseData
import com.yanxu.wxbot.bridge.net.HelloData
import com.yanxu.wxbot.bridge.net.PingResponseData
import com.yanxu.wxbot.bridge.net.SendTextToChatResponseData
import com.yanxu.wxbot.bridge.net.Wire
import com.yanxu.wxbot.bridge.net.WsClient
import com.yanxu.wxbot.bridge.store.PendingIntentCache
import com.yanxu.wxbot.bridge.store.Settings
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.channels.BufferOverflow
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject

/**
 * Foreground service that owns the WebSocket lifecycle.
 *
 * Responsibilities:
 *   - Maintain a single connection to ws://host:port/ with retry.
 *   - Send `hello` first on every (re)connect.
 *   - Drain an outbound queue produced by NotifyService and ClipboardWatcher.
 *   - Handle inbound requests (`open_chat`, `get_clipboard`, `ping`) and
 *     reply with a protocol response.
 *   - Maintain a persistent low-importance foreground notification reflecting
 *     the connection state.
 */
class BridgeService : LifecycleService() {

    private val workScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private lateinit var ws: WsClient
    private lateinit var clipboard: ClipboardWatcher

    /** Bounded outbound queue. If we exceed capacity (offline burst), drop oldest. */
    private val outbox: Channel<String> = Channel(
        capacity = 256,
        onBufferOverflow = BufferOverflow.DROP_OLDEST,
    )

    // fix(C5): pending start buffer — frames produced before the WS is Connected
    // and authed live here, NOT in the outbox. Drained in-order into the outbox
    // once hello.ack is received. See deliver().
    private val pendingBuffer: ArrayDeque<String> = ArrayDeque()
    private val pendingBufferLock = Any()
    private val pendingBufferCap = 64

    private val _connectionLabel = MutableStateFlow("idle")
    val connectionLabel: StateFlow<String> = _connectionLabel.asStateFlow()

    private val startedAtMs = System.currentTimeMillis()
    // fix(C3): start in the "awaiting hello ack" state so any frames produced
    // before the first Connected transition are buffered, not sent. PROTOCOL.md
    // §Transport: "On every reconnect, APK MUST re-send hello event before any
    // other event."
    @Volatile private var awaitingHelloAck: Boolean = true
    @Volatile private var helloId: String? = null
    @Volatile private var lastSettings: Settings = Settings()
    // fix(H-token): track last applied (url, token, packages) so token-only
    // changes force a full WS restart (start() with same URL is a no-op).
    @Volatile private var lastAppliedUrl: String? = null
    @Volatile private var lastAppliedToken: String? = null
    @Volatile private var lastAppliedPackages: List<String>? = null

    // fix(H-clip): cache of the last clipboard text observed by the watcher.
    // On Android 10+ ClipboardManager.getPrimaryClip() returns null/empty when
    // we are not the foreground/IME app, so the live snapshot is unreliable.
    // The watcher's OnPrimaryClipChangedListener fires while the source app
    // still owns focus, so the value pushed via onText() is the authoritative
    // record we use to answer get_clipboard requests.
    @Volatile private var cachedClipboardText: String? = null

    private var senderJob: Job? = null
    private var receiverJob: Job? = null
    private var stateJob: Job? = null

    override fun onCreate() {
        super.onCreate()
        instance = this
        ws = WsClient(workScope)
        clipboard = ClipboardWatcher(applicationContext) { text ->
            // fix(H-clip): cache the latest text here — primaryClip reads from
            // the foreground service later will return null on API 29+.
            cachedClipboardText = text
            // ClipboardWatcher's debounce already applied — route through deliver()
            // so frames produced before hello.ack are buffered, not sent. fix(C3, C5)
            deliver(clipboard.buildEvent(text))
        }

        startInForeground(getString(R.string.status_idle))

        // Wire prefs -> WS url.
        lifecycleScope.launch(Dispatchers.IO) {
            BridgeApp.get().prefs.flow.collect { s ->
                lastSettings = s
                applySettings(s)
            }
        }

        // Watch ws state -> notification UI label, and trigger hello.
        // fix(C3): hello is sent SYNCHRONOUSLY on this same collector coroutine
        // (not via launch on another dispatcher) so it is always the first frame
        // on the wire after Connected. The sender loop is also gated on
        // !awaitingHelloAck so any queued events wait until hello.ack arrives.
        // PROTOCOL.md §Transport: "On every reconnect, APK MUST re-send hello
        // event before any other event."
        stateJob = lifecycleScope.launch {
            ws.state.collect { st ->
                when (st) {
                    WsClient.State.Idle -> updateState(getString(R.string.status_idle))
                    WsClient.State.Connecting -> {
                        // Re-arm hello gate: any frames produced from now on must
                        // wait for the next hello.ack. fix(C3)
                        awaitingHelloAck = true
                        updateState(getString(R.string.status_connecting))
                    }
                    WsClient.State.Connected -> {
                        // fix(C3): mark awaiting BEFORE sending hello, then send
                        // hello on this same coroutine — guarantees ordering
                        // ahead of any outbox drain.
                        awaitingHelloAck = true
                        updateState(getString(R.string.status_connected))
                        sendHello()
                    }
                    is WsClient.State.Disconnected -> {
                        awaitingHelloAck = true // fix(C3)
                        updateState(getString(R.string.status_disconnected) + " (${st.code})")
                    }
                    is WsClient.State.Failed -> {
                        awaitingHelloAck = true // fix(C3)
                        updateState(getString(R.string.status_failed) + ": ${st.cause.message ?: "?"}")
                    }
                }
            }
        }

        // Drain outbox.
        // fix(C3): if a reconnect happens between deliver() and the for-loop
        // consuming a frame (we just transitioned back to awaitingHelloAck),
        // re-buffer the frame back into the pending queue rather than send it
        // ahead of the next hello. PROTOCOL.md §Transport: hello must be the
        // first frame on every (re)connect.
        senderJob = lifecycleScope.launch(Dispatchers.IO) {
            for (frame in outbox) {
                if (awaitingHelloAck) {
                    // Reconnect happened while frame sat in outbox — push it
                    // back into the pending buffer so it goes after the new hello.
                    synchronized(pendingBufferLock) {
                        while (pendingBuffer.size >= pendingBufferCap) {
                            val dropped = pendingBuffer.removeFirst()
                            Log.w(TAG, "pendingBuffer full on re-buffer; dropping oldest: ${dropped.take(80)}")
                        }
                        pendingBuffer.addFirst(frame)
                    }
                    continue
                }
                // Only attempt to send when we believe we are connected and authed.
                // If the socket is down, sendText returns false and we drop the frame
                // (since reconnect will retransmit hello but NOT past events — by design).
                ws.sendText(frame)
            }
        }

        // Pump inbound frames -> request handler.
        receiverJob = lifecycleScope.launch(Dispatchers.IO) {
            ws.incoming.collect { text -> handleInbound(text) }
        }

        clipboard.start()
    }

    // fix(H-bind): LifecycleService manages its own internal Binder used to
    // dispatch ServiceLifecycleDispatcher events. Returning null from a
    // LifecycleService.onBind override breaks that contract. Forward to super.
    override fun onBind(intent: Intent): IBinder? = super.onBind(intent)

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        super.onStartCommand(intent, flags, startId)
        when (intent?.action) {
            ACTION_ENQUEUE -> {
                val frame = intent.getStringExtra(EXTRA_FRAME) ?: return START_STICKY
                // fix(C5): route through deliver() instead of dropping straight
                // into the outbox. At cold start the WS isn't up yet; the frame
                // would otherwise risk being sent before hello (C3) or evicted
                // by DROP_OLDEST while the outbox fills.
                deliver(frame)
            }
            ACTION_STOP -> {
                stopSelf()
                return START_NOT_STICKY
            }
        }
        return START_STICKY
    }

    private fun applySettings(s: Settings) {
        val url = s.wsUrl
        if (!s.enabled || url.isNullOrBlank()) {
            Log.i(TAG, "applySettings: disabled or no URL — ws.stop()")
            ws.stop()
            lastAppliedUrl = null
            lastAppliedToken = null
            lastAppliedPackages = null
            return
        }
        // fix(H-token): WsClient.start(url) is a no-op when the URL is unchanged,
        // so a token-only (or packages-only) change would never be re-negotiated.
        // Track the (url, token, packages) triple and force a full restart when
        // anything except url alone changes.
        val sameUrl = (lastAppliedUrl == url)
        val sameToken = (lastAppliedToken == s.token)
        val samePackages = (lastAppliedPackages == s.packages)
        if (sameUrl && !(sameToken && samePackages)) {
            Log.i(TAG, "applySettings: token/packages changed — forcing ws restart")
            ws.stop()
            ws.start(url)
        } else {
            Log.i(TAG, "applySettings: ws.start($url)")
            ws.start(url)
        }
        lastAppliedUrl = url
        lastAppliedToken = s.token
        lastAppliedPackages = s.packages
    }

    private suspend fun sendHello() {
        val s = lastSettings
        val helloPayload = HelloData(
            authToken = s.token,
            deviceModel = Build.MODEL ?: "unknown",
            androidVersion = Build.VERSION.RELEASE ?: Build.VERSION.SDK_INT.toString(),
            apkVersion = BuildConfig.APK_VERSION,
        )
        val id = Wire.newId()
        helloId = id
        awaitingHelloAck = true
        val envelope = Frames.event(
            kind = "hello",
            id = id,
            data = Wire.toElement(helloPayload),
        )
        ws.sendText(envelope.toString())
    }

    private fun handleInbound(text: String) {
        val frame = Frames.parseInbound(text) ?: run {
            Log.w(TAG, "drop unparseable inbound: ${text.take(120)}")
            return
        }

        when (frame.type) {
            "response" -> {
                if (frame.id == helloId) {
                    val ok = frame.ok ?: false
                    awaitingHelloAck = false // fix(C3): hello is now confirmed
                    if (ok) {
                        updateState(getString(R.string.status_authed))
                        // fix(C5): drain any frames buffered while we were
                        // waiting for hello.ack into the outbox, in order.
                        drainPendingBuffer()
                    } else {
                        // Per protocol: APK closes the socket and stops reconnecting.
                        updateState(getString(R.string.status_auth_failed))
                        Log.w(TAG, "hello rejected; stopping reconnect loop")
                        ws.stop()
                    }
                }
            }
            "request" -> {
                when (frame.cmd) {
                    "ping" -> respondPing(frame.id)
                    "get_clipboard" -> respondGetClipboard(frame.id)
                    "open_chat" -> respondOpenChat(frame.id, frame.args)
                    "send_text_to_chat" -> respondSendTextToChat(frame.id, frame.args)
                    "fetch_via_webview" -> respondFetchViaWebView(frame.id, frame.args)
                    else -> respondError(frame.id, "internal", "unknown cmd: ${frame.cmd}")
                }
            }
            else -> {
                Log.w(TAG, "ignoring frame of type=${frame.type}")
            }
        }
    }

    private fun respondPing(id: String) {
        val data = Wire.toElement(
            PingResponseData(uptimeMs = System.currentTimeMillis() - startedAtMs)
        )
        sendNow(Frames.response(id = id, ok = true, data = data).toString())
    }

    private fun respondGetClipboard(id: String) {
        // fix(H-clip): On Android 10+ a background service cannot read the
        // primary clipboard reliably — ClipboardManager.getPrimaryClip() returns
        // null/empty unless we are the focused app or IME. The persistent
        // ClipboardWatcher listener captures the text WHILE the source app
        // still has focus and we cache it via cachedClipboardText. Prefer that
        // cached value, then fall back to a live read for the cold-start case
        // (watcher fired before this service was alive). Only return
        // clipboard_empty if both are empty.
        val cached = cachedClipboardText
        var text: String? = cached
        var label: String? = null
        if (text.isNullOrEmpty()) {
            val (liveText, liveLabel) = clipboard.snapshot()
            text = liveText
            label = liveLabel
        }
        if (text.isNullOrEmpty()) {
            sendNow(
                Frames.response(
                    id = id,
                    ok = false,
                    error = Frames.errorObject("clipboard_empty", "clipboard has no text"),
                ).toString()
            )
            return
        }
        val data = Wire.toElement(
            GetClipboardResponseData(text = text, label = label)
        )
        sendNow(Frames.response(id = id, ok = true, data = data).toString())
    }

    /**
     * fix(BAL): build the ActivityOptions bundle granting the launched
     * Activity a background-activity-start exemption. Android 13 (API 33)
     * and above gate Activity launches from background callers; without an
     * explicit BAL token the WeChat ChattingMainUI is started but
     * immediately hits WindowStopped + viewVisibility=GONE before our
     * AccessibilityService can BFS for the EditText.
     *
     * API tiers:
     *   - API 34+ (UpsideDownCake): use the new
     *     setPendingIntentBackgroundActivityStartMode(
     *       MODE_BACKGROUND_ACTIVITY_START_ALLOWED).
     *   - API 33 (Tiramisu): use the older
     *     setPendingIntentBackgroundActivityLaunchAllowed(true) — the
     *     same flag, just before the rename.
     *   - API < 33: no options bundle (BAL was not yet enforced this way).
     *
     * Returns null when no exemption bundle is needed so callers can pass
     * null straight into PendingIntent.send().
     */
    private fun balExemptionOptions(): Bundle? {
        return when {
            Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE -> {
                ActivityOptions.makeBasic()
                    .setPendingIntentBackgroundActivityStartMode(
                        ActivityOptions.MODE_BACKGROUND_ACTIVITY_START_ALLOWED
                    )
                    .toBundle()
            }
            Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU -> {
                // setPendingIntentBackgroundActivityLaunchAllowed returns
                // void on API 33 (the API 34 rename returns ActivityOptions
                // for chaining), so we mutate then toBundle() separately.
                @Suppress("DEPRECATION")
                ActivityOptions.makeBasic().apply {
                    setPendingIntentBackgroundActivityLaunchAllowed(true)
                }.toBundle()
            }
            else -> null
        }
    }

    private fun respondOpenChat(id: String, args: JsonObject?) {
        val key = args?.get("key")?.let { (it as? kotlinx.serialization.json.JsonPrimitive)?.content }
        if (key.isNullOrEmpty()) {
            sendNow(
                Frames.response(
                    id = id,
                    ok = false,
                    error = Frames.errorObject("internal", "missing args.key"),
                ).toString()
            )
            return
        }
        val pi: PendingIntent? = PendingIntentCache.get(key)
        if (pi == null) {
            sendNow(
                Frames.response(
                    id = id,
                    ok = false,
                    error = Frames.errorObject("key_not_found", "no PendingIntent cached for $key"),
                ).toString()
            )
            return
        }
        try {
            // fix(C4): PendingIntent.send() with no Context/Intent uses the
            // PendingIntent's own creator-app context, which (a) cannot start
            // an Activity from a background service on Android 10+ and (b) the
            // original Intent for a notification content intent typically lacks
            // FLAG_ACTIVITY_NEW_TASK, which is required when launching from a
            // non-Activity context. We pass our Service context plus a fillIn
            // Intent contributing the missing flag (PendingIntent merges
            // fillIn flags into the base Intent for fields the creator did
            // not freeze).
            //
            // NOTE: even with this fix, on Android 10+ background-activity-start
            // restrictions still apply. WeChat will only come to foreground if
            // the user has recently interacted with the device, OR if WeChat
            // (the source app) granted us a setAllowBgActivityStartsBy* token,
            // OR if our APK itself satisfies one of the BAL exemptions
            // (foreground service of permitted type, recent SYSTEM_ALERT, etc.).
            // The long-term fix is for the APK to post a high-priority
            // heads-up notification with a full-screen intent that wraps the
            // cached PendingIntent — but that's out of scope here.
            val fillIn = Intent().apply {
                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            }
            // fix(BAL): on Android 13+ pass an ActivityOptions bundle
            // granting the launch a BAL exemption, otherwise WeChat
            // ChattingMainUI stops immediately after start (we observed
            // WindowStopped + viewVisibility=GONE in logs).
            val opts = balExemptionOptions()
            if (opts != null) {
                pi.send(this@BridgeService, 0, fillIn, null, null, null, opts)
            } else {
                pi.send(this@BridgeService, 0, fillIn)
            }
            sendNow(Frames.response(id = id, ok = true, data = JsonNull).toString())
        } catch (e: PendingIntent.CanceledException) {
            PendingIntentCache.remove(key)
            sendNow(
                Frames.response(
                    id = id,
                    ok = false,
                    error = Frames.errorObject("pending_intent_canceled", e.message ?: "canceled"),
                ).toString()
            )
        } catch (t: Throwable) {
            sendNow(
                Frames.response(
                    id = id,
                    ok = false,
                    error = Frames.errorObject("internal", t.message ?: "send failed"),
                ).toString()
            )
        }
    }

    /**
     * Handler for `send_text_to_chat`: open the cached chat (same as
     * respondOpenChat) and then ask WxbotAccessibilityService to inject the
     * reply text and tap send. Runs on workScope because the AccessibilityService
     * call needs to happen after a settle delay for ChattingMainUI to render.
     *
     * Failure modes (each maps to a distinct error code so the orchestrator
     * can give the user actionable hints):
     *   - `internal`             missing args.key / args.text
     *   - `key_not_found`        no PendingIntent cached for that key
     *   - `pending_intent_canceled`  PI cached but the source app canceled it
     *   - `accessibility_not_enabled` user hasn't granted accessibility access
     *   - `node_not_found`       a11y service ran but couldn't locate input
     *                            field or send button (screen off, layout
     *                            change, foreign-locale label, etc.)
     */
    private fun respondSendTextToChat(id: String, args: JsonObject?) {
        val key = args?.get("key")?.let { (it as? kotlinx.serialization.json.JsonPrimitive)?.content }
        val text = args?.get("text")?.let { (it as? kotlinx.serialization.json.JsonPrimitive)?.content }
        if (key.isNullOrEmpty()) {
            sendNow(
                Frames.response(
                    id = id,
                    ok = false,
                    error = Frames.errorObject("internal", "missing args.key"),
                ).toString()
            )
            return
        }
        if (text.isNullOrEmpty()) {
            sendNow(
                Frames.response(
                    id = id,
                    ok = false,
                    error = Frames.errorObject("internal", "missing args.text"),
                ).toString()
            )
            return
        }
        val pi: PendingIntent? = PendingIntentCache.get(key)
        if (pi == null) {
            sendNow(
                Frames.response(
                    id = id,
                    ok = false,
                    error = Frames.errorObject("key_not_found", "no PendingIntent cached for $key"),
                ).toString()
            )
            return
        }

        // 1. Fire the PendingIntent inline. Same pattern as respondOpenChat;
        //    do NOT call respondOpenChat here because it sends its own
        //    response frame (and we own this id).
        try {
            val fillIn = Intent().apply { addFlags(Intent.FLAG_ACTIVITY_NEW_TASK) }
            // fix(BAL): same exemption story as respondOpenChat — without
            // this on Android 13+, ChattingMainUI is created and then
            // immediately stopped before the AccessibilityService can
            // BFS rootInActiveWindow.
            val opts = balExemptionOptions()
            if (opts != null) {
                pi.send(this@BridgeService, 0, fillIn, null, null, null, opts)
            } else {
                pi.send(this@BridgeService, 0, fillIn)
            }
        } catch (e: PendingIntent.CanceledException) {
            PendingIntentCache.remove(key)
            sendNow(
                Frames.response(
                    id = id,
                    ok = false,
                    error = Frames.errorObject("pending_intent_canceled", e.message ?: "canceled"),
                ).toString()
            )
            return
        } catch (t: Throwable) {
            sendNow(
                Frames.response(
                    id = id,
                    ok = false,
                    error = Frames.errorObject("internal", t.message ?: "send failed"),
                ).toString()
            )
            return
        }

        // 2. After a settle delay (let ChattingMainUI render and the
        //    AccessibilityNodeInfo tree populate), drive the a11y action.
        //    Done in a coroutine so we don't block the receiver loop.
        workScope.launch {
            kotlinx.coroutines.delay(SEND_TEXT_SETTLE_MS)
            val svc = WxbotAccessibilityService.instance
            if (svc == null) {
                sendNow(
                    Frames.response(
                        id = id,
                        ok = false,
                        error = Frames.errorObject(
                            "accessibility_not_enabled",
                            "WxbotAccessibilityService not bound — enable in Settings > Accessibility > wxbot",
                        ),
                    ).toString()
                )
                return@launch
            }
            val ok = try {
                svc.sendTextToCurrentChat(text)
            } catch (t: Throwable) {
                Log.w(TAG, "sendTextToCurrentChat threw: ${t.message}")
                false
            }
            if (!ok) {
                sendNow(
                    Frames.response(
                        id = id,
                        ok = false,
                        error = Frames.errorObject(
                            "node_not_found",
                            "input field or send button not located (screen off, layout change, or foreign locale)",
                        ),
                    ).toString()
                )
                return@launch
            }
            sendNow(
                Frames.response(
                    id = id,
                    ok = true,
                    data = Wire.toElement(SendTextToChatResponseData(ok = true)),
                ).toString()
            )
        }
    }

    /**
     * Render `args.url` in a real Android WebView (via [WebViewFetcher]) and
     * return the resulting outerHTML to Mac. Used as fallback when Mac-side
     * curl gets the mp.weixin throttle/error page — a real WebView runs the
     * JS challenge / cookie dance and mp.weixin then serves the full article.
     *
     * Response data shape: { html, final_url }. Errors are surfaced via the
     * standard error envelope with codes `fetch_failed` or `timeout`. The
     * response is sent via [sendNow] (bypassing the outbox) because it's a
     * latency-sensitive RPC reply, like ping/open_chat.
     */
    private fun respondFetchViaWebView(id: String, args: JsonObject?) {
        val url = args?.get("url")?.let { (it as? kotlinx.serialization.json.JsonPrimitive)?.content }
        if (url.isNullOrBlank()) {
            sendNow(
                Frames.response(
                    id = id,
                    ok = false,
                    error = Frames.errorObject("internal", "missing args.url"),
                ).toString()
            )
            return
        }
        val timeoutMs: Long = args.get("timeout_ms")?.let {
            (it as? kotlinx.serialization.json.JsonPrimitive)?.content?.toLongOrNull()
        } ?: 25_000L

        // Run on workScope so we don't block the inbound dispatcher coroutine.
        // WebViewFetcher hops to the main thread internally for WebView ops.
        workScope.launch {
            val result = WebViewFetcher.fetchHtml(applicationContext, url, timeoutMs)
            if (result.isSuccess) {
                val data = Wire.toElement(
                    FetchViaWebViewResponseData(
                        html = result.html ?: "",
                        finalUrl = result.finalUrl,
                    )
                )
                sendNow(Frames.response(id = id, ok = true, data = data).toString())
            } else {
                sendNow(
                    Frames.response(
                        id = id,
                        ok = false,
                        error = Frames.errorObject(
                            result.errorCode ?: "fetch_failed",
                            result.errorMessage ?: "WebView fetch failed",
                        ),
                    ).toString()
                )
            }
        }
    }

    private fun respondError(id: String, code: String, msg: String) {
        sendNow(
            Frames.response(
                id = id,
                ok = false,
                error = Frames.errorObject(code, msg),
            ).toString()
        )
    }

    /**
     * Send a response frame. fix(H-resp): responses are latency-critical and
     * MUST NOT be dropped by the outbox's DROP_OLDEST policy under burst load
     * (e.g. a flood of notification.posted events would otherwise evict pending
     * responses, causing the Mac orchestrator to time out). WsClient.sendText
     * is already coroutine-safe via its internal Mutex; we go around the outbox.
     */
    private fun sendNow(text: String) {
        workScope.launch {
            // Responses are best-effort; if the socket is dead the orchestrator
            // will time out on its own and retry on next connect.
            ws.sendText(text)
        }
    }

    /**
     * fix(C5): central frame router. Decides between the pending start buffer
     * and the live outbox based on connection/auth state.
     *
     * Rules:
     *   - If we are NOT yet authed (awaitingHelloAck == true), or the socket
     *     is not Connected, frames are appended to a small in-memory buffer
     *     (cap = pendingBufferCap). Oldest is dropped on overflow with a log.
     *   - Once hello.ack arrives, drainPendingBuffer() flushes the buffer
     *     into the outbox in original order. From that point, frames go
     *     straight to the outbox.
     *
     * This eliminates two failure modes simultaneously:
     *   1) Frames being sent before hello (C3) — outbox is gated by auth state.
     *   2) Outbox saturating with DROP_OLDEST during cold start before the
     *      socket is even up (C5) — pre-auth frames live in a separate buffer.
     */
    private fun deliver(frame: String) {
        val authed = !awaitingHelloAck && ws.state.value is WsClient.State.Connected
        if (authed) {
            outbox.trySend(frame)
            return
        }
        synchronized(pendingBufferLock) {
            while (pendingBuffer.size >= pendingBufferCap) {
                val dropped = pendingBuffer.removeFirst()
                Log.w(TAG, "pendingBuffer full (cap=$pendingBufferCap); dropping oldest: ${dropped.take(80)}")
            }
            pendingBuffer.addLast(frame)
        }
    }

    /** fix(C5): flush pre-auth buffer into the outbox in FIFO order. */
    private fun drainPendingBuffer() {
        val snapshot: List<String> = synchronized(pendingBufferLock) {
            if (pendingBuffer.isEmpty()) return
            val copy = pendingBuffer.toList()
            pendingBuffer.clear()
            copy
        }
        Log.i(TAG, "draining pendingBuffer: ${snapshot.size} frame(s)")
        for (frame in snapshot) {
            outbox.trySend(frame)
        }
    }

    private fun updateState(label: String) {
        _connectionLabel.value = label
        val nm = getSystemService(NOTIFICATION_SERVICE) as? NotificationManager ?: return
        nm.notify(FG_NOTIFICATION_ID, buildForegroundNotification(label))
    }

    private fun startInForeground(initialLabel: String) {
        val n = buildForegroundNotification(initialLabel)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            startForeground(
                FG_NOTIFICATION_ID,
                n,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC,
            )
        } else {
            startForeground(FG_NOTIFICATION_ID, n)
        }
    }

    private fun buildForegroundNotification(label: String): android.app.Notification {
        val openMain = PendingIntent.getActivity(
            this,
            0,
            Intent(this, MainActivity::class.java).apply {
                addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP)
            },
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        return NotificationCompat.Builder(this, BridgeApp.CHANNEL_ID_BRIDGE)
            .setSmallIcon(android.R.drawable.stat_sys_data_bluetooth) // small built-in glyph; replace with custom asset later
            .setContentTitle(getString(R.string.fg_title))
            .setContentText("wxbot bridge: $label")
            .setOngoing(true)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_IMMEDIATE)
            .setContentIntent(openMain)
            .build()
    }

    override fun onDestroy() {
        Log.i(TAG, "onDestroy")
        instance = null
        clipboard.stop()
        senderJob?.cancel()
        receiverJob?.cancel()
        stateJob?.cancel()
        ws.shutdown()
        super.onDestroy()
    }

    companion object {
        private const val TAG = "BridgeService"
        private const val FG_NOTIFICATION_ID = 0xB1D

        // Brief initial wait between firing the PendingIntent and handing
        // off to WxbotAccessibilityService. The a11y service now polls
        // rootInActiveWindow internally up to 5 s for ChattingMainUI to
        // settle, so this value just covers the absolute floor (Activity
        // not yet attached to WindowManager → rootInActiveWindow returns
        // null/MainActivity). 200 ms is enough to skip the very first
        // racy frame and lets the polling loop take it from there.
        private const val SEND_TEXT_SETTLE_MS = 200L
        const val ACTION_ENQUEUE = "com.yanxu.wxbot.bridge.action.ENQUEUE"
        const val ACTION_STOP = "com.yanxu.wxbot.bridge.action.STOP"
        const val EXTRA_FRAME = "frame"

        @Volatile private var instance: BridgeService? = null

        /**
         * Push an outbound frame to the bridge. Safe to call from
         * NotificationListenerService or other entry points without holding a
         * binder. Falls back to startService() with the frame as an extra if
         * the singleton instance is not yet bound.
         */
        fun enqueue(ctx: Context, frame: String) {
            val s = instance
            if (s != null) {
                // fix(C3, C5): route through deliver() so the auth gate and
                // pending-start buffer are honored for in-process callers
                // (NotifyService, ClipboardWatcher) just like cold-start ones.
                s.deliver(frame)
                return
            }
            // Service not running yet — boot it via foreground intent.
            val intent = Intent(ctx, BridgeService::class.java).apply {
                action = ACTION_ENQUEUE
                putExtra(EXTRA_FRAME, frame)
            }
            try {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                    ctx.startForegroundService(intent)
                } else {
                    ctx.startService(intent)
                }
            } catch (t: Throwable) {
                Log.w(TAG, "enqueue start failed: ${t.message}")
            }
        }

        fun start(ctx: Context) {
            val intent = Intent(ctx, BridgeService::class.java)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                ctx.startForegroundService(intent)
            } else {
                ctx.startService(intent)
            }
        }

        fun stop(ctx: Context) {
            val intent = Intent(ctx, BridgeService::class.java).apply {
                action = ACTION_STOP
            }
            try {
                ctx.startService(intent)
            } catch (_: Throwable) { /* ignore */ }
            ctx.stopService(Intent(ctx, BridgeService::class.java))
        }
    }
}

