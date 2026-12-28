package com.iris.app.data.search

import android.app.Application
import androidx.test.core.app.ApplicationProvider
import com.iris.app.data.model.MediaRecord
import com.iris.app.data.sync.MediaFingerprint
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34], application = Application::class)
class PhoneSearchIndexTest {
    private lateinit var index: PhoneSearchIndex

    @Before
    fun open() {
        index = PhoneSearchIndex(ApplicationProvider.getApplicationContext(), name = null)
    }

    @After
    fun close() = index.close()

    private fun photo(id: Int, name: String = "IMG_%04d.jpg".format(id), folder: String = "Camera", type: String = "image", modified: Long = 1) =
        MediaRecord(
            index = -id,
            arquivo = name,
            fileMtime = id.toDouble(),
            fileSize = 10,
            mediaType = type,
            deviceUri = "content://media/external/file/$id",
            deviceFolder = folder,
            deviceFingerprint = MediaFingerprint(10, modified, modified),
        )

    private fun found(query: String, type: String = "all", nameOnly: Boolean = false, from: Double? = null, until: Double? = null) =
        index.search(query, type, nameOnly, from, until, limit = 50).records.map { it.index }

    private fun read(vararg texts: Pair<Int, String>) {
        val byIndex = texts.toMap()
        index.saveText(index.unread(100).filter { it.uri.substringAfterLast('/').toInt() in byIndex }
            .associateWith { byIndex.getValue(it.uri.substringAfterLast('/').toInt()) })
    }

    @Test
    fun `finds a word the reader took a digit for a letter in, and codes as written`() {
        index.update(listOf(photo(1), photo(2)))
        read(1 to "RECIB0 de pagamento", 2 to "placa ABC1D05 tota1")

        assertEquals(listOf(-1), found("recibo"))
        assertEquals(listOf(-2), found("total"))
        assertEquals(listOf(-2), found("abc1d05"))
    }

    @Test
    fun `finds by name, folder and written text, whatever the accents`() {
        index.update(listOf(photo(1), photo(2, folder = "Férias"), photo(3, name = "contrato final.png")))
        read(1 to "RECIBO de Pagamento\nCAFÉ da manhã")

        assertEquals(listOf(-1), found("cafe"))
        assertEquals(listOf(-1), found("recibo do pagam"))
        assertEquals(listOf(-2), found("ferias"))
        assertEquals(listOf(-3), found("contrato"))
        assertEquals(emptyList<Int>(), found("recibo contrato"))
        assertEquals(listOf(-2), found("0002", nameOnly = true))
        assertEquals(listOf(-3), found("trato fin", nameOnly = true))
    }

    @Test
    fun `characters of the match syntax are searched, not run`() {
        index.update(listOf(photo(1)))
        read(1 to "total: 10")
        assertEquals(listOf(-1), found("\"total: * OR NOT ("  .replace("OR NOT", "")))
        assertEquals(emptyList<Int>(), found("\"*()"))
    }

    @Test
    fun `newest first, by kind and period`() {
        index.update(listOf(photo(1), photo(2, type = "video"), photo(3)))
        assertEquals(listOf(-3, -2, -1), found(""))
        assertEquals(listOf(-2), found("img", type = "video"))
        assertEquals(listOf(-2), found("", from = 2.0, until = 3.0))
    }

    @Test
    fun `text is read again only when the file changed`() {
        index.update(listOf(photo(1), photo(2), photo(3)))
        read(1 to "um", 2 to "dois", 3 to "tres")
        assertTrue(index.coverage().complete)

        // 1 is gone, 2 was edited, 3 was renamed.
        index.update(listOf(photo(2, modified = 9), photo(3, name = "nota.jpg")))

        assertEquals(listOf("content://media/external/file/2"), index.unread(10).map { it.uri })
        assertEquals(emptyList<Int>(), found("um"))
        assertEquals(emptyList<Int>(), found("dois"))
        assertEquals(listOf(-3), found("tres nota"))
        assertEquals(PhoneTextCoverage(1, 2), index.coverage())
    }

    @Test
    fun `text read from a file that changed meanwhile is dropped`() {
        index.update(listOf(photo(1)))
        val listed = index.unread(1).single()
        index.update(listOf(photo(1, modified = 5)))
        index.saveText(mapOf(listed to "antigo"))

        assertEquals(emptyList<Int>(), found("antigo"))
        assertEquals(1, index.unread(1).size)
    }
}
