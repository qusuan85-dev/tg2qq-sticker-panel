package com.tg2qq.stickerpanel.data

import kotlinx.serialization.Serializable

@Serializable
data class VaultManifest(
    val schema_version: Int = 1,
    val updated_at: Long = 0L,
    val device_id: String = "",
    val groups: List<VaultGroup> = emptyList(),
    val packs: List<VaultPack> = emptyList(),
)

@Serializable
data class VaultGroup(
    val id: String,
    val name: String = "",
    val sort_order: Int = 0,
    val updated_at: Long = 0L,
)

@Serializable
data class VaultPack(
    val id: String,
    val title: String = "",
    val source: String = "telegram",
    val group_id: String = "grp_default",
    val updated_at: Long = 0L,
    val items: List<VaultItem> = emptyList(),
)

@Serializable
data class VaultItem(
    val md5: String,
    val media_ext: String = "gif",
    val thumb_ext: String = "png",
    val is_animated: Boolean = false,
    val width: Int = 0,
    val height: Int = 0,
    val size_bytes: Long = 0L,
    val tags: List<String> = emptyList(),
    val created_at: Long = 0L,
)
