package com.tg2qq.stickerpanel.floating

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.net.Uri

/**
 * 把表情写入系统剪贴板。为常见聊天包授予读 URI 权限，保证粘贴时能读到原始文件
 * （透明 GIF / PNG 完整保留动画与透明通道）。
 *
 * 注意：Android 10+ 后台应用禁止写剪贴板；本方法必须在悬浮窗**获得瞬时焦点**时调用
 * （见 FloatingPanelService.sendSticker 的 focus 切换）。
 */
object ClipboardSender {
    private val CHAT_PACKAGES = listOf(
        "com.tencent.mobileqq",   // QQ
        "com.tencent.mm",         // 微信
        "com.tencent.tim",        // TIM
    )

    fun send(ctx: Context, uri: Uri, mime: String) {
        for (pkg in CHAT_PACKAGES) {
            runCatching {
                ctx.grantUriPermission(pkg, uri, Intent.FLAG_GRANT_READ_URI_PERMISSION)
            }
        }
        val cm = ctx.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
        // newUri 会通过 ContentResolver.getType(uri) 自动带上 FileProvider 推断的 MIME
        val clip = ClipData.newUri(ctx.contentResolver, "sticker", uri)
        cm.setPrimaryClip(clip)
    }
}
