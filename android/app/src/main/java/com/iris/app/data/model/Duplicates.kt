package com.iris.app.data.model

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

@Serializable
data class DuplicatesResponse(
    @SerialName("groups") val groups: List<DuplicateGroup> = emptyList()
)

/** Items that are the same picture, or nearly. */
@Serializable
data class DuplicateGroup(
    @SerialName("group_id") val groupId: Int = 0,
    @SerialName("items") val items: List<DuplicateItem> = emptyList()
)

@Serializable
data class DuplicateItem(
    @SerialName("index") val index: Int = 0,
    @SerialName("db_id") val dbId: Int? = null,
    @SerialName("arquivo") val arquivo: String = "",
    @SerialName("thumbnail_url") val thumbnailUrl: String = "",
    @SerialName("file_mtime") val fileMtime: Double? = null
)

/** What a change to an album answers: the id of the one it made, if any. */
@Serializable
data class AlbumChangeResponse(
    @SerialName("ok") val ok: Boolean = false,
    @SerialName("collection_id") val collectionId: Int? = null
)
