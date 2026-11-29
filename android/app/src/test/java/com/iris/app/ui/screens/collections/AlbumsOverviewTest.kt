package com.iris.app.ui.screens.collections

import com.iris.app.data.model.CollectionsResponse
import com.iris.app.data.model.SmartAlbum
import com.iris.app.data.model.SmartAlbumsResponse
import kotlinx.serialization.json.Json
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

class AlbumsOverviewTest {
    private val json = Json { ignoreUnknownKeys = true }

    private fun album(key: String, count: Int) = SmartAlbum(key = key, count = count)

    @Test
    fun `pinned keeps the server's order and drops empty albums`() {
        val pinned = pinnedAlbums(
            listOf(
                album("all", 10), album("camera", 3), album("screenshots", 0),
                album("videos", 2), album("audio", 0), album("favorites", 0),
            )
        )

        assertEquals(listOf("all", "camera", "videos", "favorites"), pinned.map { it.key })
    }

    @Test
    fun `gifs live under Mais and unknown albums are skipped`() {
        val pinned = pinnedAlbums(listOf(album("gifs", 29), album("from-a-newer-server", 5), album("all", 1)))

        assertEquals(listOf("all"), pinned.map { it.key })
    }

    @Test
    fun `every album the server makes has a name and an icon in the app`() {
        val fixture = File(javaClass.classLoader!!.getResource("fixtures/albums_smart.json")!!.toURI()).readText()
        val keys = json.decodeFromString<SmartAlbumsResponse>(fixture).albums.map { it.key }

        assertTrue(keys.isNotEmpty())
        keys.forEach { key -> assertTrue("no name for $key", SmartAlbumKind.of(key) != null) }
    }

    @Test
    fun `an album says its cover and whether a person chose it`() {
        val fixture = File(javaClass.classLoader!!.getResource("fixtures/collections.json")!!.toURI()).readText()
        val albums = json.decodeFromString<CollectionsResponse>(fixture).collections

        assertTrue(albums.isNotEmpty())
        assertTrue(albums.all { it.coverUrl.isNotEmpty() })
        assertFalse(albums.any { it.coverChosen })
    }
}
