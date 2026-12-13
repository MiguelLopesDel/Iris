package com.iris.app.ui.screens.detail

import com.iris.app.data.model.MediaRecord
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class MediaContentTest {

    private fun content(details: MediaRecord?, listed: MediaRecord?, loadOriginal: Boolean = true) =
        MediaContent.of(
            "server:3",
            details,
            listed,
            thumbnailUrl = { "thumb:$it" },
            mediaUrl = { "media:$it" },
            loadOriginal = loadOriginal,
        )

    // A grid's list gives the thumbnail, not where the file is.
    private val listed = MediaRecord(index = 3, arquivo = "IMG_0003.jpg", thumbnailUrl = "/thumbs/3/a.jpg")
    private val details = listed.copy(resolvedPath = "library/IMG_0003.jpg")

    @Test
    fun `a photo opens on the grid's thumbnail, then has its original`() {
        val opening = content(details = null, listed)!!
        assertEquals("thumb:/thumbs/3/a.jpg", opening.preview)
        assertNull(opening.image)
        assertEquals("IMG_0003.jpg", opening.description)

        val loaded = content(details, listed)!!
        assertEquals("media:library/IMG_0003.jpg", loaded.image)
        assertEquals(opening.preview, loaded.preview)
        assertEquals(opening.key, loaded.key)
    }

    @Test
    fun `a video's picture is the thumbnail itself, before and after the details`() {
        val video = content(details = null, listed.copy(mediaType = "video"))!!
        assertTrue(video.isVideo)
        assertEquals("thumb:/thumbs/3/a.jpg", video.image)
        assertEquals(video, content(details.copy(mediaType = "video"), listed))
    }

    @Test
    fun `an audio has no picture`() {
        val audio = content(details.copy(mediaType = "audio"), listed)!!
        assertTrue(audio.isAudio)
        assertNull(audio.image)
        assertNull(audio.preview)
    }

    @Test
    fun `an item without a thumbnail waits for its details`() {
        for (missing in listOf(null, "")) {
            assertNull(content(details = null, listed.copy(thumbnailUrl = missing)))
            val loaded = content(details.copy(thumbnailUrl = missing), listed = null)!!
            assertEquals("media:library/IMG_0003.jpg", loaded.image)
            assertNull(loaded.preview)
        }
        assertNull(content(details = null, listed = null))
    }

    @Test
    fun `a neighbour photo on a metered network shows only its thumbnail until current`() {
        assertFalse(MediaContent.shouldLoadOriginal(isCurrent = false, metered = true))
        assertTrue(MediaContent.shouldLoadOriginal(isCurrent = true, metered = true))
        assertTrue(MediaContent.shouldLoadOriginal(isCurrent = false, metered = false))
        assertTrue(MediaContent.shouldLoadOriginal(isCurrent = true, metered = false))

        val neighbour = content(details, listed, loadOriginal = false)!!
        assertEquals("thumb:/thumbs/3/a.jpg", neighbour.preview)
        assertNull(neighbour.image)

        val current = content(details, listed, loadOriginal = true)!!
        assertEquals("media:library/IMG_0003.jpg", current.image)
        assertEquals(neighbour.preview, current.preview)
    }

    @Test
    fun `a neighbour video on a metered network still uses its thumbnail`() {
        val video = content(details.copy(mediaType = "video"), listed, loadOriginal = false)!!
        assertTrue(video.isVideo)
        assertEquals("thumb:/thumbs/3/a.jpg", video.image)
        assertEquals("thumb:/thumbs/3/a.jpg", video.preview)
    }

    @Test
    fun `action bar font shrinks one step per layout pass down to the floor`() {
        val first = shrinkActionBarFontSp(ACTION_BAR_MAX_FONT_SP, ACTION_BAR_MAX_FONT_SP)
        assertEquals(11f, first)
        // A second overflowing item in the same pass must not skip an extra step.
        assertEquals(11f, shrinkActionBarFontSp(first, ACTION_BAR_MAX_FONT_SP))
        val second = shrinkActionBarFontSp(first, first)
        assertEquals(ACTION_BAR_MIN_FONT_SP, second)
        assertEquals(ACTION_BAR_MIN_FONT_SP, shrinkActionBarFontSp(second, second))
    }
}
