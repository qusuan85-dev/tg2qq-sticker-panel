package com.tg2qq.stickerpanel.ui.settings

import android.app.Application
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.lifecycle.AndroidViewModel
import com.tg2qq.stickerpanel.data.VaultRepository
import com.tg2qq.stickerpanel.util.Prefs

class SettingsViewModel(app: Application) : AndroidViewModel(app) {
    private val repo = VaultRepository(app)
    private val prefs = Prefs(app)

    var sizeDp by mutableIntStateOf(prefs.floatingSizeDp)
    var alpha by mutableFloatStateOf(prefs.floatingAlpha)
    var autoCollapse by mutableStateOf(prefs.autoCollapse)
    var storageText by mutableStateOf("")
    var mediaStoreMode by mutableStateOf(prefs.mediaStoreMode)

    init { refreshStorage() }

    fun refreshStorage() {
        val bytes = repo.storageBytes()
        storageText = "本地占用：%.1f MB / %.2f GB".format(bytes / 1048576.0, bytes / 1073741824.0)
    }

    fun save(size: Int, a: Float, collapse: Boolean) {
        sizeDp = size; alpha = a; autoCollapse = collapse
        prefs.floatingSizeDp = size
        prefs.floatingAlpha = a
        prefs.autoCollapse = collapse
    }

    fun clearThumbs() {
        repo.clearThumbCache()
        refreshStorage()
    }

    fun setCompatMode(enabled: Boolean) {
        mediaStoreMode = enabled
        prefs.mediaStoreMode = enabled
    }
}
