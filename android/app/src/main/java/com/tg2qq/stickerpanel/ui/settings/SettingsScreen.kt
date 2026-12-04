package com.tg2qq.stickerpanel.ui.settings

import android.content.Intent
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.FilterChip
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Slider
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import com.tg2qq.stickerpanel.floating.FloatingPanelService
import com.tg2qq.stickerpanel.util.Permissions

@Composable
fun SettingsScreen(vm: SettingsViewModel) {
    val ctx = LocalContext.current
    var size by remember { mutableIntStateOf(vm.sizeDp) }
    var alpha by remember { mutableFloatStateOf(vm.alpha) }
    var autoCollapse by remember { mutableStateOf(vm.autoCollapse) }

    Column(
        Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(12.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp)
    ) {
        Text("设置", style = MaterialTheme.typography.headlineSmall)

        Text("悬浮球大小：${size}dp")
        Slider(value = size.toFloat(), onValueChange = { size = it.toInt() }, valueRange = 40f..96f)
        Text("悬浮球透明度：%.2f".format(alpha))
        Slider(value = alpha, onValueChange = { alpha = it }, valueRange = 0.3f..1f)
        Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
            Text("点击发图后自动收起", Modifier.weight(1f))
            Switch(checked = autoCollapse, onCheckedChange = { autoCollapse = it })
        }
        Button(onClick = { vm.save(size, alpha, autoCollapse) }) { Text("保存设置") }

        Button(onClick = {
            if (!Permissions.canDrawOverlays(ctx)) {
                Permissions.requestOverlay(ctx)
            } else {
                ctx.startForegroundService(Intent(ctx, FloatingPanelService::class.java))
            }
        }) { Text("启动悬浮球") }
        Text(
            "首次使用需授予「显示在其他应用上层」权限；未授权会跳转系统设置。",
            style = MaterialTheme.typography.bodySmall,
            color = MaterialTheme.colorScheme.onSurfaceVariant
        )

        Text(vm.storageText, style = MaterialTheme.typography.bodyMedium)
        Button(onClick = { vm.clearThumbs() }) { Text("清理缩略图缓存") }

        Text("发送模式", style = MaterialTheme.typography.titleMedium)
        Text(
            "QQ 实测屏蔽标准输入法剪贴板图片粘贴，推荐「QQ 分享直发」。",
            style = MaterialTheme.typography.bodySmall,
            color = MaterialTheme.colorScheme.onSurfaceVariant
        )
        val modes = listOf(
            "qq_share" to "QQ 分享直发",
            "clipboard" to "剪贴板复制",
            "album" to "存相册",
        )
        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            modes.forEach { (key, label) ->
                FilterChip(
                    selected = vm.sendMode == key,
                    onClick = { vm.applySendMode(key) },
                    label = { Text(label) }
                )
            }
        }
        Text(
            when (vm.sendMode) {
                "qq_share" -> "点击表情→直接拉起 QQ 好友发送页（PNG/GIF 稳定）。"
                "clipboard" -> "写入剪贴板（适配微信/Telegram/支持粘贴的输入法）。"
                else -> "写入 DCIM/StickerVault，在 QQ 相册气泡里选第一张发送。"
            },
            style = MaterialTheme.typography.bodySmall,
            color = MaterialTheme.colorScheme.onSurfaceVariant
        )
    }
}
