package com.iris.app.ui.components

import org.junit.Assert.assertEquals
import org.junit.Test

class ImagePrefetcherTest {
    private val started = mutableListOf<String>()
    private val cancelled = mutableListOf<String>()
    private val prefetcher = ImagePrefetcher(limit = 3) { url ->
        started += url
        return@ImagePrefetcher { cancelled += url }
    }

    @Test
    fun `fetches what is ahead, nearest first, at most the limit`() {
        prefetcher.update(listOf("a", "b", "", "b", "c", "d", "e"))

        assertEquals(listOf("a", "b", "c"), started)
        assertEquals(setOf("a", "b", "c"), prefetcher.inFlight)
    }

    @Test
    fun `moving on cancels what is no longer wanted and does not ask twice`() {
        prefetcher.update(listOf("a", "b", "c"))
        prefetcher.update(listOf("c", "d"), keep = listOf("b"))

        assertEquals(listOf("a"), cancelled)
        assertEquals(listOf("a", "b", "c", "d"), started)
        assertEquals(setOf("b", "c", "d"), prefetcher.inFlight)
    }

    @Test
    fun `items kept on screen still count against the limit`() {
        prefetcher.update(listOf("a", "b", "c"))
        prefetcher.update(listOf("d", "e"), keep = listOf("a", "b", "c"))

        assertEquals(listOf("a", "b", "c"), started)
        assertEquals(emptyList<String>(), cancelled)
    }

    @Test
    fun `leaving the screen cancels everything`() {
        prefetcher.update(listOf("a", "b"))
        prefetcher.clear()

        assertEquals(listOf("a", "b"), cancelled)
        assertEquals(emptySet<String>(), prefetcher.inFlight)
    }
}
