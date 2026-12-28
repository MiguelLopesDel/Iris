package com.iris.app.ui.components

import com.iris.app.data.model.MediaRecord
import java.io.IOException
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class FilesToShareTest {
    private val asked = mutableListOf<Int>()
    private val askedIds = mutableListOf<Int?>()

    private fun files(records: List<MediaRecord>, detail: (Int) -> Result<MediaRecord>) = runBlocking {
        filesToShare(records) { index, dbId -> asked += index; askedIds += dbId; detail(index) }
    }

    @Test
    fun `an item whose list carried no path is asked of the server`() {
        val light = MediaRecord(index = 1, arquivo = "IMG_0001.jpg")
        val full = MediaRecord(index = 2, arquivo = "IMG_0002.jpg", resolvedPath = "/library/IMG_0002.jpg")

        val files = files(listOf(light, full)) { Result.success(light.copy(resolvedPath = "/library/IMG_0001.jpg")) }

        assertEquals(
            listOf("/library/IMG_0001.jpg" to "IMG_0001.jpg", "/library/IMG_0002.jpg" to "IMG_0002.jpg"),
            files.getOrThrow(),
        )
        // The other already had its own (a server without light lists).
        assertEquals(listOf(1), asked)
    }

    @Test
    fun `the item is asked by its stable id, since its position may be another photo's by now`() {
        files(listOf(MediaRecord(index = 4, dbId = 90))) { Result.success(MediaRecord(index = 3, dbId = 90, resolvedPath = "/a.jpg")) }

        assertEquals(listOf<Int?>(90), askedIds)
    }

    @Test
    fun `one that cannot be read fails the share, with its reason`() {
        val files = files(listOf(MediaRecord(index = 1), MediaRecord(index = 2))) { Result.failure(IOException("offline")) }

        assertTrue(files.isFailure)
        assertEquals("offline", files.exceptionOrNull()?.message)
        assertEquals(listOf(1), asked)
    }
}
