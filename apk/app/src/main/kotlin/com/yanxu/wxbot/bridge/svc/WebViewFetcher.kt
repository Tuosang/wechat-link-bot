package com.yanxu.wxbot.bridge.svc

import android.annotation.SuppressLint
import android.content.Context
import android.os.Handler
import android.os.Looper
import android.util.Log
import android.webkit.WebView
import android.webkit.WebViewClient
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.TimeoutCancellationException
import kotlinx.coroutines.withTimeout
import org.json.JSONException
import org.json.JSONObject

/**
 * Renders an mp.weixin (or any other) URL inside a real Android WebView and
 * extracts the resulting full HTML.
 *
 * Why this exists: when we ask Mac-side curl to fetch a Sogou-derived
 * mp.weixin signed URL (with `timestamp/signature/ver` query params) the
 * server frequently returns a 32 KB error/challenge page instead of the
 * article — even with the WeChat in-app UA. The signed URL appears to be
 * fingerprinted on (IP + UA + JS-challenge). A real WebView running on the
 * Android side runs the JS challenge, follows redirects with cookies, and
 * mp.weixin then serves the full article HTML (700 KB+).
 *
 * The fetcher is invoked when Mac sends a `fetch_via_webview` request after
 * its own curl path produced a response that looks like the throttle page.
 *
 * Implementation notes:
 *   - WebView creation must happen on the main thread (Android requirement).
 *   - The WebView is **not** attached to any view hierarchy. We rely on
 *     setLayoutParams / measure(0,0) being unnecessary — the Android renderer
 *     still loads the page in a detached WebView for JS execution / cookies.
 *   - We use the same User-Agent string as the Mac-side curl path
 *     ([_DEFAULT_UA] in obsidian_writer) so mp.weixin's per-UA gating treats
 *     us identically — what differs is the JS execution + IP origin.
 *   - After `onPageFinished` we wait an extra 1.5 s before grabbing the
 *     outerHTML so mp.weixin's lazy-loaded body (IntersectionObserver) has
 *     time to populate. This is heuristic; 25 s overall timeout caps it.
 */
object WebViewFetcher {

    private const val TAG = "WebViewFetcher"

    /**
     * Must match [_DEFAULT_UA] in `orchestrator/src/wxbot/obsidian_writer.py`.
     * If the two diverge, mp.weixin's per-UA fingerprint may serve different
     * pages to curl vs. WebView, defeating the fallback comparison logic.
     */
    private const val WECHAT_UA =
        "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) " +
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 " +
            "MicroMessenger/8.0.40(0x18002830) NetType/WIFI Language/zh_CN"

    /**
     * Extra delay after `onPageFinished` to let mp.weixin's lazy-load JS
     * (IntersectionObserver on the article body) populate the DOM.
     */
    private const val LAZY_LOAD_SETTLE_MS = 1500L

    /**
     * Load [url] in a detached WebView and return the resulting outerHTML, or
     * `null` if the page failed to load / timed out / returned no HTML.
     *
     * Safe to call from any coroutine; internally hops to the main thread for
     * WebView construction and back.
     *
     * @param context Application context (NOT an Activity context — must
     *                outlive the call site).
     * @param url Absolute URL to load.
     * @param timeoutMs Hard cap on total wall time; the call returns null
     *                  on timeout and the WebView is destroyed.
     */
    suspend fun fetchHtml(
        context: Context,
        url: String,
        timeoutMs: Long = 25_000L,
    ): FetchResult {
        return try {
            withTimeout(timeoutMs) { fetchInternal(context.applicationContext, url) }
        } catch (e: TimeoutCancellationException) {
            Log.w(TAG, "fetchHtml: timeout after ${timeoutMs}ms for $url")
            FetchResult(html = null, finalUrl = url, errorCode = "timeout", errorMessage = "WebView load timed out after ${timeoutMs}ms")
        } catch (t: Throwable) {
            Log.w(TAG, "fetchHtml: exception ${t.message}")
            FetchResult(html = null, finalUrl = url, errorCode = "fetch_failed", errorMessage = t.message ?: t.javaClass.simpleName)
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    private suspend fun fetchInternal(appCtx: Context, url: String): FetchResult {
        val deferred = CompletableDeferred<FetchResult>()
        val mainHandler = Handler(Looper.getMainLooper())

        mainHandler.post {
            // WebView construction MUST run on the main thread — Android
            // crashes with "Only the original thread that created a view
            // hierarchy can touch its views" otherwise.
            val wv: WebView = try {
                WebView(appCtx)
            } catch (t: Throwable) {
                Log.e(TAG, "WebView construction failed: ${t.message}")
                deferred.complete(
                    FetchResult(
                        html = null,
                        finalUrl = url,
                        errorCode = "fetch_failed",
                        errorMessage = "WebView ctor: ${t.message}",
                    )
                )
                return@post
            }

            // Tracks the most recent URL the WebView resolved to (post-redirect).
            // We update from onPageFinished so the response can carry the
            // canonical mp.weixin permalink (handy when the input was a
            // signed/expiring share URL).
            var resolvedUrl = url
            // Guard against extracting twice if the page fires onPageFinished
            // multiple times (mp.weixin tends to do so when its JS rewrites
            // history.replaceState). We only honour the first completion.
            var harvested = false

            try {
                with(wv.settings) {
                    javaScriptEnabled = true
                    domStorageEnabled = true
                    userAgentString = WECHAT_UA
                    // Allow cross-origin XHR / fetch the article uses to load
                    // images and asset bundles. mp.weixin won't render the
                    // body without these.
                    @Suppress("DEPRECATION")
                    allowFileAccess = false
                    @Suppress("DEPRECATION")
                    allowContentAccess = false
                    loadsImagesAutomatically = true
                    blockNetworkImage = false
                    mediaPlaybackRequiresUserGesture = true
                }

                wv.webViewClient = object : WebViewClient() {
                    override fun onPageFinished(view: WebView?, finishedUrl: String?) {
                        if (finishedUrl != null) resolvedUrl = finishedUrl
                        if (harvested) return
                        harvested = true
                        // Wait for lazy-loaded body to settle, then extract.
                        mainHandler.postDelayed({
                            try {
                                view?.evaluateJavascript(
                                    "(function(){return document.documentElement.outerHTML;})();",
                                ) { jsonString ->
                                    val html = decodeEvaluatedJsString(jsonString)
                                    if (!deferred.isCompleted) {
                                        if (html.isNullOrEmpty()) {
                                            deferred.complete(
                                                FetchResult(
                                                    html = null,
                                                    finalUrl = resolvedUrl,
                                                    errorCode = "fetch_failed",
                                                    errorMessage = "evaluateJavascript returned empty",
                                                )
                                            )
                                        } else {
                                            deferred.complete(
                                                FetchResult(
                                                    html = html,
                                                    finalUrl = resolvedUrl,
                                                    errorCode = null,
                                                    errorMessage = null,
                                                )
                                            )
                                        }
                                    }
                                    teardown(wv)
                                }
                            } catch (t: Throwable) {
                                if (!deferred.isCompleted) {
                                    deferred.complete(
                                        FetchResult(
                                            html = null,
                                            finalUrl = resolvedUrl,
                                            errorCode = "fetch_failed",
                                            errorMessage = "evaluateJavascript threw: ${t.message}",
                                        )
                                    )
                                }
                                teardown(wv)
                            }
                        }, LAZY_LOAD_SETTLE_MS)
                    }

                    override fun onReceivedError(
                        view: WebView?,
                        errorCode: Int,
                        description: String?,
                        failingUrl: String?,
                    ) {
                        // Only surface failures for the main resource — sub-
                        // resources (images, JS bundles) often fail without
                        // breaking the article DOM.
                        if (failingUrl != null && failingUrl == url && !harvested) {
                            harvested = true
                            if (!deferred.isCompleted) {
                                deferred.complete(
                                    FetchResult(
                                        html = null,
                                        finalUrl = url,
                                        errorCode = "fetch_failed",
                                        errorMessage = "WebView onReceivedError $errorCode: $description",
                                    )
                                )
                            }
                            teardown(wv)
                        }
                    }
                }

                wv.loadUrl(
                    url,
                    mapOf(
                        "Referer" to "https://servicewechat.com/",
                        "Accept-Language" to "zh-CN,zh;q=0.9,en;q=0.8",
                    ),
                )
            } catch (t: Throwable) {
                Log.w(TAG, "WebView load setup failed: ${t.message}")
                if (!deferred.isCompleted) {
                    deferred.complete(
                        FetchResult(
                            html = null,
                            finalUrl = url,
                            errorCode = "fetch_failed",
                            errorMessage = "loadUrl setup: ${t.message}",
                        )
                    )
                }
                teardown(wv)
            }
        }

        return deferred.await()
    }

    /** Tear down a detached WebView from the main thread to release native resources. */
    private fun teardown(wv: WebView) {
        Handler(Looper.getMainLooper()).post {
            try {
                wv.stopLoading()
                wv.webViewClient = WebViewClient()
                wv.loadUrl("about:blank")
                wv.clearHistory()
                wv.removeAllViews()
                wv.destroy()
            } catch (t: Throwable) {
                Log.w(TAG, "teardown ignored: ${t.message}")
            }
        }
    }

    /**
     * `WebView.evaluateJavascript` returns the value as a JSON-encoded string —
     * an HTML string is wrapped in double quotes with embedded escapes. We
     * parse it back to plain HTML; if parsing fails we fall back to a naive
     * unwrap so we don't lose the response on a kotlinx.serialization quirk.
     */
    private fun decodeEvaluatedJsString(jsonString: String?): String? {
        if (jsonString.isNullOrEmpty() || jsonString == "null") return null
        return try {
            // Wrap in an object so org.json doesn't choke on a bare string
            // (some Android versions reject JSON whose root is a primitive).
            JSONObject("{\"v\":$jsonString}").optString("v", "")
                .takeIf { it.isNotEmpty() }
        } catch (e: JSONException) {
            // Fallback: strip surrounding quotes + unescape the common cases.
            val inner = if (jsonString.startsWith("\"") && jsonString.endsWith("\"") && jsonString.length >= 2) {
                jsonString.substring(1, jsonString.length - 1)
            } else {
                jsonString
            }
            inner.replace("\\\"", "\"")
                .replace("\\n", "\n")
                .replace("\\r", "\r")
                .replace("\\t", "\t")
                .replace("\\\\", "\\")
                .ifEmpty { null }
        }
    }

    /** Result carrier for [fetchHtml]. */
    data class FetchResult(
        val html: String?,
        val finalUrl: String,
        val errorCode: String?,
        val errorMessage: String?,
    ) {
        val isSuccess: Boolean get() = html != null && errorCode == null
    }
}
