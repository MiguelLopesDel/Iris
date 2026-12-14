package com.iris.app.ui.screens.gallery

import androidx.annotation.StringRes
import com.iris.app.R
import com.iris.app.data.model.MediaRecord
import com.iris.app.ui.text.appString
import java.time.Instant
import java.time.LocalDate
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.util.Locale
import java.util.concurrent.ConcurrentHashMap
import kotlin.math.abs

/**
 * A day of the grid. [headed] is false for the first day of a list that goes on
 * above it: more of that day may come, and a heading already on screen would
 * hold the grid in place while they are inserted under it.
 */
data class DateSection(
    val label: String,
    val records: List<MediaRecord>,
    val headed: Boolean = true,
    val occurrence: Int = 0,
) {
    val headerKey: String get() = if (occurrence == 0) "header-$label" else "header-$label-$occurrence"
    val size: Int get() = records.size + if (headed) 1 else 0
}

private val dateFormatterCache = ConcurrentHashMap<Pair<Locale, Int>, DateTimeFormatter>()

private fun dateSectionFormatter(@StringRes patternRes: Int, fallback: String, locale: Locale): DateTimeFormatter =
    dateFormatterCache.computeIfAbsent(locale to patternRes) {
        val pattern = appString(patternRes).ifBlank { fallback }
        DateTimeFormatter.ofPattern(pattern, locale)
    }

/**
 * Buckets records into Google-Photos-style date sections. Relies on records
 * already arriving newest-first (server sort_by=data) — this only groups
 * consecutive same-day items, it does not re-sort them. [startsHere] is false
 * when the gallery goes on above [records], so their first day may be cut.
 *
 * Run off the UI thread so fast scrolling through large libraries never blocks
 * composition on O(N) date conversions.
 */
internal fun groupByDate(
    records: List<MediaRecord>,
    startsHere: Boolean,
    zone: ZoneId = ZoneId.systemDefault(),
    today: LocalDate = LocalDate.now(zone),
): List<DateSection> {
    if (records.isEmpty()) return emptyList()
    val yesterday = today.minusDays(1)
    val locale = Locale.getDefault()
    val sameYearFormatter = dateSectionFormatter(R.string.gallery_date_same_year_pattern, "d MMM", locale)
    val otherYearFormatter = dateSectionFormatter(R.string.gallery_date_other_year_pattern, "d MMM yyyy", locale)
    val unknownDate = appString(R.string.common_unknown_date).ifBlank { "Unknown" }
    val todayLabel = appString(R.string.common_today).ifBlank { "Today" }
    val yesterdayLabel = appString(R.string.common_yesterday).ifBlank { "Yesterday" }
    val formattedDays = HashMap<LocalDate, String>()

    fun labelFor(record: MediaRecord): String {
        val mtime = record.fileMtime?.takeIf { it > 0.0 } ?: return unknownDate
        val day = Instant.ofEpochSecond(mtime.toLong()).atZone(zone).toLocalDate()
        return when (day) {
            today -> todayLabel
            yesterday -> yesterdayLabel
            else -> formattedDays.getOrPut(day) {
                if (day.year == today.year) day.format(sameYearFormatter)
                else day.format(otherYearFormatter)
            }
        }
    }

    val sections = mutableListOf<DateSection>()
    val labelCounts = HashMap<String, Int>()
    fun addSection(label: String, bucket: List<MediaRecord>) {
        val occurrence = labelCounts[label] ?: 0
        labelCounts[label] = occurrence + 1
        sections += DateSection(label, bucket, occurrence = occurrence)
    }

    var currentLabel: String? = null
    var currentBucket = mutableListOf<MediaRecord>()
    for (record in records) {
        val label = labelFor(record)
        if (label != currentLabel) {
            if (currentBucket.isNotEmpty()) {
                addSection(currentLabel!!, currentBucket)
            }
            currentLabel = label
            currentBucket = mutableListOf()
        }
        currentBucket += record
    }
    if (currentBucket.isNotEmpty()) {
        addSection(currentLabel!!, currentBucket)
    }
    if (!startsHere && sections.isNotEmpty()) sections[0] = sections[0].copy(headed = false)
    return sections
}

/** Lookup table from [MediaRecord.gridKey] to its position in [records]. */
internal fun indexPositions(records: List<MediaRecord>): Map<Any, Int> =
    HashMap<Any, Int>(records.size).apply {
        records.forEachIndexed { i, r -> put(r.gridKey, i) }
    }

/** The grid's first item and how far it is scrolled past its top. */
internal data class GridScroll(val index: Int, val offset: Int)

/** Finds the grid's items by key, in the order the grid draws them: [leading] rows, then each day. */
internal class GalleryGridPlace(private val leading: List<String>, private val sections: List<DateSection>) {

    fun indexOf(key: Any, withHeading: Boolean = false): Int? {
        leading.indexOf(key).takeIf { it >= 0 }?.let { return it }
        var start = leading.size
        for (section in sections) {
            if (section.headed && key == section.headerKey) return start
            val item = section.records.indexOfFirst { it.gridKey == key }
            if (item >= 0) {
                val index = start + section.size - section.records.size + item
                return if (withHeading && item == 0) start else index
            }
            start += section.size
        }
        return null
    }

    /**
     * Where to put a grid whose list has changed, for [landing]; null to leave
     * it alone. The grid itself follows its first item when the list changes
     * around it, without stopping a scroll, but only when it has not moved far
     * and is still there.
     */
    fun scrollFor(landing: GalleryLanding, firstKey: Any?, first: GridScroll): GridScroll? {
        if (landing.key == null) return GridScroll(0, 0)
        if (landing.exact) return indexOf(landing.key, withHeading = true)?.let { GridScroll(it, 0) }
        // Just created again, the grid has nothing to follow; its saved position is of the old list.
        val now = (firstKey ?: landing.top)?.let(::indexOf) ?: return indexOf(landing.key)?.let { GridScroll(it, first.offset) }
        if (firstKey == null) return GridScroll(now, first.offset)
        return if (abs(now - first.index) <= FOLLOWED_BY_THE_GRID) null else GridScroll(now, first.offset)
    }

    private companion object {
        /** The grid looks for a moved item within about 200 positions; a margin is left. */
        const val FOLLOWED_BY_THE_GRID = 100
    }
}
