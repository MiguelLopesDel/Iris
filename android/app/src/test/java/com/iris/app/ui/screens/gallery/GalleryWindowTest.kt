package com.iris.app.ui.screens.gallery

import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.RecordsResponse
import com.iris.app.data.model.TimelineBucket
import com.iris.app.data.model.TimelineDayBucket
import com.iris.app.data.model.TimelineResponse
import java.time.Instant
import java.time.LocalDate
import java.time.YearMonth
import java.time.ZoneId
import java.time.ZoneOffset
import kotlinx.coroutines.test.runTest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** Jumping to a month and scrolling both ways from it, over a library that may change meanwhile. */
class GalleryWindowTest {

    private val merger = GalleryRecordMerger()

    /** A server and a phone answering as the real ones do, and counting what is asked. */
    private class Library(
        var server: List<MediaRecord>,
        var device: List<MediaRecord> = emptyList(),
        private val zone: ZoneId = ZoneOffset.UTC,
    ) : GalleryWindowSource {
        val pages = mutableListOf<Pair<Int, Int>>()
        var timelines = 0
        var beforePage: (Library) -> Unit = {}
        var mostRecords = 0

        fun answer(includeDays: Boolean = true): TimelineResponse {
            val buckets = mutableListOf<TimelineBucket>()
            val days = mutableListOf<TimelineDayBucket>()
            server.forEachIndexed { position, record ->
                val month = record.fileMtime?.let {
                    YearMonth.from(Instant.ofEpochSecond(it.toLong()).atZone(zone)).toString()
                } ?: "desconhecido"
                val last = buckets.lastOrNull()
                if (last?.month == month) buckets[buckets.lastIndex] = last.copy(count = last.count + 1)
                else buckets += TimelineBucket(month, 1, position)
                if (includeDays) {
                    val day = record.fileMtime?.let {
                        LocalDate.from(Instant.ofEpochSecond(it.toLong()).atZone(zone)).toString()
                    } ?: "desconhecido"
                    val lastDay = days.lastOrNull()
                    if (lastDay?.day == day) days[days.lastIndex] = lastDay.copy(count = lastDay.count + 1)
                    else days += TimelineDayBucket(day, 1, position)
                }
            }
            return TimelineResponse(server.size, buckets, days)
        }

        override suspend fun timeline(): TimelineResponse = answer().also { timelines++ }

        override suspend fun serverPage(page: Int, perPage: Int): RecordsResponse {
            beforePage(this)
            pages += page to perPage
            mostRecords = maxOf(mostRecords, perPage)
            val totalPages = maxOf(1, (server.size + perPage - 1) / perPage)
            val answered = minOf(page, totalPages)
            return RecordsResponse(
                page = answered, perPage = perPage, total = server.size, totalPages = totalPages,
                records = server.drop((answered - 1) * perPage).take(perPage),
            )
        }

        override suspend fun deviceSlice(offset: Int, limit: Int) = device.drop(offset).take(limit)
        override suspend fun deviceNewerThan(seconds: Double) = device.count { it.galleryDate > seconds }
    }

    private fun at(month: String, day: Int, hour: Int = 12): Double =
        YearMonth.parse(month).atDay(day).atTime(hour, 0).toEpochSecond(ZoneOffset.UTC).toDouble()

    private fun onServer(id: Int, date: Double?) =
        MediaRecord(index = id, dbId = id, arquivo = "IMG_$id.jpg", contentHash = "hash-$id", fileMtime = date)

    private fun onPhone(id: Int, date: Double, hash: String? = null) =
        MediaRecord(index = -id, arquivo = "PHONE_$id.jpg", deviceUri = "content://media/$id", contentHash = hash, fileMtime = date)

    private fun newestFirst(records: List<MediaRecord>) = records.sortedByDescending { it.galleryDate }

    /** [perMonth] items in each month of 2020 to 2024, ten a day at most. */
    private fun bigServer(perMonth: Int = 100): List<MediaRecord> {
        var id = 1
        return newestFirst((2020..2024).flatMap { year ->
            (1..12).flatMap { month ->
                (0 until perMonth).map { n -> onServer(id++, at("%04d-%02d".format(year, month), 1 + n % 28, n % 20) + n) }
            }
        })
    }

    private fun loaderOf(library: Library, zone: ZoneId = ZoneOffset.UTC) = GalleryWindowLoader(library, zone)

    private fun GalleryWindow.ids() = records(merger).map { it.arquivo }

    /** What the grid would hold with everything loaded. */
    private fun whole(library: Library) = merger.merge(library.server, library.device).map { it.arquivo }

    private fun GalleryWindowLoader.Jump.first() = window.records(merger).first { it.galleryDate <= landing }

    private suspend fun GalleryWindowLoader.extend(window: GalleryWindow, newer: Boolean) =
        window.plus(next(window, newer)!!)

    /** The window shows a stretch of the whole list, with nothing missing or out of place. */
    private fun assertStretchOf(whole: List<String>, shown: List<String>) {
        val start = whole.indexOf(shown.first())
        assertEquals(whole.subList(start, start + shown.size), shown)
    }

    @Test
    fun `an item come back far from the join is not added twice`() = runTest {
        val library = Library(bigServer())
        val window = loaderOf(library).jump("2021-06", library.answer())!!.window
        val inside = window.server[window.server.size / 2]
        val piece = loaderOf(library).next(window, newer = false)!!
        val repeated = GalleryWindow.Piece(piece.side, false, piece.start, piece.records.dropLast(1) + inside.copy(index = 1), piece.total)

        assertNotNull(window.plus(piece))
        assertNull(window.plus(repeated))
    }

    @Test
    fun `a window read while one item is deleted and another added has none twice`() = runTest {
        val library = Library(bigServer())
        val known = library.answer()
        library.beforePage = { lib ->
            // Before the second block: the same count, everything one place further.
            if (lib.pages.size == 1) {
                lib.server = newestFirst(lib.server.dropLast(1) + onServer(90_000, at("2024-12", 31, 23)))
            }
        }
        // Close enough to a block's end for two blocks to be read.
        val month = known.buckets.first { it.offset % GalleryWindowLoader.BLOCK > GalleryWindowLoader.BLOCK / 2 && it.offset > 200 }.month
        val window = loaderOf(library).jump(month, known)!!.window

        assertEquals(true, library.pages.size > 2)
        assertEquals(window.server.size, window.server.distinctBy { it.gridKey }.size)
        val start = window.serverStart
        assertEquals(library.server.subList(start, window.serverEnd), window.server)
    }

    @Test
    fun `a jump shows the month without reading what comes before it`() = runTest {
        val library = Library(bigServer())
        val jump = loaderOf(library).jump("2021-06", library.answer())!!

        val expected = library.server.first { it.galleryDate < at("2021-07", 1, 0) }
        assertEquals(expected.arquivo, jump.first().arquivo)
        assertTrue("asked ${library.pages}", library.pages.size <= 2)
        assertTrue(jump.window.hasNewer && jump.window.hasOlder)
        assertStretchOf(whole(library), jump.window.ids())
    }

    @Test
    fun `from a jump, both directions reach the ends of the gallery with nothing missing`() = runTest {
        val phone = newestFirst((1..300).map { n -> onPhone(n, at("2020-01", 1) + n * 500_000.0) })
        val library = Library(bigServer(perMonth = 30), phone)
        val loader = loaderOf(library)
        var window = loader.jump("2022-05", library.answer())!!.window
        while (window.hasNewer) {
            window = window.plus(loader.next(window, newer = true)!!, keepAll = true)!!
            assertStretchOf(whole(library), window.ids())
        }
        while (window.hasOlder) {
            window = window.plus(loader.next(window, newer = false)!!, keepAll = true)!!
            assertStretchOf(whole(library), window.ids())
        }
        assertEquals(whole(library), window.ids())
        assertNull(loader.next(window, newer = true))
        assertNull(loader.next(window, newer = false))
    }

    @Test
    fun `the phone's own items of the month come first when they are newer`() = runTest {
        val server = newestFirst((1..200).map { onServer(it, at("2024-03", 28) - it * 3_600.0) } + (201..400).map { onServer(it, at("2024-05", 20) - it * 60.0) })
        // Sixty photos of the last days of March, never uploaded; more than the window reads above.
        val phone = newestFirst((1..60).map { onPhone(it, at("2024-03", 29) + it * 60.0) } + (61..90).map { onPhone(it, at("2024-04", 10) + it) })
        val library = Library(server, phone)

        val jump = loaderOf(library).jump("2024-03", library.answer())!!

        assertEquals("PHONE_60.jpg", jump.first().arquivo)
        assertStretchOf(whole(library), jump.window.ids())
        // The item above it is of the next month.
        val shown = jump.window.ids()
        assertEquals("PHONE_61.jpg", shown[shown.indexOf("PHONE_60.jpg") - 1])
    }

    @Test
    fun `a phone file already on the server does not show twice nor move the month`() = runTest {
        val server = newestFirst((1..50).map { onServer(it, at("2024-03", 20) - it * 60.0) } + (51..80).map { onServer(it, at("2024-04", 20) - it * 60.0) })
        val phone = newestFirst((1..10).map { onPhone(it, at("2024-03", 20) - it * 60.0, hash = "hash-$it") })
        val library = Library(server, phone)

        val jump = loaderOf(library).jump("2024-03", library.answer())!!

        assertEquals("IMG_1.jpg", jump.first().arquivo)
        assertEquals(1, jump.window.ids().count { it == "IMG_1.jpg" })
        assertFalse(jump.window.ids().any { it.startsWith("PHONE") })
    }

    @Test
    fun `items added before the page is read do not move the month`() = runTest {
        val library = Library(bigServer())
        val known = library.answer()
        library.server = newestFirst((9_001..9_050).map { onServer(it, at("2024-12", 30) + it) } + library.server)

        val jump = loaderOf(library).jump("2021-06", known)!!

        assertEquals(library.server.first { it.galleryDate < at("2021-07", 1, 0) }.arquivo, jump.first().arquivo)
        assertEquals(1, library.timelines)
    }

    @Test
    fun `as many items added as removed are noticed too`() = runTest {
        val library = Library(bigServer())
        val known = library.answer()
        // Same total, the month moved by forty.
        library.server = newestFirst((9_001..9_040).map { onServer(it, at("2024-12", 30) + it) } + library.server.dropLast(40))

        val jump = loaderOf(library).jump("2021-06", known)!!

        assertEquals(library.server.first { it.galleryDate < at("2021-07", 1, 0) }.arquivo, jump.first().arquivo)
    }

    @Test
    fun `a library that never stops changing still opens near the month`() = runTest {
        val library = Library(bigServer())
        var next = 9_000
        library.beforePage = { it.server = newestFirst(listOf(onServer(next++, at("2024-12", 30) + next)) + it.server) }

        val jump = loaderOf(library).jump("2021-06", library.answer())

        val date = jump!!.first().galleryDate
        assertTrue(date < at("2021-07", 3) && date > at("2021-06", 25))
        assertTrue("asked ${library.pages.size} pages", library.pages.size <= 20)
    }

    @Test
    fun `a month emptied meanwhile opens the one before it`() = runTest {
        val library = Library(bigServer())
        val known = library.answer()
        library.server = library.server.filterNot { it.galleryDate in at("2021-06", 1, 0)..at("2021-06", 30, 23) }

        val jump = loaderOf(library).jump("2021-06", known)!!

        assertEquals(library.server.first { it.galleryDate < at("2021-06", 1, 0) }.arquivo, jump.first().arquivo)
    }

    @Test
    fun `undated items open at the end of the gallery`() = runTest {
        val library = Library(bigServer(perMonth = 5) + (9_001..9_030).map { onServer(it, null) })

        val jump = loaderOf(library).jump("desconhecido", library.answer())!!

        assertEquals("IMG_9001.jpg", jump.first().arquivo)
        assertFalse(jump.window.hasOlder)
    }

    @Test
    fun `a server in another time zone does not make the jump ask again`() = runTest {
        // The server's month starts hours before the phone's.
        val library = Library(bigServer(), zone = ZoneId.of("Pacific/Kiritimati"))
        val known = library.answer()
        val expected = library.server[known.buckets.first { it.month == "2021-06" }.offset]

        val jump = loaderOf(library, ZoneId.of("America/Los_Angeles")).jump("2021-06", known)!!

        assertEquals(expected.arquivo, jump.first().arquivo)
        assertEquals(0, library.timelines)
    }

    @Test
    fun `an empty library has nowhere to jump`() = runTest {
        val library = Library(emptyList())
        assertNull(loaderOf(library).jump("2021-06", library.answer()))
    }

    @Test
    fun `a page that does not line up is refused, and the window is found again around the item on screen`() = runTest {
        val library = Library(bigServer())
        val loader = loaderOf(library)
        val window = loader.jump("2021-06", library.answer())!!.window
        val onScreen = window.records(merger)[40]

        // Three uploads at the top, and the item above the one on screen is deleted.
        val above = window.records(merger)[39]
        library.server = newestFirst((9_001..9_003).map { onServer(it, at("2024-12", 30) + it) } + library.server - above)
        assertNull(loader.extend(window, newer = true))
        assertNull(loader.extend(window, newer = false))

        val again = loader.around(window, onScreen)
        assertTrue(onScreen.arquivo in again.ids())
        assertFalse(above.arquivo in again.ids())
        assertStretchOf(whole(library), again.ids())
        assertNotNull(loader.extend(again, newer = true))
        assertNotNull(loader.extend(again, newer = false))
    }

    @Test
    fun `the item on screen is found far from where it was`() = runTest {
        val library = Library(bigServer())
        val loader = loaderOf(library)
        val window = loader.jump("2022-01", library.answer())!!.window
        val onScreen = window.records(merger)[40]

        library.server = library.server.filter { it.galleryDate <= onScreen.galleryDate || it.index % 7 == 0 }
        assertTrue(onScreen.arquivo in loader.around(window, onScreen).ids())

        library.server = newestFirst(library.server + (10_000..14_000).map { onServer(it, at("2024-12", 1) + it) })
        library.pages.clear()
        val again = loader.around(window, onScreen)
        assertTrue(onScreen.arquivo in again.ids())
        assertTrue("asked ${library.pages.size} pages", library.pages.size <= 24)
        assertStretchOf(whole(library), again.ids())
    }

    @Test
    fun `when the item on screen is gone, its place is kept`() = runTest {
        val library = Library(bigServer())
        val loader = loaderOf(library)
        val window = loader.jump("2022-01", library.answer())!!.window
        val shown = window.records(merger)
        library.server = library.server - shown[40]

        val again = loader.around(window, shown[40]).ids()

        assertEquals(shown[41].arquivo, again[again.indexOf(shown[39].arquivo) + 1])
    }

    @Test
    fun `a photo taken meanwhile and one deleted from the phone are read again`() = runTest {
        val phone = newestFirst((1..200).map { onPhone(it, at("2022-01", 1) + it * 20_000.0) })
        val library = Library(bigServer(perMonth = 30), phone)
        val loader = loaderOf(library)
        val window = loader.jump("2022-01", library.answer())!!.window
        val gone = window.records(merger).first { it.deviceUri != null && it.galleryDate < window.newest }

        library.device = newestFirst(library.device - gone + onPhone(900, at("2024-12", 31)))
        val again = loader.withDevice(window)

        assertFalse(gone.arquivo in again.ids())
        assertTrue(again.newest >= window.newest && again.oldest <= window.oldest)
        assertStretchOf(whole(library), again.ids())
        assertNotNull(loader.extend(again, newer = true))
    }

    @Test
    fun `however far one scrolls, a bounded part stays loaded, and the way back works`() = runTest {
        val library = Library(bigServer())
        val loader = loaderOf(library)
        var window = loader.jump("2024-12", library.answer())!!.window
        assertFalse(window.hasNewer)
        while (window.hasOlder) {
            window = loader.extend(window, newer = false)!!
            assertTrue(window.server.size <= GalleryWindow.MAX_LOADED)
        }
        assertTrue(window.hasNewer)
        while (window.hasNewer) {
            window = loader.extend(window, newer = true)!!
            assertTrue(window.server.size <= GalleryWindow.MAX_LOADED)
        }
        assertEquals(whole(library).take(window.server.size), window.ids())
        assertTrue(library.mostRecords <= GalleryWindowLoader.BLOCK)
    }

    @Test
    fun `without phone items or access to them, only the server's show`() = runTest {
        val library = Library(bigServer(perMonth = 3))
        val window = loaderOf(library).jump("2020-01", library.answer())!!.window
        assertFalse(window.hasOlder)
        assertEquals(whole(library).takeLast(window.server.size), window.ids())
    }

    @Test
    fun `a day jump lands on the newest item of that exact day without reading prior pages`() = runTest {
        val library = Library(bigServer())
        val jump = loaderOf(library).jump("2021-06-15", library.answer(includeDays = true))!!

        val dayEnd = LocalDate.of(2021, 6, 16).atStartOfDay(ZoneOffset.UTC).toEpochSecond().toDouble()
        val expected = library.server.first { it.galleryDate < dayEnd }
        assertEquals(expected.arquivo, jump.first().arquivo)
        assertTrue("asked ${library.pages}", library.pages.size <= 2)
        assertStretchOf(whole(library), jump.window.ids())
    }

    @Test
    fun `a day jump includes newer phone-only items from the same day`() = runTest {
        val phoneItem = onPhone(1, at("2021-06", 15, hour = 23))
        val library = Library(bigServer(), device = listOf(phoneItem))
        val jump = loaderOf(library).jump("2021-06-15", library.answer(includeDays = true))!!

        assertEquals(phoneItem.arquivo, jump.first().arquivo)
    }

    @Test
    fun `a day jump falls back to its month when an older server omits day buckets`() = runTest {
        val library = Library(bigServer())
        val jump = loaderOf(library).jump("2021-06-15", library.answer(includeDays = false))!!

        val expected = library.server.first { it.galleryDate < at("2021-07", 1, 0) }
        assertEquals(expected.arquivo, jump.first().arquivo)
    }
}
