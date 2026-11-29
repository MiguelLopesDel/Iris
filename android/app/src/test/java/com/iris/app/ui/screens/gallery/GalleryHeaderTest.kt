package com.iris.app.ui.screens.gallery

import com.iris.app.R
import com.iris.app.data.model.RecordsResponse
import kotlinx.serialization.json.Json
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class GalleryHeaderTest {
    private val json = Json { ignoreUnknownKeys = true }

    @Test
    fun `the header counts each kind the library has, photos first`() {
        val counts = galleryCounts(mapOf("audio" to 2, "image" to 17_258, "video" to 488))

        assertEquals(
            listOf(
                GalleryCount(R.plurals.gallery_count_photos, 17_258),
                GalleryCount(R.plurals.gallery_count_videos, 488),
                GalleryCount(R.plurals.gallery_count_audio, 2),
            ),
            counts,
        )
    }

    @Test
    fun `kinds with nothing are left out`() {
        assertEquals(
            listOf(GalleryCount(R.plurals.gallery_count_photos, 12)),
            galleryCounts(mapOf("image" to 12, "video" to 0, "audio" to 0)),
        )
    }

    @Test
    fun `an older server without counts leaves the header to the total`() {
        assertTrue(galleryCounts(emptyMap()).isEmpty())
        val page = json.decodeFromString<RecordsResponse>("""{"page": 1, "records": []}""")
        assertTrue(page.typeCounts.isEmpty())
    }

    @Test
    fun `the chips send the server's media_type values`() {
        assertEquals(
            listOf("all", "image", "video", "audio"),
            GalleryMediaType.entries.map { it.value },
        )
    }
}
