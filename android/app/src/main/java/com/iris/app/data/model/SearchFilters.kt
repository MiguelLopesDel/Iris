package com.iris.app.data.model

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import java.time.LocalDate

@Serializable
data class YearFacet(
    @SerialName("year") val year: Int = 0,
    @SerialName("count") val count: Int = 0
)

@Serializable
data class LocationFacet(
    @SerialName("label") val label: String = "",
    @SerialName("count") val count: Int = 0
)

@Serializable
data class SourceFacet(
    @SerialName("key") val key: String = "",
    @SerialName("count") val count: Int = 0
)

/** What the search filter panel offers, each with its size (`/api/search/facets`). */
@Serializable
data class SearchFacets(
    @SerialName("years") val years: List<YearFacet> = emptyList(),
    @SerialName("locations") val locations: List<LocationFacet> = emptyList(),
    @SerialName("sources") val sources: List<SourceFacet> = emptyList()
)

/**
 * The search filters: a period (either end may be open), a place, an origin
 * ("camera", "screenshots", "whatsapp", "downloads"), a person and one of the
 * user's own albums. They combine.
 */
data class SearchFilters(
    val dateFrom: LocalDate? = null,
    val dateTo: LocalDate? = null,
    val location: String? = null,
    val source: String? = null,
    val personId: Int? = null,
    val personName: String = "",
    val collectionId: Int? = null,
    val collectionName: String = ""
) {
    val hasPeriod: Boolean get() = dateFrom != null || dateTo != null
    val isEmpty: Boolean get() = !hasPeriod && location == null && source == null && personId == null && collectionId == null

    /** How many filters are on (a period counts once), for the button's badge. */
    val activeCount: Int
        get() = listOf(hasPeriod, location != null, source != null, personId != null, collectionId != null).count { it }

    /** The query parameters the server reads. */
    fun toQuery(): Map<String, String> = buildMap {
        dateFrom?.let { put("date_from", it.toString()) }
        dateTo?.let { put("date_to", it.toString()) }
        location?.let { put("location", it) }
        source?.let { put("source", it) }
        personId?.let { put("person_id", it.toString()) }
        collectionId?.let { put(COLLECTION_IDS, it.toString()) }
    }
}

/** The query key of the album filter, which the API also declares as its own parameter. */
const val COLLECTION_IDS = "collection_ids"

/**
 * Moves the album from [filters] into the explicit `collection_ids` value, so the
 * request carries that key once (an album chosen elsewhere and in the filters both count).
 */
fun mergeCollectionIds(explicit: String, filters: Map<String, String>): Pair<String, Map<String, String>> {
    val chosen = filters[COLLECTION_IDS] ?: return explicit to filters
    val ids = (explicit.split(',') + chosen.split(',')).map { it.trim() }.filter { it.isNotEmpty() }.distinct()
    return ids.joinToString(",") to (filters - COLLECTION_IDS)
}
