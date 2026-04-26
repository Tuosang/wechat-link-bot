package com.yanxu.wxbot.bridge.net

import kotlinx.serialization.EncodeDefault
import kotlinx.serialization.ExperimentalSerializationApi
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.longOrNull
import kotlinx.serialization.json.put
import java.util.UUID

/**
 * Wire protocol envelope types. See `docs/PROTOCOL.md`.
 *
 * Implementation strategy: rather than emit a sealed hierarchy that would force
 * each enclosing message into a discriminator, we encode raw JsonObjects so the
 * exact field order/shape lines up with the protocol document. Inbound parsing
 * is handled by [parseInbound] which extracts the discriminator fields the
 * orchestrator sends.
 */
object Wire {
    /**
     * The lenient JSON instance used for both inbound and outbound traffic.
     * - encodeDefaults so optional fields (like `args = {}`) appear in the wire form.
     * - ignoreUnknownKeys so future protocol additions do not break older APKs.
     */
    val json: Json = Json {
        ignoreUnknownKeys = true
        encodeDefaults = true
        explicitNulls = true
        prettyPrint = false
    }

    fun newId(): String = UUID.randomUUID().toString()
    fun nowMs(): Long = System.currentTimeMillis()

    /**
     * Serialize a `@Serializable` value into a [JsonElement] via the shared
     * [json] instance. Avoids re-allocating local Json instances and centralizes
     * formatting flags (encodeDefaults, explicitNulls).
     */
    inline fun <reified T> toElement(value: T): JsonElement =
        json.parseToJsonElement(json.encodeToString(value))
}

/* ------------------------------------------------------------------ */
/* Outbound (APK -> Mac) data classes.                                */
/* ------------------------------------------------------------------ */

/** Payload of a `hello` event — sent first on every connect. */
@Serializable
data class HelloData(
    @SerialName("auth_token") val authToken: String,
    @SerialName("device_model") val deviceModel: String,
    @SerialName("android_version") val androidVersion: String,
    @SerialName("apk_version") val apkVersion: String,
)

/** Payload of `notification.posted`. */
@OptIn(ExperimentalSerializationApi::class)
@Serializable
data class NotificationPostedData(
    @SerialName("key") val key: String,
    @SerialName("package") val pkg: String,
    @SerialName("post_time_ms") val postTimeMs: Long,
    @SerialName("title") val title: String? = null,
    @SerialName("text") val text: String? = null,
    @SerialName("ticker") val ticker: String? = null,
    @SerialName("sub_text") val subText: String? = null,
    @SerialName("channel_id") val channelId: String? = null,
    @SerialName("category") val category: String? = null,
    @EncodeDefault @SerialName("number") val number: Int = 0,
    @SerialName("extras_keys") val extrasKeys: List<String> = emptyList(),
    // Per-message history extracted from EXTRA_MESSAGES (NotificationCompat.MessagingStyle).
    // Empty when the source app doesn't use MessagingStyle, in which case `text` is the
    // only signal — and may be a coalesced "[N条]..." summary that has already lost the
    // original per-message text. Orchestrator prefers `messages` when non-empty.
    @SerialName("messages") val messages: List<NotificationMessageData> = emptyList(),
)

/** One entry from `Notification.EXTRA_MESSAGES` (MessagingStyle). */
@Serializable
data class NotificationMessageData(
    @SerialName("text") val text: String,
    @SerialName("time_ms") val timeMs: Long? = null,
    @SerialName("sender") val sender: String? = null,
)

@Serializable
data class NotificationRemovedData(
    @SerialName("key") val key: String,
)

@Serializable
data class ClipboardChangedData(
    @SerialName("text") val text: String,
    @SerialName("label") val label: String? = null,
)

@Serializable
data class GetClipboardResponseData(
    @SerialName("text") val text: String?,
    @SerialName("label") val label: String? = null,
)

@Serializable
data class PingResponseData(
    @SerialName("uptime_ms") val uptimeMs: Long,
)

/**
 * Args for `send_text_to_chat` request. Two-step combo: first the APK fires
 * the cached PendingIntent for [key] (same as `open_chat`) to focus
 * ChattingMainUI, then it asks the WxbotAccessibilityService to inject [text]
 * and tap the send button. Bypasses ADB's BAL problem because the a11y
 * service operates on the live node tree without needing to be the
 * focused app.
 */
@Serializable
data class SendTextToChatArgs(
    @SerialName("key") val key: String,
    @SerialName("text") val text: String,
)

/**
 * Response data for `send_text_to_chat`. Currently empty on success; failures
 * are reported via the standard error envelope with codes
 * `accessibility_not_enabled` / `node_not_found` / `key_not_found` /
 * `pending_intent_canceled`.
 */
@Serializable
data class SendTextToChatResponseData(
    @SerialName("ok") val ok: Boolean = true,
)

/* ------------------------------------------------------------------ */
/* fetch_via_webview (Mac -> APK request).                            */
/* Used to bypass mp.weixin signed-URL throttling: APK loads the URL  */
/* in a real Android WebView and returns the rendered outerHTML so    */
/* Mac-side BeautifulSoup can parse the article body. See             */
/* svc/WebViewFetcher.kt and orchestrator/src/wxbot/obsidian_writer.py*/
/* (`_fetch_and_parse` fallback path).                                */
/* ------------------------------------------------------------------ */

/** Args for the `fetch_via_webview` request. */
@Serializable
data class FetchViaWebViewArgs(
    @SerialName("url") val url: String,
    /** Optional override of the APK-side timeout (default 25 s). */
    @SerialName("timeout_ms") val timeoutMs: Long? = null,
)

/** Successful response body for `fetch_via_webview`. */
@Serializable
data class FetchViaWebViewResponseData(
    @SerialName("html") val html: String,
    @SerialName("final_url") val finalUrl: String,
)

/* ------------------------------------------------------------------ */
/* Inbound (Mac -> APK) parsed forms.                                 */
/* ------------------------------------------------------------------ */

/**
 * Lightly-typed representation of an inbound frame. Both `request` (cmd-bearing)
 * and `response` (Mac's hello.ack) traffic are flattened into this shape — callers
 * inspect [type]/[cmd]/[ok] to decide what to do.
 */
data class InboundFrame(
    val id: String,
    val type: String,           // "request" | "response" | "event"
    val tsMs: Long?,
    val cmd: String?,           // present when type == "request"
    val ok: Boolean?,           // present when type == "response"
    val args: JsonObject?,      // present when type == "request"
    val data: JsonElement?,     // optional
    val error: JsonObject?,     // optional, on response with ok=false
)

/* ------------------------------------------------------------------ */
/* Frame builders. We assemble JsonObjects directly so the wire-form  */
/* matches PROTOCOL.md exactly.                                       */
/* ------------------------------------------------------------------ */

object Frames {

    /** Build an `event` envelope: { id, type=event, kind, ts_ms, data }. */
    fun event(kind: String, data: JsonElement, id: String = Wire.newId(), tsMs: Long = Wire.nowMs()): JsonObject =
        buildJsonObject {
            put("id", id)
            put("type", "event")
            put("kind", kind)
            put("ts_ms", tsMs)
            put("data", data)
        }

    /** Build a `response` envelope to a previously-received request. */
    fun response(
        id: String,
        ok: Boolean,
        data: JsonElement? = null,
        error: JsonObject? = null,
        tsMs: Long = Wire.nowMs(),
    ): JsonObject = buildJsonObject {
        put("id", id)
        put("type", "response")
        put("ok", ok)
        put("ts_ms", tsMs)
        if (data != null) put("data", data)
        if (error != null) put("error", error)
    }

    fun errorObject(code: String, message: String): JsonObject = buildJsonObject {
        put("code", code)
        put("message", message)
    }

    /** Parse an inbound text frame into [InboundFrame]. Returns null if unrecognizable. */
    fun parseInbound(text: String): InboundFrame? {
        val root = runCatching { Wire.json.parseToJsonElement(text) }.getOrNull() as? JsonObject
            ?: return null
        val id = root["id"]?.toContentOrNull() ?: return null
        val type = root["type"]?.toContentOrNull() ?: return null
        return InboundFrame(
            id = id,
            type = type,
            tsMs = root["ts_ms"]?.toLongOrNull(),
            cmd = root["cmd"]?.toContentOrNull(),
            ok = root["ok"]?.toBooleanOrNull(),
            args = root["args"] as? JsonObject,
            data = root["data"],
            error = root["error"] as? JsonObject,
        )
    }
}

/* JsonElement convenience extractors (avoid pulling in extra dependency). */

private fun JsonElement.toContentOrNull(): String? {
    val p = this as? kotlinx.serialization.json.JsonPrimitive ?: return null
    if (p is kotlinx.serialization.json.JsonNull) return null
    return p.content
}

private fun JsonElement.toLongOrNull(): Long? {
    val p = this as? JsonPrimitive ?: return null
    // Delegate to kotlinx.serialization's typed accessor so JSON numbers
    // (unquoted) and numeric strings both parse, and non-numerics return null.
    return p.longOrNull
}

private fun JsonElement.toBooleanOrNull(): Boolean? {
    val p = this as? JsonPrimitive ?: return null
    // Use the kotlinx-provided typed accessor: real JSON booleans (`true`/`false`,
    // unquoted) parse correctly; non-booleans yield null. Default at the call site.
    return p.booleanOrNull
}
