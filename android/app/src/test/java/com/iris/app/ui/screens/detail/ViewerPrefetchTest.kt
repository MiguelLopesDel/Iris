package com.iris.app.ui.screens.detail

import com.iris.app.data.model.MediaRecord
import com.iris.app.ui.screens.detail.ViewerPrefetch.Kind
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class ViewerPrefetchTest {
    @Test
    fun `just opened, one beyond the built pages on each side`() {
        assertEquals(listOf(7, 3), ViewerPrefetch.targets(current = 5, previous = null, size = 10))
    }

    @Test
    fun `going forward only the one ahead, going back only the one behind`() {
        assertEquals(listOf(8), ViewerPrefetch.targets(current = 6, previous = 5, size = 10))
        assertEquals(listOf(2), ViewerPrefetch.targets(current = 4, previous = 5, size = 10))
    }

    @Test
    fun `nothing outside the sequence`() {
        assertEquals(emptyList<Int>(), ViewerPrefetch.targets(current = 1, previous = 2, size = 10))
        assertEquals(listOf(3), ViewerPrefetch.targets(current = 1, previous = null, size = 10))
        assertEquals(emptyList<Int>(), ViewerPrefetch.targets(current = 8, previous = 7, size = 10))
        assertEquals(emptyList<Int>(), ViewerPrefetch.targets(current = 0, previous = null, size = 1))
    }

    @Test
    fun `an original only where data is free, a video's thumbnail anywhere`() {
        val photo = MediaRecord(index = 1, thumbnailUrl = "/thumbs/1/a.jpg", fileSize = 4_000_000)
        val video = MediaRecord(index = 2, mediaType = "video", thumbnailUrl = "/thumbs/2/b.jpg", fileSize = 900_000_000)

        assertEquals(Kind.ORIGINAL, ViewerPrefetch.kindOf(photo, metered = false))
        assertEquals(Kind.NOTHING, ViewerPrefetch.kindOf(photo, metered = true))
        assertEquals(Kind.THUMBNAIL, ViewerPrefetch.kindOf(video, metered = false))
        assertEquals(Kind.THUMBNAIL, ViewerPrefetch.kindOf(video, metered = true))
    }

    @Test
    fun `nothing for a huge original, an audio, the phone's files or an unknown item`() {
        val huge = MediaRecord(index = 1, fileSize = ViewerPrefetch.MAX_ORIGINAL_BYTES + 1)

        for (record in listOf(
            huge,
            MediaRecord(index = 2, mediaType = "audio"),
            MediaRecord(index = 3, localCopyUri = "content://media/3"),
            MediaRecord(index = 4, deviceUri = "content://media/4"),
            null,
        )) {
            assertEquals(Kind.NOTHING, ViewerPrefetch.kindOf(record, metered = false))
        }
    }

    @Test
    fun `the viewer knows the grid's records until another sequence replaces them`() {
        ViewerSequence.setRecords(listOf(MediaRecord(index = 7, fileSize = 1)))
        assertEquals(1L, ViewerSequence.record(7)?.fileSize)
        assertNull(ViewerSequence.record(8))

        ViewerSequence.set(emptyList())
        assertNull(ViewerSequence.record(7))
    }
}
