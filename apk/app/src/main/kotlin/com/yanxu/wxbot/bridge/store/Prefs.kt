package com.yanxu.wxbot.bridge.store

import android.content.Context
import androidx.datastore.preferences.core.Preferences
import androidx.datastore.preferences.core.booleanPreferencesKey
import androidx.datastore.preferences.core.edit
import androidx.datastore.preferences.core.stringPreferencesKey
import androidx.datastore.preferences.preferencesDataStore
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.map

/**
 * DataStore-backed settings. Three primary values: server host, server port,
 * auth_token. Plus an "enabled" flag that drives whether the foreground
 * BridgeService should run.
 *
 * All accessors are coroutine-friendly Flows so the Compose UI can recompose
 * automatically when the user updates a field.
 */

private val Context.dataStore by preferencesDataStore(name = "wxbot_prefs")

object PrefKeys {
    val HOST = stringPreferencesKey("host")
    val PORT = stringPreferencesKey("port")          // store as string for convenience
    val TOKEN = stringPreferencesKey("auth_token")
    val ENABLED = booleanPreferencesKey("enabled")
    val PACKAGES = stringPreferencesKey("packages") // comma-separated
}

data class Settings(
    val host: String = "",
    val port: Int = 9876,
    val token: String = "",
    val enabled: Boolean = false,
    val packages: List<String> = listOf("com.tencent.mm"),
) {
    val wsUrl: String? get() {
        val h = host.trim()
        if (h.isEmpty()) return null
        return "ws://$h:$port/"
    }
}

class Prefs(private val context: Context) {

    val flow: Flow<Settings> = context.dataStore.data.map { it.toSettings() }

    suspend fun update(transform: (Settings) -> Settings) {
        context.dataStore.edit { prefs ->
            val merged = transform(prefs.toSettings())
            prefs[PrefKeys.HOST] = merged.host
            prefs[PrefKeys.PORT] = merged.port.toString()
            prefs[PrefKeys.TOKEN] = merged.token
            prefs[PrefKeys.ENABLED] = merged.enabled
            prefs[PrefKeys.PACKAGES] = merged.packages.joinToString(",")
        }
    }

    /** One-shot read; useful from non-coroutine entry points (e.g. service start). */
    suspend fun snapshot(): Settings = flow.first()
}

private fun Preferences.toSettings(): Settings = Settings(
    host = this[PrefKeys.HOST].orEmpty(),
    port = this[PrefKeys.PORT]?.toIntOrNull() ?: 9876,
    token = this[PrefKeys.TOKEN].orEmpty(),
    enabled = this[PrefKeys.ENABLED] ?: false,
    packages = (this[PrefKeys.PACKAGES] ?: "com.tencent.mm")
        .split(",")
        .map { it.trim() }
        .filter { it.isNotEmpty() },
)
