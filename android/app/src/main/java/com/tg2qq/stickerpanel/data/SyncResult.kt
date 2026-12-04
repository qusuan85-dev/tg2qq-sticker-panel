package com.tg2qq.stickerpanel.data

/** 一次同步的统计。 */
data class SyncStats(
    val addedFiles: Int = 0,
    val skippedFiles: Int = 0,
    val failedFiles: Int = 0,
    val addedItems: Int = 0,
) {
    fun summary(): String =
        "新增 $addedItems 张表情（下载 $addedFiles 个文件，跳过 $skippedFiles，失败 $failedFiles）"
}
