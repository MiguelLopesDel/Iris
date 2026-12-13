package com.iris.app.ui.screens.gallery

import com.iris.app.data.model.MediaRecord
import kotlin.math.abs

/**
 * A day of the grid. [headed] is false for the first day of a list that goes on
 * above it: more of that day may come, and a heading already on screen would
 * hold the grid in place while they are inserted under it.
 */
internal data class DateSection(val label: String, val records: List<MediaRecord>, val headed: Boolean = true) {
    val headerKey: String get() = "header-$label"
    val size: Int get() = records.size + if (headed) 1 else 0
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
