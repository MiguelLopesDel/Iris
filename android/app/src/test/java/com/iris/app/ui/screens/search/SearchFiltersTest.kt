package com.iris.app.ui.screens.search

import com.iris.app.data.model.SearchFacets
import com.iris.app.data.model.SearchFilters
import kotlinx.serialization.json.Json
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.time.LocalDate

class SearchFiltersTest {
    private val today = LocalDate.of(2026, 11, 29)

    @Test
    fun `a period reads by its shortest true name`() {
        assertNull(periodLabel(null, null, today))
        assertEquals(PeriodLabel.ThisMonth, periodLabel(LocalDate.of(2026, 11, 1), today, today))
        assertEquals(PeriodLabel.ThisYear, periodLabel(LocalDate.of(2026, 1, 1), today, today))
        assertEquals(PeriodLabel.Year(2024), periodLabel(LocalDate.of(2024, 1, 1), LocalDate.of(2024, 12, 31), today))
        val from = LocalDate.of(2024, 2, 1)
        val to = LocalDate.of(2024, 3, 10)
        assertEquals(PeriodLabel.Range(from, to), periodLabel(from, to, today))
        assertEquals(PeriodLabel.Since(from), periodLabel(from, null, today))
        assertEquals(PeriodLabel.Until(to), periodLabel(null, to, today))
    }

    @Test
    fun `filters become the server's query parameters`() {
        val filters = SearchFilters(
            dateFrom = LocalDate.of(2024, 1, 1),
            dateTo = LocalDate.of(2024, 12, 31),
            location = "Paraty, BR",
            source = "camera",
            personId = 7,
            personName = "Ana",
        )

        assertEquals(
            mapOf(
                "date_from" to "2024-01-01",
                "date_to" to "2024-12-31",
                "location" to "Paraty, BR",
                "source" to "camera",
                "person_id" to "7",
            ),
            filters.toQuery(),
        )
        assertEquals(4, filters.activeCount)
        assertTrue(SearchFilters().toQuery().isEmpty())
    }

    @Test
    fun `a search runs with text or with a filter`() {
        assertFalse(SearchUiState().canSearch)
        assertFalse(SearchUiState(query = "a").canSearch)
        assertTrue(SearchUiState(query = "praia").canSearch)
        assertTrue(SearchUiState(filters = SearchFilters(location = "Paraty, BR")).canSearch)
    }

    @Test
    fun `the panel's options decode from the real server`() {
        val fixture = File(javaClass.classLoader!!.getResource("fixtures/search_facets.json")!!.toURI()).readText()
        val facets = Json { ignoreUnknownKeys = true }.decodeFromString<SearchFacets>(fixture)

        assertTrue(facets.years.isNotEmpty())
        assertTrue(facets.locations.all { it.label.isNotBlank() && it.count > 0 })
    }
}
