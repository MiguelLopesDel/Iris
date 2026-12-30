package com.iris.app.ui.screens.gallery

/**
 * How far ahead of the screen a grid reads: the next page, and the thumbnails
 * of the items just below the last one shown.
 *
 * Measured in screens, not in a fixed number of items: a denser grid shows
 * more items at once and a fling covers more of them, so a fixed threshold
 * that was enough at three columns left a spinner at five.
 */
internal object GridPrefetch {
    /** At least this many items are kept loaded below the screen. */
    const val MIN_AHEAD = 12

    /** Thumbnails fetched ahead at most, whatever the screen holds. */
    const val MAX_THUMBNAILS = 30

    /** How many of them at the same time; the rest wait their turn. */
    const val THUMBNAILS_AT_ONCE = 4

    /** While the grid moves, the thumbnails ahead are looked at again every this many items. */
    const val MOVING_STEP = 12

    /**
     * Whether to ask for the next page: when fewer than [screens] screens of
     * items (and at least [MIN_AHEAD]) are left below the last one shown.
     */
    fun shouldLoadMore(lastVisible: Int, visibleCount: Int, total: Int, screens: Int = 4): Boolean {
        if (total <= 0) return false
        val ahead = maxOf(MIN_AHEAD, visibleCount * screens)
        return lastVisible >= total - ahead
    }

    /** As [shouldLoadMore], for the items above: after a jump to a month, those are not loaded either. */
    fun shouldLoadNewer(firstVisible: Int, visibleCount: Int, screens: Int = 2): Boolean =
        firstVisible < maxOf(MIN_AHEAD, visibleCount * screens)

    /** As [thumbnailsAhead], for a grid that moves up: before the first one shown, nearest first. */
    fun thumbnailsAbove(firstShown: Int, visibleCount: Int): IntProgression {
        val count = visibleCount.coerceIn(0, MAX_THUMBNAILS)
        return (firstShown - 1) downTo maxOf(0, firstShown - count)
    }

    /**
     * Positions (in the loaded records) whose thumbnails to fetch now: about
     * one screen after the last one shown, nearest first, at most
     * [MAX_THUMBNAILS]. Empty when nothing is below.
     */
    fun thumbnailsAhead(lastShown: Int, visibleCount: Int, loaded: Int): IntRange {
        if (lastShown < 0 || loaded <= 0) return IntRange.EMPTY
        val count = visibleCount.coerceIn(0, MAX_THUMBNAILS)
        val first = lastShown + 1
        val last = minOf(loaded - 1, lastShown + count)
        return if (first > last) IntRange.EMPTY else first..last
    }
}
