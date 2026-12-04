package com.tg2qq.stickerpanel.data

import android.content.Context
import java.io.File

/** StickerVault 目录规范（与 PC 端完全一致）。 */
object VaultPaths {
    fun root(ctx: Context): File = File(ctx.filesDir, "StickerVault")
    fun manifest(ctx: Context): File = File(root(ctx), "manifest.json")
    fun packDir(ctx: Context, packId: String): File = File(File(root(ctx), "packs"), packId)
    fun thumb(ctx: Context, packId: String, md5: String, ext: String): File =
        File(File(packDir(ctx, packId), "thumb"), "$md5.$ext")
    fun media(ctx: Context, packId: String, md5: String, ext: String): File =
        File(File(packDir(ctx, packId), "media"), "$md5.$ext")
}
