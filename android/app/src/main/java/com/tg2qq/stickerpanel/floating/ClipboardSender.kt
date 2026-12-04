package com.tg2qq.stickerpanel.floating

import android.content.ClipData
import android.content.ClipboardManager
import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.net.Uri
import android.os.Build
import android.provider.MediaStore
import android.view.inputmethod.InputMethodManager
import androidx.core.content.FileProvider
import com.tg2qq.stickerpanel.util.Prefs
import java.io.File

/**
 * 贴纸发送通道。真机反馈：FileProvider 私有 URI 在 QQ/搜狗里常被拒绝（只显示【图片】却粘贴不动），
 * 因此默认走 **MediaStore 兼容写入**——把图片写进系统相册临时条目（`Pictures/StickerVault/`），
 * 得到对方一定有读权限的公开 content:// URI；并对**所有已启用输入法 + QQ/微信**显式授予读权限。
 *
 * 关键点：
 * - MIME 必须严格（gif→image/gif，png→image/png，jpg→image/jpeg），webp 先转真实 PNG，杜绝 octet-stream；
 * - 文件名带时间戳，避免输入法缓存旧图；
 * - 写入 IS_PENDING=1 → 写完置 0；发送前删除上一次的临时 URI，不污染相册。
 */
object StickerSender {

    data class Payload(val file: File, val mime: String, val ext: String)

    private const val ALBUM_DIR = "Pictures/StickerVault"

    private val CHAT_PACKAGES = listOf(
        "com.tencent.mobileqq", "com.tencent.mm", "com.tencent.tim",
    )

    // ------------------------------------------------------------------ //
    // 1) 解析真实文件与 MIME（必要时 webp→PNG）
    // ------------------------------------------------------------------ //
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
            bmp.recycle()
            out
        }.getOrNull()
    }

    // ------------------------------------------------------------------ //
    // 2) 写入公开 URI（MediaStore 兼容 / FileProvider 纯净）
    // ------------------------------------------------------------------ //
    fun writeMediaStore(ctx: Context, payload: Payload): Uri? {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) return null
        cleanupPrevious(ctx)
        val resolver = ctx.contentResolver
        val values = ContentValues().apply {
            put(MediaStore.Images.Media.DISPLAY_NAME, "sticker_${System.currentTimeMillis()}.${payload.ext}")
            put(MediaStore.Images.Media.MIME_TYPE, payload.mime)
            put(MediaStore.Images.Media.RELATIVE_PATH, ALBUM_DIR)
            put(MediaStore.Images.Media.IS_PENDING, 1)
        }
        val collection = MediaStore.Images.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY)
        val uri = resolver.insert(collection, values) ?: return null
        try {
            resolver.openOutputStream(uri)?.use { output ->
                payload.file.inputStream().use { input -> input.copyTo(output) }
            }
            val done = ContentValues().apply { put(MediaStore.Images.Media.IS_PENDING, 0) }
            resolver.update(uri, done, null, null)
        } catch (e: Exception) {
            runCatching { resolver.delete(uri, null, null) }
            return null
        }
        Prefs(ctx).lastMediaUri = uri.toString()
        return uri
    }

    fun writeFileProvider(ctx: Context, payload: Payload): Uri? =
        runCatching {
            FileProvider.getUriForFile(ctx, "${ctx.packageName}.fileprovider", payload.file)
        }.getOrNull()

    private fun cleanupPrevious(ctx: Context) {
        val prefs = Prefs(ctx)
        val old = prefs.lastMediaUri
        if (old.isNotEmpty()) {
            runCatching { ctx.contentResolver.delete(Uri.parse(old), null, null) }
            prefs.lastMediaUri = ""
        }
    }

    // ------------------------------------------------------------------ //
    // 3) 对所有已启用输入法 + QQ/微信授予 URI 读权限
    // ------------------------------------------------------------------ //
    fun grantToTargets(ctx: Context, uri: Uri) {
        val targets = HashSet<String>()
        runCatching {
            val imm = ctx.getSystemService(Context.INPUT_METHOD_SERVICE) as InputMethodManager
            imm.enabledInputMethodList.forEach { targets.add(it.packageName) }
        }
        targets.addAll(CHAT_PACKAGES)
        for (pkg in targets) {
            runCatching {
                ctx.grantUriPermission(pkg, uri, Intent.FLAG_GRANT_READ_URI_PERMISSION)
            }
        }
    }

    // ------------------------------------------------------------------ //
    // 4) 写剪贴板 / 分享
    // ------------------------------------------------------------------ //
    fun setClipboard(ctx: Context, uri: Uri) {
        val cm = ctx.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
        cm.setPrimaryClip(ClipData.newUri(ctx.contentResolver, "sticker", uri))
    }

    /** 长按兜底：系统分享到指定包（QQ/微信），走 ACTION_SEND + 读权限。 */
    fun share(ctx: Context, payload: Payload, targetPackage: String) {
        val uri = writeFileProvider(ctx, payload) ?: return
        grantToTargets(ctx, uri)
        val intent = Intent(Intent.ACTION_SEND).apply {
            type = payload.mime
            putExtra(Intent.EXTRA_STREAM, uri)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
            setPackage(targetPackage)
        }
        runCatching { ctx.startActivity(intent) }
    }
}
