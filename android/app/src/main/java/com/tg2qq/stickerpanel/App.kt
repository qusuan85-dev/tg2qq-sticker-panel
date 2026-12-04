package com.tg2qq.stickerpanel

import android.app.Application
import android.app.NotificationChannel
import android.app.NotificationManager
import android.os.Build

class App : Application() {
    override fun onCreate() {
        super.onCreate()
        createChannel()
    }

    private fun createChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val channel = NotificationChannel(
                CHANNEL_FLOATING,
                "悬浮表情面板",
                NotificationManager.IMPORTANCE_LOW
            ).apply { description = "保持悬浮球运行的常驻通知" }
            val nm = getSystemService(NotificationManager::class.java)
            nm?.createNotificationChannel(channel)
        }
    }

    companion object {
        const val CHANNEL_FLOATING = "floating_panel"
    }
}
