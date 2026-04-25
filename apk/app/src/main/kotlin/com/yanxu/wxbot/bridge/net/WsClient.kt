package com.yanxu.wxbot.bridge.net

import android.util.Log
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.cancel
import kotlinx.coroutines.channels.BufferOverflow
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Wraps an OkHttp [WebSocket] with a single long-lived connection lifecycle.
 *
 * Lifecycle:
 *   - [start] launches a connect loop that reconnects with exponential backoff
 *     (1s, 2s, 5s, 10s, 30s caps).
 *   - On every successful CONNECT (status [State.Connected]) the caller is
 *     expected to send the protocol's `hello` frame as the first outbound
 *     message. We surface that hook via [State.Connected] in the state flow —
 *     [BridgeService] subscribes and pushes the hello on each transition.
 *   - Inbound text frames are forwarded on [incoming] (replay=0, BufferOverflow.SUSPEND).
 *
 * All public methods are thread-safe.
 */
class WsClient(
    private val scope: CoroutineScope,
) {
    sealed class State {
        object Idle : State()
        object Connecting : State()
        /** TCP+WS handshake complete; the next thing the client should do is send hello. */
        object Connected : State()
        data class Disconnected(val code: Int, val reason: String?) : State()
        data class Failed(val cause: Throwable) : State()
    }

    private val _state = MutableStateFlow<State>(State.Idle)
    val state: StateFlow<State> = _state.asStateFlow()

    private val _incoming = MutableSharedFlow<String>(
        replay = 0,
        extraBufferCapacity = 64,
        onBufferOverflow = BufferOverflow.SUSPEND,
    )
    val incoming: SharedFlow<String> = _incoming.asSharedFlow()

    private val client: OkHttpClient = OkHttpClient.Builder()
        .pingInterval(20, TimeUnit.SECONDS)
        // Enough room for slow LAN handshakes.
        .connectTimeout(10, TimeUnit.SECONDS)
        .readTimeout(0, TimeUnit.SECONDS) // 0 = no read timeout (a WS keeps long-lived).
        .writeTimeout(10, TimeUnit.SECONDS)
        .build()

    private val running = AtomicBoolean(false)
    private var loopJob: Job? = null
    private val sendMutex = Mutex()

    @Volatile private var current: WebSocket? = null
    @Volatile private var url: String = ""

    /**
     * Begin (or restart with new url) the connect loop. If already running with the
     * same URL, this is a no-op. Calling with a different URL cleanly stops then
     * restarts.
     */
    fun start(url: String) {
        if (running.get() && this.url == url) return
        stop()
        this.url = url
        running.set(true)
        loopJob = scope.launch(Dispatchers.IO) { connectLoop() }
    }

    /** Stop reconnecting and close the current socket if any. */
    fun stop() {
        running.set(false)
        loopJob?.cancel()
        loopJob = null
        try {
            current?.close(1000, "client stop")
        } catch (_: Throwable) { /* swallow */ }
        current = null
        _state.value = State.Idle
    }

    /**
     * Send a text frame on the active connection. Returns false if no connection
     * is currently up (caller can decide to drop or buffer in their own queue).
     *
     * Note: OkHttp's WebSocket.send is itself thread-safe and non-blocking
     * (it enqueues onto its writer), but we serialize through [sendMutex] to
     * keep tests/log ordering deterministic.
     */
    suspend fun sendText(text: String): Boolean {
        val ws = current ?: return false
        return sendMutex.withLock {
            try {
                ws.send(text)
            } catch (t: Throwable) {
                Log.w(TAG, "send failed: ${t.message}")
                false
            }
        }
    }

    private suspend fun connectLoop() {
        var attempt = 0
        while (running.get()) {
            _state.value = State.Connecting
            try {
                openOnce()
                // After openOnce returns (closed/failed), reset attempt only if we
                // got at least to OPEN; otherwise back off harder.
                attempt = if (_state.value is State.Connected) 0 else (attempt + 1)
            } catch (ce: CancellationException) {
                throw ce
            } catch (t: Throwable) {
                Log.w(TAG, "connect attempt failed: ${t.message}")
                _state.value = State.Failed(t)
                attempt += 1
            }
            if (!running.get()) break
            val delayMs = backoffMs(attempt)
            Log.i(TAG, "reconnect in ${delayMs}ms (attempt=$attempt)")
            delay(delayMs)
        }
    }

    /**
     * Open one socket and suspend until it is closed. Uses a small CompletableDeferred
     * pattern via a CoroutineScope-backed listener, but here we just await via a
     * sync object since we need to flip running atomically.
     */
    private suspend fun openOnce() {
        val request = Request.Builder().url(url).build()
        val signal = kotlinx.coroutines.CompletableDeferred<Unit>()

        val listener = object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                Log.i(TAG, "ws onOpen ${response.code}")
                _state.value = State.Connected
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                // tryEmit is fine here since our buffer is sized; if it returns false
                // we are dropping under backpressure. Use emit via launch for safety.
                if (!_incoming.tryEmit(text)) {
                    scope.launch { _incoming.emit(text) }
                }
            }

            override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
                // Protocol is text-only; ignore binary frames.
            }

            override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                Log.i(TAG, "ws onClosing code=$code reason=$reason")
                webSocket.close(code, reason)
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                Log.i(TAG, "ws onClosed code=$code reason=$reason")
                _state.value = State.Disconnected(code, reason)
                if (!signal.isCompleted) signal.complete(Unit)
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                Log.w(TAG, "ws onFailure: ${t.message}")
                _state.value = State.Failed(t)
                if (!signal.isCompleted) signal.complete(Unit)
            }
        }

        val ws = client.newWebSocket(request, listener)
        current = ws
        try {
            signal.await()
        } finally {
            current = null
            try {
                ws.cancel()
            } catch (_: Throwable) { /* ignore */ }
        }
    }

    // PROTOCOL.md §Transport: reconnect ladder must be 1s, 2s, 5s, 10s, 30s (capped).
    // `attempt` is incremented BEFORE this is called in connectLoop, so the first
    // reconnect arrives here with attempt == 1 → 1000ms, second with attempt == 2 → 2000ms, etc.
    private fun backoffMs(attempt: Int): Long = when (attempt) {
        1 -> 1_000
        2 -> 2_000
        3 -> 5_000
        4 -> 10_000
        else -> 30_000
    }

    fun shutdown() {
        stop()
        try {
            client.dispatcher.executorService.shutdown()
            client.connectionPool.evictAll()
        } catch (_: Throwable) { /* ignore */ }
        scope.cancel()
    }

    companion object {
        private const val TAG = "WsClient"
    }
}
