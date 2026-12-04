package com.tg2qq.stickerpanel.data

import android.content.Context
import kotlinx.serialization.json.Json
import java.io.File

/** StickerVault 读写层：manifest 读写 + 文件定位 + md5 索引。 */
class VaultRepository(private val ctx: Context) {

    private val json = Json {
        ignoreUnknownKeys = true
        isLenient = true
        encodeDefaults = true
        prettyPrint = true
    }

    fun load(): VaultManifest {
        val f = VaultPaths.manifest(ctx)
        if (!f.isFile) return VaultManifest()
        return runCatching { json.decodeFromString(VaultManifest.serializer(), f.readText()) }
            .getOrElse { VaultManifest() }
    }

    fun save(manifest: VaultManifest) {
        val target = VaultPaths.manifest(ctx)
        target.parentFile?.mkdirs()
        val tmp = File(target.parentFile, "manifest.json.tmp")
        tmp.writeText(json.encodeToString(VaultManifest.serializer(), manifest))
        if (target.exists()) target.delete()
        tmp.renameTo(target)
    }

    fun md5Set(manifest: VaultManifest): Set<String> =
        manifest.packs.flatMap { p -> p.items.map { it.md5 } }.toSet()

    fun thumbFile(pack: VaultPack, item: VaultItem): File =
        VaultPaths.thumb(ctx, pack.id, item.md5, item.thumb_ext)

    fun mediaFile(pack: VaultPack, item: VaultItem): File =
        VaultPaths.media(ctx, pack.id, item.md5, item.media_ext)

    /** 本地占用空间（vault 目录总字节数）。 */
    fun storageBytes(): Long {
        val root = VaultPaths.root(ctx)
        if (!root.exists()) return 0L
        return root.walkTopDown().filter { it.isFile }.sumOf { it.length() }
    }

    fun clearThumbCache() {
        val root = VaultPaths.root(ctx)
        if (!root.exists()) return
        root.walkTopDown().filter { it.isFile && it.parentFile?.name == "thumb" }
            .forEach { runCatching { it.delete() } }
    }
}
