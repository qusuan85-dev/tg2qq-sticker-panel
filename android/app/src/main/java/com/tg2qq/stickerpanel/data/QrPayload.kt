package com.tg2qq.stickerpanel.data

import kotlinx.serialization.Serializable

/** PC 端二维码内容：{"url","token","version"}。 */
@Serializable
data class QrPayload(
    val url: String = "",
    val token: String = "",
    val version: Int = 1,
)
