package com.tg2qq.stickerpanel.ui.sync

import android.app.Application
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.tg2qq.stickerpanel.data.QrPayload
import com.tg2qq.stickerpanel.data.SyncClient
import com.tg2qq.stickerpanel.data.VaultRepository
import com.tg2qq.stickerpanel.util.Prefs
import kotlinx.coroutines.launch
import kotlinx.serialization.json.Json

class SyncViewModel(app: Application) : AndroidViewModel(app) {
    private val repo = VaultRepository(app)
    private val prefs = Prefs(app)

    var url by mutableStateOf(prefs.lastServerUrl)
    var token by mutableStateOf(prefs.lastServerToken)
    var status by mutableStateOf("扫描 PC 端二维码，或手动填写地址与 Token")
    var busy by mutableStateOf(false)
    var progress by mutableStateOf(0f)

    fun onScanned(text: String) {
        val payload = runCatching { Json.decodeFromString(QrPayload.serializer(), text) }.getOrNull()
        if (payload != null && payload.url.isNotEmpty()) {
            url = payload.url
            token = payload.token
            status = "已识别：${payload.url}"
        } else {
            status = "二维码内容无法识别"
        }
    }

    fun startSync(onDone: () -> Unit = {}) {
        if (busy) return
        busy = true
        progress = 0f
        status = "正在拉取 manifest…"
        viewModelScope.launch {
            try {
                val client = SyncClient(url.trim(), token.trim())
                val manifest = client.fetchManifest()
                status = "开始增量同步（共 ${manifest.packs.sumOf { it.items.size }} 张）…"
                val stats = client.sync(repo, manifest) { d, t ->
                    progress = if (t > 0) d.toFloat() / t else 0f
                    status = "下载文件 $d/$t"
                }
                prefs.lastServerUrl = url.trim()
                prefs.lastServerToken = token.trim()
                status = stats.summary()
                onDone()
            } catch (e: Exception) {
                status = "同步失败：${e.message}"
            } finally {
                busy = false
                progress = 1f
            }
        }
    }
}
