package com.iris.app.ui.screens.detail

import com.iris.app.data.model.MediaRecord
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
    fun `the grid's records tell what to fetch, phone files are not fetched`() {
        ViewerSequence.setRecords(
            listOf(
                MediaRecord(index = 1, resolvedPath = "/m/IMG_0001.jpg", thumbnailUrl = "/thumbs/1/a.jpg"),
                MediaRecord(index = 2, resolvedPath = "/m/VID_0002.mp4", mediaType = "video", thumbnailUrl = "/thumbs/2/b.jpg"),
                MediaRecord(index = 3, resolvedPath = "/m/IMG_0003.jpg", localCopyUri = "content://media/3"),
            )
        )

        assertEquals("/m/IMG_0001.jpg", ViewerSequence.preview(1)?.path)
        assertEquals(true, ViewerSequence.preview(2)?.isVideo)
        assertNull(ViewerSequence.preview(3))
        ViewerSequence.set(emptyList())
        assertNull(ViewerSequence.preview(1))
    }
}
