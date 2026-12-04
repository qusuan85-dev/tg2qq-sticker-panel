package com.tg2qq.stickerpanel.ui.library

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.lazy.grid.GridCells
import androidx.compose.foundation.lazy.grid.LazyVerticalGrid
import androidx.compose.foundation.lazy.grid.items
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import coil.compose.AsyncImage
import com.tg2qq.stickerpanel.data.VaultItem
import com.tg2qq.stickerpanel.data.VaultPack
import com.tg2qq.stickerpanel.data.VaultRepository
import com.tg2qq.stickerpanel.ui.theme.Surface2

@Composable
fun LibraryScreen(vm: LibraryViewModel) {
    val ctx = LocalContext.current
    val repo = remember(ctx) { VaultRepository(ctx) }
    val query = vm.query.trim().lowercase()
    val pairs: List<Pair<VaultPack, VaultItem>> = remember(vm.manifest, query) {
        vm.manifest.packs.flatMap { p ->
            p.items.filter { item ->
                query.isEmpty() || item.tags.any { it.lowercase().contains(query) }
            }.map { p to it }
        }
    }

    Column(
        Modifier.fillMaxSize().padding(12.dp)
    ) {
        Text("表情库", style = MaterialTheme.typography.headlineSmall)
        Text(
            "${vm.manifest.packs.size} 个分组 · ${vm.manifest.packs.sumOf { it.items.size }} 张",
            style = MaterialTheme.typography.bodySmall,
            color = MaterialTheme.colorScheme.onSurfaceVariant
        )
        OutlinedTextField(
            value = vm.query,
            onValueChange = { vm.updateQuery(it) },
            label = { Text("搜索标签 / emoji") },
            singleLine = true,
            modifier = Modifier.fillMaxWidth().padding(vertical = 8.dp)
        )
        if (pairs.isEmpty()) {
            Text(
                "还没有表情 — 去「同步」页扫码从电脑增量导入",
                color = MaterialTheme.colorScheme.onSurfaceVariant,
                modifier = Modifier.padding(top = 16.dp)
            )
        } else {
            LazyVerticalGrid(
                columns = GridCells.Adaptive(84.dp),
                modifier = Modifier.fillMaxSize(),
                contentPadding = PaddingValues(4.dp),
                horizontalArrangement = Arrangement.spacedBy(8.dp),
                verticalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                items(pairs) { pair ->
                    val (pack, item) = pair
                    Column(horizontalAlignment = Alignment.CenterHorizontally) {
                        Box(
                            Modifier
                                .size(72.dp)
                                .clip(RoundedCornerShape(10.dp))
                                .background(Surface2),
                            contentAlignment = Alignment.Center
                        ) {
                            AsyncImage(
                                model = repo.thumbFile(pack, item),
                                contentDescription = item.tags.firstOrNull(),
                                modifier = Modifier.fillMaxSize().padding(4.dp),
                            )
                        }
                        Text(
                            if (item.is_animated) "GIF" else "PNG",
                            style = MaterialTheme.typography.labelSmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                    }
                }
            }
        }
    }
}
