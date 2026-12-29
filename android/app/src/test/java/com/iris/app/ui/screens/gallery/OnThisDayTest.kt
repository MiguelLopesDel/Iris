package com.iris.app.ui.screens.gallery

import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.OnThisDayResponse
import com.iris.app.data.model.OnThisDayYear
import java.time.LocalDate
import kotlinx.serialization.json.Json
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class OnThisDayTest {
    @org.junit.Before
    fun readTextsFromResources() = com.iris.app.ui.text.TestStrings.install()

    @org.junit.After
    fun restoreResolver() = com.iris.app.ui.text.TestStrings.uninstall()

    @Test
    fun `years ago reads naturally`() {
        assertEquals("Há 1 ano", yearsAgoLabel(1))
        assertEquals("Há 4 anos", yearsAgoLabel(4))
    }

    @Test
    fun `the server response decodes`() {
        val body = """
            {"date": "2026-11-18", "years": [
              {"year": 2023, "years_ago": 3, "total": 5, "records": [
                {"index": 7, "arquivo": "IMG_0001.jpg", "caminho": "<masked>", "score": 0.0,
                 "file_mtime": 1700300000.0, "media_type": "image", "thumbnail_url": "/api/thumb/7"}
              ]}
            ]}
        """.trimIndent()

        val response = Json { ignoreUnknownKeys = true }.decodeFromString<OnThisDayResponse>(body)

        assertEquals("2026-11-18", response.date)
        val year = response.years.single()
        assertEquals(listOf(2023, 3, 5), listOf(year.year, year.yearsAgo, year.total))
        assertEquals(7, year.records.single().index)
    }

    @Test
    fun `a year remembers the same date, and the leap day in years without one`() {
        fun days(today: String, year: Int) = memoryDays(LocalDate.parse(today), year).let { "${it.start}..${it.endInclusive}" }

        assertEquals("2023-12-29..2023-12-29", days("2026-12-29", 2023))
        assertEquals("2024-02-28..2024-02-29", days("2026-02-28", 2024))
        assertEquals("2023-02-28..2023-02-28", days("2026-02-28", 2023))
        assertEquals("2024-02-28..2024-02-28", days("2028-02-28", 2024))
        assertEquals("2024-02-29..2024-02-29", days("2028-02-29", 2024))
    }

    @Test
    fun `a card shows the server's covers, or the day's first photos on an older server`() {
        val records = (1..5).map { MediaRecord(index = it) }
        val covers = listOf(MediaRecord(index = 9), MediaRecord(index = 8))
        val year = OnThisDayYear(year = 2023, yearsAgo = 3, total = 5, records = records)

        assertEquals(listOf(1, 2, 3), memoryCovers(year).map { it.index })
        assertEquals(listOf(9, 8), memoryCovers(year.copy(covers = covers)).map { it.index })
    }

    @Test
    fun `the title of a day is its date in full`() {
        assertTrue(dayTitle("2023-12-29").contains("2023"))
        assertEquals("not a day", dayTitle("not a day"))
    }
}
