package com.iris.app.ui.screens.gallery

import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.TimelineBucket
import java.time.LocalDate
import java.time.ZoneOffset
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class GalleryGridPlaceTest {

    private fun records(ids: IntRange) = ids.map { MediaRecord(index = it, dbId = it) }
    private fun landing(id: Int, exact: Boolean) = GalleryLanding("media-$id", exact)

    private val grid = GalleryGridPlace(
        listOf("on-this-day"),
        listOf(DateSection("Hoje", records(1..5)), DateSection("Ontem", records(6..300))),
    )

    @Test
    fun `items are counted after the rows above them and the headings`() {
        assertEquals(0, grid.indexOf("on-this-day"))
        assertEquals(1, grid.indexOf("header-Hoje"))
        assertEquals(2, grid.indexOf("media-1"))
        assertEquals(7, grid.indexOf("header-Ontem"))
        assertEquals(8, grid.indexOf("media-6"))
        assertNull(grid.indexOf("media-999"))
    }

    @Test
    fun `a day cut by the top of the list has no heading`() {
        val cut = GalleryGridPlace(emptyList(), listOf(DateSection("Hoje", records(1..5), headed = false), DateSection("Ontem", records(6..9))))
        assertEquals(0, cut.indexOf("media-1"))
        assertEquals(5, cut.indexOf("header-Ontem"))
        assertEquals(0, cut.scrollFor(landing(1, exact = true), null, GridScroll(40, 12))!!.index)
    }

    @Test
    fun `a jump lands on the day's heading, or on the item in the middle of a day`() {
        assertEquals(GridScroll(7, 0), grid.scrollFor(landing(6, exact = true), "media-2", GridScroll(3, 20)))
        assertEquals(GridScroll(9, 0), grid.scrollFor(landing(7, exact = true), "media-2", GridScroll(3, 20)))
    }

    @Test
    fun `the way back goes to the very top`() {
        assertEquals(GridScroll(0, 0), grid.scrollFor(GalleryLanding(null, exact = true), "media-200", GridScroll(202, 5)))
    }

    @Test
    fun `items added above are followed by the grid itself, so a scroll is not cut short`() {
        assertNull(grid.scrollFor(landing(30, exact = false), "media-30", GridScroll(8, 15)))
    }

    @Test
    fun `an item that moved far is scrolled to`() {
        assertEquals(GridScroll(252, 15), grid.scrollFor(landing(250, exact = false), "media-250", GridScroll(20, 15)))
    }

    @Test
    fun `a screen just recreated, or whose first item is gone, goes to the item kept`() {
        assertEquals(GridScroll(32, 15), grid.scrollFor(landing(30, exact = false), null, GridScroll(8, 15)))
        assertEquals(GridScroll(32, 15), grid.scrollFor(landing(30, exact = false), "media-999", GridScroll(8, 15)))
    }

    @Test
    fun `a screen recreated with a heading at its top goes back to the heading`() {
        val kept = GalleryLanding("media-6", exact = false, top = "header-Ontem")
        assertEquals(GridScroll(7, 15), grid.scrollFor(kept, null, GridScroll(6, 15)))
        // A grid that still has its first item keeps following that one.
        assertNull(grid.scrollFor(kept, "header-Ontem", GridScroll(6, 15)))
    }

    @Test
    fun `an item keeps its key when the catalogue's positions change`() {
        val before = MediaRecord(index = 40, dbId = 7)
        assertEquals(before.gridKey, before.copy(index = 39).gridKey)
        // A phone's item is not mistaken for a server's.
        assertNotEquals(before.gridKey, MediaRecord(index = -7, deviceUri = "content://media/7").gridKey)
    }

    @Test
    fun `months are grouped by year, undated items last`() {
        val years = timelineYears(
            listOf(
                TimelineBucket("2024-02", 3, 0), TimelineBucket("2024-01", 2, 3),
                TimelineBucket("2023-12", 4, 5), TimelineBucket("desconhecido", 1, 9),
            )
        )
        assertEquals(listOf(2024, 2023, null), years.map { it.year })
        assertEquals(listOf(5, 4, 1), years.map { it.count })
        assertEquals(listOf("2024-02", "2024-01"), years.first().months.map { it.month })
    }

    @Test
    fun `groupByDate buckets consecutive days and drops the top heading when cut`() {
        val today = LocalDate.of(2026, 6, 15)
        fun at(day: LocalDate, hour: Int, id: Int) = MediaRecord(
            index = id,
            dbId = id,
            fileMtime = day.atTime(hour, 0).toEpochSecond(ZoneOffset.UTC).toDouble(),
        )
        val records = listOf(
            at(today, 14, 1),
            at(today, 9, 2),
            at(today.minusDays(1), 18, 3),
            MediaRecord(index = 4, dbId = 4, fileMtime = null),
        )

        val fromTop = groupByDate(records, startsHere = true, zone = ZoneOffset.UTC, today = today)
        assertEquals(3, fromTop.size)
        assertTrue(fromTop[0].headed)
        assertEquals(listOf(1, 2), fromTop[0].records.map { it.dbId })
        assertEquals(listOf(3), fromTop[1].records.map { it.dbId })
        assertEquals(listOf(4), fromTop[2].records.map { it.dbId })

        val midWindow = groupByDate(records, startsHere = false, zone = ZoneOffset.UTC, today = today)
        assertFalse(midWindow[0].headed)
        assertTrue(midWindow[1].headed)
    }

    @Test
    fun `indexPositions maps each record gridKey to its flat index`() {
        val records = listOf(
            MediaRecord(index = 10, dbId = 42),
            MediaRecord(index = -3, deviceUri = "content://media/3"),
            MediaRecord(index = 11, dbId = 43),
        )
        assertEquals(
            mapOf<Any, Int>("media-42" to 0, -3 to 1, "media-43" to 2),
            indexPositions(records),
        )
    }
}
