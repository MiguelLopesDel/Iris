package com.iris.app.ui.screens.gallery

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class GridPrefetchTest {
    @Test
    fun `the next page is asked four screens before the end`() {
        // 18 items on screen, 84 loaded: 66 left below is under four screens.
        assertTrue(GridPrefetch.shouldLoadMore(lastVisible = 17, visibleCount = 18, total = 84))
        assertFalse(GridPrefetch.shouldLoadMore(lastVisible = 17, visibleCount = 18, total = 96))
    }

    @Test
    fun `a small screen still keeps a few rows ahead`() {
        assertTrue(GridPrefetch.shouldLoadMore(lastVisible = 12, visibleCount = 3, total = 24))
        assertFalse(GridPrefetch.shouldLoadMore(lastVisible = 11, visibleCount = 3, total = 24))
        assertFalse(GridPrefetch.shouldLoadMore(lastVisible = 0, visibleCount = 0, total = 0))
    }

    @Test
    fun `thumbnails ahead are one screen below the last shown, bounded`() {
        assertEquals(18..35, GridPrefetch.thumbnailsAhead(lastShown = 17, visibleCount = 18, loaded = 100))
        assertEquals(18..23, GridPrefetch.thumbnailsAhead(lastShown = 17, visibleCount = 18, loaded = 24))
        assertEquals(1..30, GridPrefetch.thumbnailsAhead(lastShown = 0, visibleCount = 80, loaded = 100))
        assertTrue(GridPrefetch.thumbnailsAhead(lastShown = 23, visibleCount = 18, loaded = 24).isEmpty())
        assertTrue(GridPrefetch.thumbnailsAhead(lastShown = -1, visibleCount = 18, loaded = 24).isEmpty())
    }

    @Test
    fun `after a jump, the items above are asked as those below`() {
        assertTrue(GridPrefetch.shouldLoadNewer(firstVisible = 10, visibleCount = 18))
        assertFalse(GridPrefetch.shouldLoadNewer(firstVisible = 36, visibleCount = 18))
        assertTrue(GridPrefetch.shouldLoadNewer(firstVisible = 11, visibleCount = 4))
    }

    @Test
    fun `thumbnails above are the nearest first, down to the first item`() {
        assertEquals(listOf(19, 18, 17), GridPrefetch.thumbnailsAbove(firstShown = 20, visibleCount = 3).toList())
        assertEquals(listOf(1, 0), GridPrefetch.thumbnailsAbove(firstShown = 2, visibleCount = 18).toList())
        assertEquals(emptyList<Int>(), GridPrefetch.thumbnailsAbove(firstShown = 0, visibleCount = 18).toList())
    }
}
