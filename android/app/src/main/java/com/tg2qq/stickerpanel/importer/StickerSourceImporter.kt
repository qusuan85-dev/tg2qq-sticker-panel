package com.tg2qq.stickerpanel.importer

import android.content.Context
import com.tg2qq.stickerpanel.data.VaultRepository

/**
 * V2 扒图引擎统一接口（V1 预留）。V2 将挂载三个实现：
 * TelegramSourceImporter / OneBotSourceImporter / AlbumSourceImporter，
 * 三者最终都写入同一套 StickerVault 目录。
 */
interface StickerSourceImporter {
    val id: String
    val displayName: String
    suspend fun import(ctx: Context, repo: VaultRepository, onProgress: (Int, Int) -> Unit = { _, _ -> }): Int
}
