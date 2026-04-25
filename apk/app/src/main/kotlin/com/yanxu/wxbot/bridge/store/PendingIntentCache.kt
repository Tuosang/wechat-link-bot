package com.yanxu.wxbot.bridge.store

import android.app.PendingIntent

/**
 * Process-singleton LRU cache mapping notification `key` → its
 * [PendingIntent.contentIntent]. Used to satisfy `open_chat` requests:
 * the orchestrator references a notification key seen in a
 * `notification.posted` event and we re-fire the same PendingIntent
 * to bring WeChat back to that conversation.
 *
 * Capacity 50 (per PROTOCOL.md). When the cap is exceeded, the oldest
 * entry is evicted.
 */
object PendingIntentCache {
    private const val CAPACITY = 50

    // LinkedHashMap with accessOrder=true gives proper LRU semantics.
    private val map: LinkedHashMap<String, PendingIntent> =
        object : LinkedHashMap<String, PendingIntent>(CAPACITY, 0.75f, true) {
            override fun removeEldestEntry(eldest: MutableMap.MutableEntry<String, PendingIntent>): Boolean {
                return size > CAPACITY
            }
        }

    @Synchronized
    fun put(key: String, pi: PendingIntent) {
        map[key] = pi
    }

    @Synchronized
    fun get(key: String): PendingIntent? = map[key]

    @Synchronized
    fun remove(key: String) {
        map.remove(key)
    }

    @Synchronized
    fun clear() {
        map.clear()
    }

    @Synchronized
    fun size(): Int = map.size
}
