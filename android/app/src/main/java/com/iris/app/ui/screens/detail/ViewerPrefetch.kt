package com.iris.app.ui.screens.detail

/**
 * Which pages of the viewer to fetch ahead, beyond those the pager already
 * builds ([composed] on each side of the current page).
 *
 * Going forward, only the next one ahead ([reach] pages from the current);
 * going back, only the one behind; just opened, one on each side. A swipe that
 * reverses the direction changes the guess, and the previous one is cancelled.
 */
internal object ViewerPrefetch {
    fun targets(current: Int, previous: Int?, size: Int, composed: Int = 1, reach: Int = 2): List<Int> {
        if (size <= 0 || reach <= composed) return emptyList()
        val ahead = (composed + 1..reach).map { current + it }
        val behind = (composed + 1..reach).map { current - it }
        val pages = when {
            previous == null || previous == current -> ahead.zip(behind).flatMap { (a, b) -> listOf(a, b) }
            current > previous -> ahead
            else -> behind
        }
        return pages.filter { it in 0 until size }
    }
}
