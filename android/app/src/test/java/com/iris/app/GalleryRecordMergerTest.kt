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
    fun `an item repeated by the next page is shown once, with its new index`() {
        // Between the two pages an older item was deleted and a new one uploaded:
        // the page's edge moved by one, and so did the catalogue positions.
        val first = listOf(onServer(id = 12, index = 11, mtime = 12.0), onServer(id = 11, index = 10, mtime = 11.0))
        val second = listOf(onServer(id = 11, index = 9, mtime = 11.0), onServer(id = 10, index = 8, mtime = 10.0))

        val loaded = merger.joined(first, second)

        assertEquals(listOf(12 to 11, 11 to 9, 10 to 8), loaded.map { it.dbId to it.index })
        assertEquals(loaded, merger.merge(loaded, emptyList()))
    }

    @Test
    fun `another item at an index already loaded is not left out`() {
        val first = listOf(onServer(id = 12, index = 10, mtime = 12.0))
        val second = listOf(onServer(id = 11, index = 10, mtime = 11.0))

        assertEquals(listOf(12, 11), merger.joined(first, second).map { it.dbId })
    }

    @Test
    fun `the grid never gets the same item twice`() {
        val repeated = listOf(onServer(id = 5, index = 4, mtime = 5.0), onServer(id = 5, index = 3, mtime = 5.0))
        val phone = record(index = -7, hash = null, mtime = 9.0, deviceUri = "content://local/7")

        val shown = merger.merge(repeated, listOf(phone, phone))

        assertEquals(listOf(null, 5), shown.map { it.dbId })
    }

    private fun onServer(id: Int, index: Int, mtime: Double) =
        record(index = index, hash = "hash-$id", mtime = mtime).copy(dbId = id)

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
