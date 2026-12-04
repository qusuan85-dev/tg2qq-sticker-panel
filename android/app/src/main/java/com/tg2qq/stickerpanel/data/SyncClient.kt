package com.tg2qq.stickerpanel.data

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.Json
import okhttp3.OkHttpClient
import okhttp3.Request
import java.io.File
import java.io.IOException
import java.util.concurrent.TimeUnit

/** 局域网增量同步客户端：拉 manifest → 按 md5 差集只下载缺失的 thumb / media。 */
class SyncClient(private val baseUrl: String, private val token: String) {

    private val root: String = baseUrl.trimEnd('/')
    private val http = OkHttpClient.Builder()
        .connectTimeout(5, TimeUnit.SECONDS)
        .readTimeout(30, TimeUnit.SECONDS)
        .build()
    private val json = Json { ignoreUnknownKeys = true; isLenient = true }

    private data class Task(val packId: String, val kind: String, val dest: File)

    private fun request(path: String): Request =
        Request.Builder().url(root + path).header("X-Sync-Token", token).build()

    suspend fun fetchManifest(): VaultManifest = withContext(Dispatchers.IO) {
        http.newCall(request("/api/sync/manifest")).execute().use { resp ->
            if (!resp.isSuccessful) throw IOException("manifest HTTP ${resp.code}")
            val body = resp.body?.string().orEmpty()
            json.decodeFromString(VaultManifest.serializer(), body)
        }
    }

    suspend fun sync(
        repo: VaultRepository,
        manifest: VaultManifest,
        onProgress: (Int, Int) -> Unit = { _, _ -> },
    ): SyncStats = withContext(Dispatchers.IO) {
        val tasks = ArrayList<Task>()
        var skipped = 0
        var missingItems = 0
        for (pack in manifest.packs) {
            for (item in pack.items) {
                val thumb = repo.thumbFile(pack, item)
                val media = repo.mediaFile(pack, item)
                var itemMissing = false
                for ((kind, file) in listOf("thumb" to thumb, "media" to media)) {
                    if (file.isFile && file.length() > 0) {
                        skipped++
                    } else {
                        itemMissing = true
                        tasks.add(Task(pack.id, kind, file))
                    }
                }
                if (itemMissing) missingItems++
            }
        }

        var added = 0
        var failed = 0
        var done = 0
        for (t in tasks) {
            try {
                t.dest.parentFile?.mkdirs()
                val tmp = File(t.dest.parentFile, t.dest.name + ".part")
                http.newCall(request("/api/sync/file/${t.packId}/${t.kind}/${t.dest.name}")).execute().use { resp ->
                    if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}")
                    resp.body?.byteStream()?.use { input ->
                        tmp.outputStream().use { output -> input.copyTo(output) }
                    }
                }
                if (t.dest.exists()) t.dest.delete()
                tmp.renameTo(t.dest)
                added++
            } catch (e: Exception) {
                failed++
            }
            done++
            onProgress(done, tasks.size)
        }
        repo.save(manifest)
        SyncStats(addedFiles = added, skippedFiles = skipped, failedFiles = failed, addedItems = missingItems)
    }
}
