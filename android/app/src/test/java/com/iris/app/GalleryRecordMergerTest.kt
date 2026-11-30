package com.iris.app

import com.iris.app.data.model.MediaRecord
import com.iris.app.ui.screens.gallery.GalleryRecordMerger
import org.junit.Assert.assertEquals
import org.junit.Test

class GalleryRecordMergerTest {
    private val merger = GalleryRecordMerger()

    @Test
    fun `matching content hash hides local copy regardless of hash case`() {
        val remote = record(index = 1, hash = "ab12", mtime = 10.0)
        val localDuplicate = record(index = 2, hash = "AB12", mtime = 20.0, deviceUri = "content://local/2")

        assertEquals(
            listOf(remote.copy(localCopyUri = "content://local/2")),
            merger.merge(listOf(remote), listOf(localDuplicate)),
        )
    }

    @Test
    fun `an item on the phone and in Iris keeps the phone's file to show`() {
        // Drawn from the phone, it shows at once and without the server; Iris's record keeps its features.
        val remote = record(index = 1, hash = "ab12", mtime = 10.0)
        val local = record(index = 2, hash = "AB12", mtime = 20.0, deviceUri = "content://local/2")

        val merged = merger.merge(listOf(remote), listOf(local)).single()

        assertEquals(1, merged.index)
        assertEquals(null, merged.deviceUri)
        assertEquals("content://local/2", merged.localCopyUri)
    }

    @Test
    fun `local copy remains visible until matching remote page is present`() {
        val local = record(index = 2, hash = "ab12", mtime = 20.0, deviceUri = "content://local/2")

        assertEquals(listOf(local), merger.merge(emptyList(), listOf(local)))
    }

    @Test
    fun `records without hashes remain visible and all sources sort newest first`() {
        val olderRemote = record(index = 1, hash = "remote", mtime = 10.0)
        val newestLocal = record(index = 2, hash = null, mtime = 30.0, deviceUri = "content://local/2")
        val noTimestamp = record(index = 3, hash = "", mtime = null, deviceUri = "content://local/3")

        assertEquals(
            listOf(newestLocal, olderRemote, noTimestamp),
            merger.merge(listOf(olderRemote), listOf(noTimestamp, newestLocal))
        )
    }

    @Test
    fun `a phone file not hashed yet joins the server's copy with the same name and size`() {
        val remote = record(index = 1, hash = "ab12", mtime = 10.0, name = "IMG_1.jpg", size = 2048)
        val local = record(index = 2, hash = null, mtime = 20.0, deviceUri = "content://local/2", name = "img_1.JPG", size = 2048)

        assertEquals(
            listOf(remote.copy(localCopyUri = "content://local/2")),
            merger.merge(listOf(remote), listOf(local)),
        )
    }

    @Test
    fun `the same name with another size, or a hash that differs, is another photo`() {
        val remote = record(index = 1, hash = "ab12", mtime = 10.0, name = "IMG_1.jpg", size = 2048)
        val otherSize = record(index = 2, hash = null, mtime = 20.0, deviceUri = "content://local/2", name = "IMG_1.jpg", size = 4096)
        val otherHash = record(index = 3, hash = "cd34", mtime = 30.0, deviceUri = "content://local/3", name = "IMG_1.jpg", size = 2048)

        assertEquals(
            listOf(otherHash, otherSize, remote),
            merger.merge(listOf(remote), listOf(otherSize, otherHash)),
        )
    }

    @Test
    fun `two phone files sharing a name and size are left apart`() {
        val remote = record(index = 1, hash = "ab12", mtime = 10.0, name = "IMG_1.jpg", size = 2048)
        val first = record(index = 2, hash = null, mtime = 20.0, deviceUri = "content://local/2", name = "IMG_1.jpg", size = 2048)
        val second = record(index = 3, hash = null, mtime = 30.0, deviceUri = "content://local/3", name = "IMG_1.jpg", size = 2048)

        assertEquals(listOf(second, first, remote), merger.merge(listOf(remote), listOf(first, second)))
    }

    private fun record(
        index: Int,
        hash: String?,
        mtime: Double?,
        deviceUri: String? = null,
        name: String = "",
        size: Long? = null,
    ) = MediaRecord(
        index = index,
        arquivo = name,
        contentHash = hash,
        fileSize = size,
        fileMtime = mtime,
        deviceUri = deviceUri,
    )
}
