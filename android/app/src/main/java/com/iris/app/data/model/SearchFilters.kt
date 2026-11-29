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
 * ("camera", "screenshots", "whatsapp", "downloads") and a person. They combine.
 */
data class SearchFilters(
    val dateFrom: LocalDate? = null,
    val dateTo: LocalDate? = null,
    val location: String? = null,
    val source: String? = null,
    val personId: Int? = null,
    val personName: String = ""
) {
    val hasPeriod: Boolean get() = dateFrom != null || dateTo != null
    val isEmpty: Boolean get() = !hasPeriod && location == null && source == null && personId == null

    /** How many filters are on (a period counts once), for the button's badge. */
    val activeCount: Int
        get() = listOf(hasPeriod, location != null, source != null, personId != null).count { it }

    /** The query parameters the server reads. */
    fun toQuery(): Map<String, String> = buildMap {
        dateFrom?.let { put("date_from", it.toString()) }
        dateTo?.let { put("date_to", it.toString()) }
        location?.let { put("location", it) }
        source?.let { put("source", it) }
        personId?.let { put("person_id", it.toString()) }
    }
}
