package com.tg2qq.stickerpanel.ui.theme

import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.darkColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.ui.graphics.Color

val Bg = Color(0xFF0E0F12)
val Surface = Color(0xFF16181C)
val Surface2 = Color(0xFF1D2025)
val Border = Color(0xFF333842)
val TextMain = Color(0xFFE6E7EA)
val TextDim = Color(0xFF9AA0A6)
val Accent = Color(0xFF2EC4B6)

private val DarkScheme = darkColorScheme(
    primary = Accent,
    onPrimary = Color(0xFF06110F),
    background = Bg,
    onBackground = TextMain,
    surface = Surface,
    onSurface = TextMain,
    surfaceVariant = Surface2,
    onSurfaceVariant = TextDim,
    outline = Border,
)

@Composable
fun TG2QQTheme(content: @Composable () -> Unit) {
    MaterialTheme(colorScheme = DarkScheme, content = content)
}
