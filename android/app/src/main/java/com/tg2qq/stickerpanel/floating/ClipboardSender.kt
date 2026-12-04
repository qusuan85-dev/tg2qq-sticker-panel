package com.tg2qq.stickerpanel.floating

import android.content.ActivityNotFoundException
import android.content.ClipData
import android.content.ClipDescription
import android.content.ClipboardManager
import android.content.ComponentName
import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.media.MediaScannerConnection
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.provider.MediaStore
import android.view.inputmethod.InputMethodManager
import androidx.core.content.FileProvider
import java.io.File
import java.io.IOException

/** 发送模式。 */
enum class SendMode(val key: String, val label: String) {
    QQ_SHARE("qq_share", "QQ分享"),
    CLIPBOARD("clipboard", "剪贴板"),
    ALBUM("album", "存相册");

    companion object {
        fun from(key: String?): SendMode = values().firstOrNull { it.key == key } ?: QQ_SHARE
    }
}

/**
 * 贴纸发送策略（真机反馈：QQ 屏蔽标准输入法剪贴板图片粘贴 + MediaStore 跨进程授权限流）。
 *
 * - QQ_SHARE（默认）：FileProvider 私有 URI + ACTION_SEND + clipData 授权，定向拉起 QQ 好友发送页；
 * - CLIPBOARD：FileProvider URI 写剪贴板并声明 MIME（输入法通常无相册权限，不能用 MediaStore）；
 * - ALBUM：写入 DCIM/StickerVault 并触发相册扫描，方便从 QQ 相册气泡直接选。
 *
 * 任何环节异常都抛给调用方弹 Toast（含异常类型），不静默吞。
 */
object StickerSender {

    data class Payload(val file: File, val mime: String, val ext: String)

    private val CHAT_PACKAGES = listOf("com.tencent.mobileqq", "com.tencent.mm", "com.tencent.tim")

    /** 解析真实文件与严格 MIME（webp 先转真实 PNG）。 */
    fun resolve(ctx: Context, media: File, mediaExt: String): Payload? {
        if (!media.isFile || media.length() <= 0L) return null
        return when (mediaExt.lowercase()) {
            "gif" -> Payload(media, "image/gif", "gif")
            "png" -> Payload(media, "image/png", "png")
            "jpg", "jpeg" -> Payload(media, "image/jpeg", "jpg")
            else -> convertToPng(ctx, media)?.let { Payload(it, "image/png", "png") }
        }
    }

    private fun convertToPng(ctx: Context, src: File): File? {
        val bmp: Bitmap = BitmapFactory.decodeFile(src.absolutePath) ?: return null
        val out = File(ctx.cacheDir, "sticker_convert_${System.currentTimeMillis()}.png")
        return runCatching {
            out.outputStream().use { bmp.compress(Bitmap.CompressFormat.PNG, 100, it) }
            bmp.recycle(); out
        }.getOrNull()
    }

    fun fileProviderUri(ctx: Context, payload: Payload): Uri =
        FileProvider.getUriForFile(ctx, "${ctx.packageName}.fileprovider", payload.file)

    // ------------------------------------------------------------------ //
    // 模式一：QQ 分享直发
    // ------------------------------------------------------------------ //
    fun qqShare(ctx: Context, payload: Payload) {
        val uri = fileProviderUri(ctx, payload)
        val base = Intent(Intent.ACTION_SEND).apply {
            type = payload.mime
            putExtra(Intent.EXTRA_STREAM, uri)
            clipData = ClipData.newRawUri("", uri)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        // 优先定向拉起 QQ 好友发送页（跳过"发空间/我的电脑"二级弹窗）
        val jump = Intent(base).apply {
            component = ComponentName(
                "com.tencent.mobileqq",
                "com.tencent.mobileqq.activity.JumpActivity"
            )
        }
        try {
            ctx.startActivity(jump); return
        } catch (e: ActivityNotFoundException) {
            // 降级：只指定包名
        } catch (e: SecurityException) {
            // 降级
        }
        val byPkg = Intent(base).apply { setPackage("com.tencent.mobileqq") }
        try {
            ctx.startActivity(byPkg); return
        } catch (e: ActivityNotFoundException) {
        } catch (e: SecurityException) {
        }
        // 兜底：系统选择器
        ctx.startActivity(
            Intent.createChooser(Intent(base), "分享表情").addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        )
    }

    // ------------------------------------------------------------------ //
    // 模式二：剪贴板复制（FileProvider URI + 明确 MIME）
    // ------------------------------------------------------------------ //
    fun clipboardCopy(ctx: Context, payload: Payload): Uri {
        val uri = fileProviderUri(ctx, payload)
        grantToTargets(ctx, uri)
        val desc = ClipDescription("sticker", arrayOf(payload.mime))
        val clip = ClipData(desc, ClipData.Item(uri))
        val cm = ctx.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
        cm.setPrimaryClip(clip)
        return uri
    }

    // ------------------------------------------------------------------ //
    // 模式三：存相册（DCIM/StickerVault，触发相册扫描）
    // ------------------------------------------------------------------ //
    fun saveToAlbum(ctx: Context, payload: Payload) {
        val ts = System.currentTimeMillis()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            val resolver = ctx.contentResolver
            val values = ContentValues().apply {
                put(MediaStore.Images.Media.DISPLAY_NAME, "sticker_${ts}.${payload.ext}")
                put(MediaStore.Images.Media.MIME_TYPE, payload.mime)
                put(MediaStore.Images.Media.RELATIVE_PATH, Environment.DIRECTORY_DCIM + "/StickerVault")
                put(MediaStore.Images.Media.IS_PENDING, 1)
                put(MediaStore.Images.Media.DATE_ADDED, ts / 1000)
                put(MediaStore.Images.Media.DATE_TAKEN, ts)
            }
            val collection = MediaStore.Images.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY)
            val uri = resolver.insert(collection, values) ?: throw IOException("插入相册失败")
            resolver.openOutputStream(uri)?.use { out ->
                payload.file.inputStream().use { it.copyTo(out) }
            } ?: throw IOException("打开相册输出流失败")
            val done = ContentValues().apply {
                put(MediaStore.Images.Media.IS_PENDING, 0)
                put(MediaStore.Images.Media.DATE_ADDED, ts / 1000)
            }
            resolver.update(uri, done, null, null)
        } else {
            val dir = File(
                Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DCIM), "StickerVault"
            )
            if (!dir.exists() && !dir.mkdirs()) throw IOException("创建相册目录失败")
            val f = File(dir, "sticker_${ts}.${payload.ext}")
            f.outputStream().use { out -> payload.file.inputStream().use { it.copyTo(out) } }
            MediaScannerConnection.scanFile(ctx, arrayOf(f.absolutePath), arrayOf(payload.mime), null)
        }
    }

    // ------------------------------------------------------------------ //
    // 分享到指定包（长按菜单：分享到 QQ / 微信）
    // ------------------------------------------------------------------ //
    fun shareToPackage(ctx: Context, payload: Payload, targetPackage: String) {
        val uri = fileProviderUri(ctx, payload)
        grantToTargets(ctx, uri)
        val intent = Intent(Intent.ACTION_SEND).apply {
            type = payload.mime
            putExtra(Intent.EXTRA_STREAM, uri)
            clipData = ClipData.newRawUri("", uri)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
            setPackage(targetPackage)
        }
        ctx.startActivity(intent)
    }

    // ------------------------------------------------------------------ //
    // 授权：逐个包 try-catch，避免某个包抛 SecurityException 中断整体
    // ------------------------------------------------------------------ //
    fun grantToTargets(ctx: Context, uri: Uri) {
        val targets = HashSet<String>()
        runCatching {
            val imm = ctx.getSystemService(Context.INPUT_METHOD_SERVICE) as InputMethodManager
            imm.enabledInputMethodList.forEach { targets.add(it.packageName) }
        }
        targets.addAll(CHAT_PACKAGES)
        for (pkg in targets) {
            try {
                ctx.grantUriPermission(pkg, uri, Intent.FLAG_GRANT_READ_URI_PERMISSION)
            } catch (e: SecurityException) {
                // 单个包授权失败不影响其它包
            } catch (e: Exception) {
                // 忽略
            }
        }
    }
}
