package com.tg2qq.stickerpanel.ui.library

import android.app.Application
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.lifecycle.AndroidViewModel
import com.tg2qq.stickerpanel.data.VaultManifest
import com.tg2qq.stickerpanel.data.VaultRepository

class LibraryViewModel(app: Application) : AndroidViewModel(app) {
    private val repo = VaultRepository(app)

    var manifest by mutableStateOf(VaultManifest())
        private set
    var query by mutableStateOf("")

    init { refresh() }

    fun refresh() {
        manifest = repo.load()
    }

    fun updateQuery(q: String) { query = q }
}
