package com.iris.app.ui.screens.gallery

import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.TimelineBucket
import com.iris.app.data.model.TimelineDayBucket
import com.iris.app.data.model.TimelineResponse
import java.time.DayOfWeek
import java.time.LocalDate
import java.time.YearMonth
import java.time.ZoneOffset
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class GalleryCalendarTest {

    private fun sampleResponse(): TimelineResponse = TimelineResponse(
        total = 25,
        buckets = listOf(
            TimelineBucket("2024-06", count = 8, offset = 0),
            TimelineBucket("2024-03", count = 5, offset = 8),
            TimelineBucket("2019-11", count = 7, offset = 13),
            TimelineBucket("2008-01", count = 3, offset = 20),
            TimelineBucket("desconhecido", count = 2, offset = 23),
        ),
        days = listOf(
            TimelineDayBucket("2024-06-15", count = 5, offset = 0),
            TimelineDayBucket("2024-06-02", count = 3, offset = 5),
            TimelineDayBucket("2024-03-20", count = 5, offset = 8),
            TimelineDayBucket("2019-11-10", count = 7, offset = 13),
            TimelineDayBucket("2008-01-04", count = 3, offset = 20),
            TimelineDayBucket("desconhecido", count = 2, offset = 23),
        ),
    )

    @Test
    fun `CalendarIndex aggregates day, month, year, decade, and undated counts`() {
        val index = CalendarIndex.from(sampleResponse())

        assertTrue(index.hasDayData)
        assertEquals(5, index.dayCounts[LocalDate.of(2024, 6, 15)])
        assertEquals(8, index.monthCounts[YearMonth.of(2024, 6)])
        assertEquals(13, index.yearCounts[2024])
        assertEquals(7, index.yearCounts[2019])
        assertEquals(3, index.yearCounts[2008])
        assertEquals(mapOf(2020 to 13, 2010 to 7, 2000 to 3), index.decadeCounts)
        assertEquals(listOf(2020, 2010, 2000), index.decadesDescending)
        assertEquals("desconhecido", index.undatedKey)
        assertEquals(2, index.undatedCount)
        assertEquals(YearMonth.of(2024, 6), index.newestMonth)
        assertEquals(YearMonth.of(2008, 1), index.oldestMonth)
    }

    @Test
    fun `opens on the current gallery month and year in DAYS mode`() {
        val index = CalendarIndex.from(sampleResponse())
        val state = CalendarState.initial(index, currentDate = LocalDate.of(2019, 11, 10))

        assertEquals(CalendarLevel.DAYS, state.level)
        assertEquals(YearMonth.of(2019, 11), state.displayMonth)
        assertEquals(2019, state.displayYear)
        assertEquals(2010, state.displayDecade)
    }

    @Test
    fun `falls back to MONTHS mode when server does not send day buckets`() {
        val monthOnly = sampleResponse().copy(days = emptyList())
        val index = CalendarIndex.from(monthOnly)
        val state = CalendarState.initial(index, currentDate = LocalDate.of(2024, 3, 20))

        assertFalse(index.hasDayData)
        assertEquals(CalendarLevel.MONTHS, state.level)
        assertEquals(2024, state.displayYear)
        assertEquals(2020, state.displayDecade)
    }

    @Test
    fun `drill up and drill down transitions follow Days - Months - Years - Decades`() {
        val index = CalendarIndex.from(sampleResponse())
        var state = CalendarState.initial(index, currentDate = LocalDate.of(2024, 6, 15))

        // Days -> Months
        state = state.openMonths()
        assertEquals(CalendarLevel.MONTHS, state.level)
        assertEquals(2024, state.displayYear)

        // Months -> Years
        state = state.openYears()
        assertEquals(CalendarLevel.YEARS, state.level)
        assertEquals(2020, state.displayDecade)

        // Years -> Decades
        state = state.openDecades()
        assertEquals(CalendarLevel.DECADES, state.level)

        // Decades -> Years (2010s) -> Months (2019) -> Days (2019-11)
        state = state.selectDecade(2010)
        assertEquals(CalendarLevel.YEARS, state.level)
        assertEquals(2010, state.displayDecade)

        state = state.selectYear(2019)
        assertEquals(CalendarLevel.MONTHS, state.level)
        assertEquals(2019, state.displayYear)

        state = state.selectMonth(YearMonth.of(2019, 11))
        assertEquals(CalendarLevel.DAYS, state.level)
        assertEquals(YearMonth.of(2019, 11), state.displayMonth)
    }

    @Test
    fun `tapping year directly from DAYS jumps straight to YEARS`() {
        val index = CalendarIndex.from(sampleResponse())
        val state = CalendarState.initial(index, currentDate = LocalDate.of(2024, 6, 15))
            .openYears()

        assertEquals(CalendarLevel.YEARS, state.level)
        assertEquals(2024, state.displayYear)
        assertEquals(2020, state.displayDecade)
    }

    @Test
    fun `stepping across year and decade edges updates parent anchors`() {
        val start = CalendarState(
            level = CalendarLevel.DAYS,
            displayMonth = YearMonth.of(2020, 1),
            displayYear = 2020,
            displayDecade = 2020,
        )
        val prev = start.stepMonth(-1)
        assertEquals(YearMonth.of(2019, 12), prev.displayMonth)
        assertEquals(2019, prev.displayYear)
        assertEquals(2010, prev.displayDecade)
    }

    @Test
    fun `buildMonthCalendarCells pads whole weeks for both Sunday-first and Monday-first locales`() {
        // February 2024 is a leap month starting on Thursday (29 days).
        val sundayCells = buildMonthCalendarCells(YearMonth.of(2024, 2), DayOfWeek.SUNDAY)
        assertEquals(0, sundayCells.size % 7)
        // Thu is index 4 when week starts on Sunday -> 4 leading nulls.
        assertEquals(4, sundayCells.takeWhile { it == null }.size)
        assertEquals(LocalDate.of(2024, 2, 1), sundayCells[4])
        assertEquals(LocalDate.of(2024, 2, 29), sundayCells[4 + 28])
        assertEquals(29, sundayCells.count { it != null })

        val mondayCells = buildMonthCalendarCells(YearMonth.of(2024, 2), DayOfWeek.MONDAY)
        assertEquals(0, mondayCells.size % 7)
        // Thu is index 3 when week starts on Monday -> 3 leading nulls.
        assertEquals(3, mondayCells.takeWhile { it == null }.size)
        assertEquals(LocalDate.of(2024, 2, 1), mondayCells[3])
    }

    @Test
    fun `recordLocalDate extracts local date and ignores missing or zero timestamps`() {
        val day = LocalDate.of(2024, 6, 15)
        val record = MediaRecord(
            index = 1,
            fileMtime = day.atTime(15, 30).toEpochSecond(ZoneOffset.UTC).toDouble(),
        )
        assertEquals(day, recordLocalDate(record, ZoneOffset.UTC))
        assertNull(recordLocalDate(MediaRecord(index = 2, fileMtime = null), ZoneOffset.UTC))
        assertNull(recordLocalDate(MediaRecord(index = 3, fileMtime = 0.0), ZoneOffset.UTC))
    }
}
