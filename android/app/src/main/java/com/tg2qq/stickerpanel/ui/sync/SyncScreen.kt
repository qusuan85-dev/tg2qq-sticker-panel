package com.tg2qq.stickerpanel.ui.sync

import android.app.Activity
import android.content.Intent
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Button
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import com.tg2qq.stickerpanel.QrScanActivity

@Composable
fun SyncScreen(vm: SyncViewModel, onSynced: () -> Unit) {
    val ctx = LocalContext.current
    val scanner = rememberLauncherForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        if (result.resultCode == Activity.RESULT_OK) {
            result.data?.getStringExtra(QrScanActivity.EXTRA_SCAN_RESULT)?.let { vm.onScanned(it) }
        }
    }

    Column(Modifier.fillMaxSize().padding(12.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
        Text("局域网同步", style = MaterialTheme.typography.headlineSmall)
        Text(
            "在 PC 端托盘点「同步到手机…」，用手机扫二维码即可增量拉取（仅局域网，不上传数据）。",
            style = MaterialTheme.typography.bodySmall,
            color = MaterialTheme.colorScheme.onSurfaceVariant
        )
        OutlinedTextField(
            value = vm.url,
            onValueChange = { vm.url = it },
            label = { Text("PC 端地址") },
            singleLine = true,
            modifier = Modifier.fillMaxWidth()
        )
        OutlinedTextField(
            value = vm.token,
            onValueChange = { vm.token = it },
            label = { Text("Token") },
            singleLine = true,
            modifier = Modifier.fillMaxWidth()
        )
        Row(horizontalArrangement = Arrangement.spacedBy(10.dp)) {
            Button(onClick = {
                scanner.launch(Intent(ctx, QrScanActivity::class.java))
            }) { Text("扫码") }
            Button(onClick = { vm.startSync(onSynced) }, enabled = !vm.busy) { Text("开始同步") }
        }
        if (vm.busy) {
            LinearProgressIndicator(progress = { vm.progress }, modifier = Modifier.fillMaxWidth())
        }
        Text(vm.status, style = MaterialTheme.typography.bodyMedium)
    }
}
