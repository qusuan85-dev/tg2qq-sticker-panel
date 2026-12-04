package com.tg2qq.stickerpanel

import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.PhotoLibrary
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material.icons.filled.Sync
import androidx.compose.material3.Icon
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.lifecycle.viewmodel.compose.viewModel
import com.tg2qq.stickerpanel.ui.library.LibraryScreen
import com.tg2qq.stickerpanel.ui.library.LibraryViewModel
import com.tg2qq.stickerpanel.ui.settings.SettingsScreen
import com.tg2qq.stickerpanel.ui.settings.SettingsViewModel
import com.tg2qq.stickerpanel.ui.sync.SyncScreen
import com.tg2qq.stickerpanel.ui.sync.SyncViewModel
import com.tg2qq.stickerpanel.ui.theme.TG2QQTheme

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContent {
            TG2QQTheme { MainApp() }
        }
    }
}

@Composable
private fun MainApp() {
    var tab by remember { mutableIntStateOf(0) }
    val libraryVm: LibraryViewModel = viewModel()
    val syncVm: SyncViewModel = viewModel()
    val settingsVm: SettingsViewModel = viewModel()

    Scaffold(
        bottomBar = {
            NavigationBar {
                NavigationBarItem(
                    selected = tab == 0,
                    onClick = { tab = 0 },
                    icon = { Icon(Icons.Filled.PhotoLibrary, contentDescription = null) },
                    label = { Text("表情库") }
                )
                NavigationBarItem(
                    selected = tab == 1,
                    onClick = { tab = 1 },
                    icon = { Icon(Icons.Filled.Sync, contentDescription = null) },
                    label = { Text("同步") }
                )
                NavigationBarItem(
                    selected = tab == 2,
                    onClick = { tab = 2 },
                    icon = { Icon(Icons.Filled.Settings, contentDescription = null) },
                    label = { Text("设置") }
                )
            }
        }
    ) { inner ->
        Box(Modifier.fillMaxSize().padding(inner)) {
            when (tab) {
                0 -> LibraryScreen(libraryVm)
                1 -> SyncScreen(syncVm) { libraryVm.refresh() }
                else -> SettingsScreen(settingsVm)
            }
        }
    }
}
