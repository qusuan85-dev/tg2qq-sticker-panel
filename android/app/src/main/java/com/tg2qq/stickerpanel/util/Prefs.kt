package com.tg2qq.stickerpanel.util

import android.content.Context

/** 轻量偏好设置（悬浮球大小/透明度/自动收起/上次同步地址）。 */
class Prefs(ctx: Context) {
    private val sp = ctx.getSharedPreferences("tg2qq", Context.MODE_PRIVATE)

    var floatingSizeDp: Int
        get() = sp.getInt("floating_size_dp", 56)
        set(v) = sp.edit().putInt("floating_size_dp", v).apply()

    var floatingAlpha: Float
        get() = sp.getFloat("floating_alpha", 0.85f)
        set(v) = sp.edit().putFloat("floating_alpha", v).apply()

    var autoCollapse: Boolean
        get() = sp.getBoolean("auto_collapse", true)
        set(v) = sp.edit().putBoolean("auto_collapse", v).apply()

    var lastServerUrl: String
        get() = sp.getString("server_url", "http://192.168.1.10:23388").orEmpty()
        set(v) = sp.edit().putString("server_url", v).apply()

    var lastServerToken: String
        get() = sp.getString("server_token", "").orEmpty()
        set(v) = sp.edit().putString("server_token", v).apply()
}
