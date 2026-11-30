package com.iris.app.data.model

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

@Serializable
data class IrisCollection(
    @SerialName("id") val id: Int,
    // Defaults so a null name degrades to an unnamed entry instead of failing
    // the whole response — see the note in Person.
    @SerialName("name") val name: String = "",
    @SerialName("count") val count: Int = 0,
    /** The most recently added item's thumbnail; empty for an empty album or an older server. */
    @SerialName("cover_url") val coverUrl: String = "",
    /** Whether a person chose the cover; otherwise it is the newest item. */
    @SerialName("cover_chosen") val coverChosen: Boolean = false
)

/**
 * An album the library makes by itself: everything ("all"), by kind ("videos",
 * "audio", "gifs"), by origin ("camera", "screenshots", "whatsapp",
 * "downloads") or the hearted ("favorites").
 */
@Serializable
data class SmartAlbum(
    @SerialName("key") val key: String = "",
    @SerialName("count") val count: Int = 0,
    @SerialName("cover_url") val coverUrl: String = ""
)

@Serializable
data class SmartAlbumsResponse(
    @SerialName("albums") val albums: List<SmartAlbum> = emptyList()
)

@Serializable
data class CollectionsResponse(
    @SerialName("collections") val collections: List<IrisCollection> = emptyList()
)

@Serializable
data class CollectionMembersResponse(
    // The server's public endpoint returns `records` and `db_ids`.  Keep
    // `members` as a compatibility fallback for older Iris servers.
    @SerialName("records") val records: List<MediaRecord> = emptyList(),
    @SerialName("members") val members: List<MediaRecord> = emptyList()
)

@Serializable
data class IrisConcept(
    @SerialName("id") val id: Int,
    @SerialName("name") val name: String = "",
    @SerialName("description") val description: String? = null,
    @SerialName("reference_count") val referenceCount: Int = 0,
    @SerialName("match_count") val matchCount: Int = 0
)

@Serializable
data class ConceptsResponse(
    @SerialName("concepts") val concepts: List<IrisConcept> = emptyList()
)

/** What adding items to an album did: how many were not in it yet. */
@Serializable
data class CollectionMembersAdded(
    @SerialName("added") val added: Int = 0
)
