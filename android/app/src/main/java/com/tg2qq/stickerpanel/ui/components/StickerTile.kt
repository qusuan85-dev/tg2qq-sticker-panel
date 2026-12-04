package com.tg2qq.stickerpanel.ui.components

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.unit.dp
import coil.compose.AsyncImage
import com.tg2qq.stickerpanel.ui.theme.Surface2
import java.io.File

/** 通用表情缩略图格子（复用）。 */
@Composable
fun StickerThumb(file: File, onLongPress: () -> Unit = {}) {
    Box(
        Modifier.size(72.dp).clip(RoundedCornerShape(10.dp)).background(Surface2),
        contentAlignment = Alignment.Center
    ) {
        AsyncImage(model = file, contentDescription = null, modifier = Modifier.size(64.dp).padding(2.dp))
    }
}
