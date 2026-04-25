package com.yanxu.wxbot.bridge

import android.app.Application
import android.app.NotificationChannel
import android.app.NotificationManager
import android.os.Build
import com.yanxu.wxbot.bridge.store.Prefs

class BridgeApp : Application() {

    val prefs: Prefs by lazy { Prefs(applicationContext) }

    override fun onCreate() {
        super.onCreate()
        instance = this
        ensureForegroundChannel()
    }

    private fun ensureForegroundChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val nm = getSystemService(NotificationManager::class.java) ?: return
            val chan = NotificationChannel(
                CHANNEL_ID_BRIDGE,
                getString(R.string.fg_channel_name),
                NotificationManager.IMPORTANCE_LOW,
            ).apply {
                description = getString(R.string.fg_channel_desc)
                setShowBadge(false)
            }
            nm.createNotificationChannel(chan)
        }
    }

    companion object {
        const val CHANNEL_ID_BRIDGE = "wxbot_bridge_fg"

        // Crude but effective for a single-application process: BridgeApp is
        // guaranteed to be created before any activity/service.
        @Volatile private var instance: BridgeApp? = null
        fun get(): BridgeApp = instance!!
    }
}
