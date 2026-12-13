package com.iris.app.ui.screens.gallery

import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.RecordsResponse
import com.iris.app.data.model.TimelineBucket
import com.iris.app.data.model.TimelineDayBucket
import com.iris.app.data.model.TimelineResponse
import java.time.LocalDate
import java.time.YearMonth
import java.time.ZoneId
import java.time.ZoneOffset

/** The date the gallery orders by; undated items count as 0, as on the server. */
internal val MediaRecord.galleryDate: Double get() = fileMtime ?: 0.0

/**
 * Identifies the item in the grid. Not [MediaRecord.index], which is a position
 * in the server's catalogue: an item removed there moves every later one, and
 * the grid would lose its place.
 */
internal val MediaRecord.gridKey: Any get() = if (deviceUri == null && dbId != null) "media-$dbId" else index

/** Where the gallery window reads from: the server's library and the phone's, both newest first. */
internal interface GalleryWindowSource {
    suspend fun timeline(): TimelineResponse
    suspend fun serverPage(page: Int, perPage: Int): RecordsResponse
    suspend fun deviceSlice(offset: Int, limit: Int): List<MediaRecord>

    /** How many of the phone's items have a date after [seconds]. */
    suspend fun deviceNewerThan(seconds: Double): Int
}

/**
 * The part of the gallery loaded around a date the user jumped to.
 *
 * Two stretches, one of the server's library and one of the phone's, each
 * contiguous and growing at both ends. What is shown ends, on each side, where
 * the first of the two does: past that, items of the other stretch could have
 * some not loaded yet between them, and would appear in the wrong place.
 */
internal data class GalleryWindow(
    val server: List<MediaRecord>,
    /** Position of the first of [server] in the server's date order. */
    val serverStart: Int,
    val serverTotal: Int,
    val device: List<MediaRecord> = emptyList(),
    val deviceStart: Int = 0,
    val deviceAtEnd: Boolean = true,
) {
    enum class Side { SERVER, DEVICE }

    /** Items read to continue one stretch; [total] is the server's count, [atEnd] the phone's end. */
    class Piece(
        val side: Side,
        val newer: Boolean,
        val start: Int,
        val records: List<MediaRecord>,
        val total: Int = 0,
        val atEnd: Boolean = false,
    )

    val serverEnd: Int get() = serverStart + server.size
    val deviceEnd: Int get() = deviceStart + device.size

    private val serverNewest get() = if (serverStart == 0) NO_LIMIT else server.firstOrNull()?.galleryDate ?: NO_LIMIT
    private val deviceNewest get() = if (deviceStart == 0) NO_LIMIT else device.firstOrNull()?.galleryDate ?: NO_LIMIT
    private val serverOldest get() = if (serverEnd >= serverTotal) -NO_LIMIT else server.lastOrNull()?.galleryDate ?: -NO_LIMIT
    private val deviceOldest get() = if (deviceAtEnd) -NO_LIMIT else device.lastOrNull()?.galleryDate ?: -NO_LIMIT

    /** The dates shown, both included. */
    val newest: Double get() = minOf(serverNewest, deviceNewest)
    val oldest: Double get() = maxOf(serverOldest, deviceOldest)
    val hasNewer: Boolean get() = newest != NO_LIMIT
    val hasOlder: Boolean get() = oldest != -NO_LIMIT

    /** The stretch that ends first on that side, so the one to continue; null at the gallery's end. */
    fun sideToContinue(newer: Boolean): Side? = when {
        newer && !hasNewer || !newer && !hasOlder -> null
        newer -> if (serverNewest <= deviceNewest) Side.SERVER else Side.DEVICE
        else -> if (serverOldest >= deviceOldest) Side.SERVER else Side.DEVICE
    }

    fun records(merger: GalleryRecordMerger): List<MediaRecord> {
        val shown = oldest..newest
        return merger.merge(server, device).filter { it.galleryDate in shown }
    }

    /**
     * This window continued by [piece], or null when they do not fit: the
     * library changed since, so positions no longer mean the same.
     *
     * Past [MAX_LOADED] items of a stretch, its far end is let go, unless
     * [keepAll] (selected items must stay loaded).
     */
    fun plus(piece: Piece, keepAll: Boolean = false): GalleryWindow? {
        val loaded = if (piece.side == Side.SERVER) server else device
        val start = if (piece.side == Side.SERVER) serverStart else deviceStart
        val (first, second) = if (piece.newer) piece.records to loaded else loaded to piece.records
        val expectedStart = if (piece.newer) start - piece.records.size else start + loaded.size
        val fits = piece.records.isNotEmpty() && piece.start == expectedStart &&
            (piece.side == Side.DEVICE || piece.total == serverTotal) && follows(first, second)
        // The phone's library answers an empty read at its end; that is not a change.
        if (!fits) {
            return if (piece.side == Side.DEVICE && !piece.newer && piece.records.isEmpty()) copy(deviceAtEnd = true) else null
        }
        var joined = first + second
        var joinedStart = minOf(start, piece.start)
        var droppedOlder = false
        val extra = joined.size - MAX_LOADED
        if (extra > 0 && !keepAll) {
            if (piece.newer) {
                joined = joined.subList(0, MAX_LOADED).toList()
                droppedOlder = true
            } else {
                joined = joined.subList(extra, joined.size).toList()
                joinedStart += extra
            }
        }
        return if (piece.side == Side.SERVER) {
            copy(server = joined, serverStart = joinedStart)
        } else {
            val atEnd = if (piece.newer) deviceAtEnd && !droppedOlder else piece.atEnd
            copy(device = joined, deviceStart = joinedStart, deviceAtEnd = atEnd)
        }
    }

    private fun follows(newerPart: List<MediaRecord>, olderPart: List<MediaRecord>): Boolean {
        if (newerPart.isEmpty() || olderPart.isEmpty()) return true
        if (newerPart.last().galleryDate < olderPart.first().galleryDate) return false
        // Anywhere, not only at the join: an item may have moved far when its date changed.
        val loaded = newerPart.mapTo(HashSet()) { it.gridKey }
        return olderPart.none { it.gridKey in loaded }
    }

    companion object {
        private const val NO_LIMIT = Double.POSITIVE_INFINITY

        /** Items of each stretch kept in memory; far more than a screen at the densest grid. */
        const val MAX_LOADED = 960
    }
}

/** Reads [GalleryWindow]s: around a month, around an item, and their continuation on each side. */
internal class GalleryWindowLoader(
    private val source: GalleryWindowSource,
    private val zone: ZoneId = ZoneId.systemDefault(),
) {
    /** [landing] is the date to show at the top of the screen: the first item at or before it. */
    class Jump(val window: GalleryWindow, val landing: Double)

    private class Stretch(val start: Int, val records: List<MediaRecord>, val total: Int) {
        val end: Int get() = start + records.size
        fun at(offset: Int): MediaRecord? = records.getOrNull(offset - start)
    }

    private class JumpTarget(
        val offset: Int,
        val day: LocalDate? = null,
        val month: YearMonth? = null,
    )

    /**
     * The window that starts at [target] (either a day "YYYY-MM-DD", a month
     * "YYYY-MM", or the undated bucket), from the timeline the server gave as
     * [known]. The page must agree with that answer: items added or removed in
     * between move the target, and it is asked again. Null when the library
     * has nothing left to show.
     */
    suspend fun jump(target: String, known: TimelineResponse): Jump? {
        var timeline = known
        for (attempt in 1..ATTEMPTS) {
            val resolved = timeline.targetFor(target) ?: return null
            val stretch = serverAround(resolved.offset)
            val agrees = stretch.total == timeline.total && stretch.opens(resolved)
            // A library that keeps changing (an upload running): next to the right place is enough.
            if (agrees || attempt == ATTEMPTS) return land(resolved, stretch)
            timeline = source.timeline()
        }
        return null
    }

    /** [window] read again around [anchor], for when the library changed; [anchor] stays inside it. */
    suspend fun around(window: GalleryWindow, anchor: MediaRecord): GalleryWindow {
        val known = window.server.indexOfFirst { it.gridKey == anchor.gridKey }.takeIf { it >= 0 }
            ?: window.server.indexOfFirst { it.galleryDate <= anchor.galleryDate }.takeIf { it >= 0 }
            ?: window.server.size
        val server = serverHolding(anchor, window.serverStart + known)
        val (deviceStart, device, atEnd) = deviceAround(source.deviceNewerThan(anchor.galleryDate))
        return GalleryWindow(server.records, server.start, server.total, device, deviceStart, atEnd)
    }

    /** [window] with the phone's stretch read again over the dates it shows. */
    suspend fun withDevice(window: GalleryWindow): GalleryWindow {
        // One item past each end, so that the phone's stretch never ends before what was shown.
        val start = if (window.hasNewer) (source.deviceNewerThan(window.newest) - 1).coerceAtLeast(0) else 0
        val last = listOfNotNull(window.server.lastOrNull(), window.device.lastOrNull()).minOfOrNull { it.galleryDate } ?: 0.0
        val end = source.deviceNewerThan(if (window.hasOlder) window.oldest else last) + PAGE
        val limit = (end - start).coerceIn(PAGE, GalleryWindow.MAX_LOADED + 2 * PAGE)
        val (records, atEnd) = deviceRead(start, limit)
        return window.copy(device = records, deviceStart = start, deviceAtEnd = atEnd)
    }

    /** What continues [window] on one side; null when there is nothing on that side. */
    suspend fun next(window: GalleryWindow, newer: Boolean): GalleryWindow.Piece? = when (window.sideToContinue(newer)) {
        null -> null
        GalleryWindow.Side.SERVER -> {
            val start = if (newer) (window.serverStart - 1) / PAGE * PAGE else window.serverEnd
            val response = source.serverPage(start / PAGE + 1, PAGE)
            val read = (response.page - 1) * PAGE
            GalleryWindow.Piece(
                side = GalleryWindow.Side.SERVER,
                newer = newer,
                start = read + start % PAGE,
                // Both ends are normally on a page's edge; when not, only the part that is missing.
                records = if (newer) response.records.take(window.serverStart - start) else response.records.drop(start % PAGE),
                total = response.total,
            )
        }
        GalleryWindow.Side.DEVICE -> {
            val start = if (newer) (window.deviceStart - PAGE).coerceAtLeast(0) else window.deviceEnd
            val (records, atEnd) = deviceRead(start, if (newer) window.deviceStart - start else PAGE)
            GalleryWindow.Piece(GalleryWindow.Side.DEVICE, newer, start, records, atEnd = atEnd)
        }
    }

    /** The day or month starts at its newest item, the server's or one only on the phone. */
    private suspend fun land(target: JumpTarget, server: Stretch): Jump? {
        val first = server.at(target.offset) ?: server.records.lastOrNull() ?: return null
        val before = server.at(target.offset - 1)
        val periodEnd = when {
            target.day != null -> target.day.plusDays(1).atStartOfDay(zone).toEpochSecond()
            target.month != null -> target.month.plusMonths(1).atDay(1).atStartOfDay(zone).toEpochSecond()
            else -> null
        }
        // The phone's items of the period above the server's first one.
        val newerThanFirst = source.deviceNewerThan(first.galleryDate)
        var above = if (newerThanFirst > 0 && periodEnd != null) source.deviceNewerThan(periodEnd - 1.0) else newerThanFirst
        if (above < newerThanFirst && before != null) above = maxOf(above, source.deviceNewerThan(before.galleryDate))
        val position = minOf(above, newerThanFirst)
        val (deviceStart, device, atEnd) = deviceAround(position)
        val onPhone = device.getOrNull(position - deviceStart)?.takeIf { position < newerThanFirst }
        return Jump(
            GalleryWindow(server.records, server.start, server.total, device, deviceStart, atEnd),
            landing = maxOf(first.galleryDate, onPhone?.galleryDate ?: 0.0),
        )
    }

    private fun TimelineResponse.targetFor(entry: String): JumpTarget? {
        val parsedDay = runCatching { LocalDate.parse(entry) }.getOrNull()
        if (parsedDay != null) {
            if (days.isNotEmpty()) {
                val dayBucket = days.firstOrNull { it.day == entry }
                    ?: days.firstOrNull { dayOf(it) != null && it.day < entry }
                    ?: days.lastOrNull()
                    ?: return null
                return JumpTarget(offset = dayBucket.offset, day = dayOf(dayBucket))
            }
            // Older server without day granularity: fall back to the containing month.
            val fallbackMonth = YearMonth.from(parsedDay).toString()
            return entryFor(fallbackMonth)?.let { JumpTarget(offset = it.offset, month = monthOf(it)) }
        }
        return entryFor(entry)?.let { JumpTarget(offset = it.offset, month = monthOf(it)) }
    }

    private fun TimelineResponse.entryFor(month: String): TimelineBucket? =
        buckets.firstOrNull { it.month == month }
            // The month was emptied meanwhile: the next older one, the undated items being the oldest.
            ?: buckets.firstOrNull { monthOf(it) != null && it.month < month }
            ?: buckets.lastOrNull()

    private fun monthOf(bucket: TimelineBucket): YearMonth? = runCatching { YearMonth.parse(bucket.month) }.getOrNull()

    private fun dayOf(bucket: TimelineDayBucket): LocalDate? = runCatching { LocalDate.parse(bucket.day) }.getOrNull()

    /**
     * Whether [target] may start where the timeline said. The server's dates
     * follow its own time zone, so a day of doubt is left at each end.
     */
    private fun Stretch.opens(target: JumpTarget): Boolean {
        val first = at(target.offset) ?: return false
        val range = when {
            target.day != null -> {
                val start = target.day.atStartOfDay(ZoneOffset.UTC).toEpochSecond()
                val end = target.day.plusDays(1).atStartOfDay(ZoneOffset.UTC).toEpochSecond()
                start to end
            }
            target.month != null -> {
                val start = target.month.atDay(1).atStartOfDay(ZoneOffset.UTC).toEpochSecond()
                val end = target.month.plusMonths(1).atDay(1).atStartOfDay(ZoneOffset.UTC).toEpochSecond()
                start to end
            }
            else -> return first.galleryDate == 0.0
        }
        val (start, end) = range
        val before = at(target.offset - 1)
        return first.galleryDate >= start - DAY && first.galleryDate < end + DAY &&
            (before == null || before.galleryDate >= end - DAY)
    }

    /** The server's items around [offset], in whole blocks: at least one before it and a screen after. */
    private suspend fun serverAround(offset: Int): Stretch {
        var stretch = readAround(offset)
        repeat(ATTEMPTS - 1) {
            if (stretch.second) return stretch.first
            stretch = readAround(offset)
        }
        return stretch.first
    }

    /** With whether the library stayed the same while its blocks were read. */
    private suspend fun readAround(offset: Int): Pair<Stretch, Boolean> {
        var page = (offset - ABOVE).coerceAtLeast(0) / BLOCK
        var response = source.serverPage(page + 1, BLOCK)
        // Past the end of a library that shrank, the server answers its last page.
        page = (response.page - 1).coerceAtLeast(0)
        val start = page * BLOCK
        val total = response.total
        val records = response.records.toMutableList()
        val keys = records.mapTo(HashSet()) { it.gridKey }
        while ((page + 1) * BLOCK < minOf(total, offset + BELOW)) {
            page++
            response = source.serverPage(page + 1, BLOCK)
            // As many items as before may still not be the same ones: one added, one removed.
            val changed = response.total != total || response.records.any { it.gridKey in keys }
            if (changed) return Stretch(start, records, total) to false
            records += response.records
            response.records.mapTo(keys) { it.gridKey }
        }
        return Stretch(start, records, total) to true
    }

    /** The stretch holding [anchor], or the place of its date when it is gone, searched from [guess]. */
    private suspend fun serverHolding(anchor: MediaRecord, guess: Int): Stretch {
        var stretch = serverAround(guess)
        var low = 0
        var high = Int.MAX_VALUE
        var step = BLOCK
        repeat(MAX_SEEKS) {
            val found = stretch.placeOf(anchor)
            if (found != null) {
                val centred = (stretch.start == 0 || found > stretch.start) &&
                    (stretch.end >= stretch.total || stretch.end - found >= BELOW / 2)
                return if (centred) stretch else serverAround(found)
            }
            val newer = stretch.records.isEmpty() || stretch.records.first().galleryDate <= anchor.galleryDate
            if (newer) high = stretch.start else low = stretch.end
            // Between two blocks: read across their border.
            if (low >= high) return serverAround(low.coerceIn(0, (stretch.total - 1).coerceAtLeast(0)))
            val next = when {
                high == Int.MAX_VALUE -> low + step
                low == 0 && high > step -> high - step
                else -> low + (high - low) / 2
            }
            step *= 2
            stretch = serverAround(next.coerceIn(0, (stretch.total - 1).coerceAtLeast(0)))
        }
        return stretch
    }

    private fun Stretch.placeOf(anchor: MediaRecord): Int? {
        val same = records.indexOfFirst { it.gridKey == anchor.gridKey }
        if (same >= 0) return start + same
        val below = records.indexOfFirst { it.galleryDate <= anchor.galleryDate }
        return when {
            below > 0 || below == 0 && start == 0 -> start + below
            below < 0 && end >= total -> end
            else -> null
        }
    }

    private suspend fun deviceAround(position: Int): Triple<Int, List<MediaRecord>, Boolean> {
        val start = (position - ABOVE).coerceAtLeast(0)
        val (records, atEnd) = deviceRead(start, ABOVE + BELOW)
        return Triple(start, records, atEnd)
    }

    /** With whether the phone has nothing after them. */
    private suspend fun deviceRead(start: Int, limit: Int): Pair<List<MediaRecord>, Boolean> {
        val records = source.deviceSlice(start, limit + 1)
        return records.take(limit) to (records.size <= limit)
    }

    companion object {
        /** The gallery's page; a window grows by one at a time. */
        const val PAGE = 24

        /** Read at once around a jump: a screen and more, whole pages so that [next] continues them. */
        const val BLOCK = 4 * PAGE
        private const val ABOVE = PAGE
        private const val BELOW = 3 * PAGE
        private const val ATTEMPTS = 3
        private const val MAX_SEEKS = 40
        private const val DAY = 24 * 60 * 60L
    }
}
