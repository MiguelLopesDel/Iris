package com.iris.app.ui.components

import org.junit.Assert.assertEquals
import org.junit.Test

class ImagePrefetcherTest {
    private val started = mutableListOf<String>()
    private val cancelled = mutableListOf<String>()
    private val endings = mutableMapOf<String, () -> Unit>()
    private val prefetcher = ImagePrefetcher(atOnce = 2) { url, ended ->
        started += url
        endings[url] = ended
        return@ImagePrefetcher { cancelled += url }
    }

    @Test
    fun `fetches what is ahead, nearest first, a few at a time`() {
        prefetcher.update(listOf("a", "b", "", "b", "c", "d"))
        assertEquals(listOf("a", "b"), started)

        endings.getValue("a")()
        assertEquals(listOf("a", "b", "c"), started)
        assertEquals(setOf("b", "c"), prefetcher.inFlight)
    }

    @Test
    fun `moving on cancels what is no longer wanted and does not ask twice`() {
        prefetcher.update(listOf("a", "b", "c"))
        prefetcher.update(listOf("c", "d"), keep = listOf("b"))

        assertEquals(listOf("a"), cancelled)
        assertEquals(listOf("a", "b", "c"), started)
        assertEquals(setOf("b", "c"), prefetcher.inFlight)
    }

    @Test
    fun `what was fetched and is now on screen leaves room for what is ahead`() {
        prefetcher.update(listOf("a", "b"))
        endings.getValue("a")()
        endings.getValue("b")()
        prefetcher.update(listOf("c", "d"), keep = listOf("a", "b"))

        assertEquals(listOf("a", "b", "c", "d"), started)
        assertEquals(emptyList<String>(), cancelled)
    }

    @Test
    fun `a step of the scroll does not ask again for what is already fetched`() {
        prefetcher.update(listOf("a", "b"))
        endings.getValue("a")()
        prefetcher.update(listOf("a", "b"))

        assertEquals(listOf("a", "b"), started)
    }

    @Test
    fun `a cancelled fetch that still reports its end is not taken for the new one`() {
        prefetcher.update(listOf("a"))
        val stale = endings.getValue("a")
        prefetcher.update(emptyList())
        prefetcher.update(listOf("a"))
        stale()

        assertEquals(listOf("a", "a"), started)
        assertEquals(setOf("a"), prefetcher.inFlight)
    }

    @Test
    fun `fetches that end at once run through the whole list`() {
        val asked = mutableListOf<String>()
        val instant = ImagePrefetcher(atOnce = 1) { url, ended -> asked += url; ended(); {} }
        instant.update(listOf("a", "b", "c"))

        assertEquals(listOf("a", "b", "c"), asked)
        assertEquals(emptySet<String>(), instant.inFlight)
    }

    @Test
    fun `leaving the screen cancels everything`() {
        prefetcher.update(listOf("a", "b", "c"))
        prefetcher.clear()
        endings.getValue("a")()

        assertEquals(listOf("a", "b"), cancelled)
        assertEquals(listOf("a", "b"), started)
        assertEquals(emptySet<String>(), prefetcher.inFlight)
    }
}
