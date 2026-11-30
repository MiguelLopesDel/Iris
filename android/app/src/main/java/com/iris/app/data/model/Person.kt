package com.iris.app.data.model

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

@Serializable
data class Person(
    @SerialName("id") val id: Int,
    // An unnamed person comes back as null. Without a default there is nothing
    // for coerceInputValues to fall back to, and one unnamed person fails the
    // decode of the entire persons response.
    @SerialName("name") val name: String = "",
    @SerialName("cover_face_id") val coverFaceId: Int? = null,
    @SerialName("media_count") val mediaCount: Int = 0,
    /** For someone marked only by hand: one of their media, as they have no face to show. */
    @SerialName("cover_thumbnail_url") val coverThumbnailUrl: String = ""
)

@Serializable
data class PersonsResponse(
    @SerialName("persons") val persons: List<Person> = emptyList()
)

/** One face found on a media, and who it is. */
@Serializable
data class DetectedFace(
    @SerialName("id") val id: Int,
    @SerialName("person_id") val personId: Int? = null,
    /** Put on its person by hand: grouping never moves it. */
    @SerialName("confirmed") val confirmed: Boolean = false
)

@Serializable
data class RecordFacesResponse(
    @SerialName("faces") val faces: List<DetectedFace> = emptyList()
)

@Serializable
data class PersonMediaIdsRequest(
    @SerialName("media_ids") val mediaIds: List<Int>
)

/** What a change to people answers: the person it made, or how many items it changed. */
@Serializable
data class PersonChangeResponse(
    @SerialName("ok") val ok: Boolean = false,
    @SerialName("person_id") val personId: Int? = null,
    @SerialName("count") val count: Int = 0
)

@Serializable
data class PersonMediaResponse(
    @SerialName("person_id") val personId: Int,
    @SerialName("person_name") val personName: String = "",
    @SerialName("total") val total: Int = 0,
    @SerialName("results") val results: List<MediaRecord> = emptyList()
)
