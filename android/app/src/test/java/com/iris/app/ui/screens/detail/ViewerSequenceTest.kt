package com.iris.app.ui.screens.detail

import com.iris.app.data.model.MediaRecord
import org.junit.Assert.assertEquals
import org.junit.Test

class ViewerSequenceTest {

    private fun server(vararg indices: Int) = indices.map { ViewerItem.Server(it) }

    @Test
    fun `the viewer pages through the grid it was opened from`() {
        ViewerSequence.set(server(7, 3, 9))

        assertEquals(server(7, 3, 9), ViewerSequence.around(ViewerItem.Server(3)))
    }

    private fun records(vararg indices: Int) = indices.map { MediaRecord(index = it) }

    @Test
    fun `the viewer goes on through what the grid loads later`() {
        val opened = server(7, 3, 9)

        assertEquals(server(7, 3, 9, 4, 5), ViewerSequence.extended(opened, records(7, 3, 9, 4, 5)))
        // A new photo above and one the grid let go of do not move the pages.
        assertEquals(server(7, 3, 9, 4), ViewerSequence.extended(opened, records(1, 3, 9, 4)))
        assertEquals(opened, ViewerSequence.extended(opened, records(7, 3, 9)))
        assertEquals(opened, ViewerSequence.extended(opened, records(20, 21)))
    }

    @Test
    fun `only an item of the grid goes on through it`() {
        val source = ViewerSource(kotlinx.coroutines.flow.emptyFlow()) {}
        ViewerSequence.setRecords(records(7, 3), source)

        assertEquals(source, ViewerSequence.sourceFor(ViewerItem.Server(3)))
        assertEquals(null, ViewerSequence.sourceFor(ViewerItem.Server(42)))
        ViewerSequence.setRecords(records(7, 3))
        assertEquals(null, ViewerSequence.sourceFor(ViewerItem.Server(3)))
    }

    @Test
    fun `an item outside the known grid opens alone`() {
        ViewerSequence.set(server(7, 3, 9))

        assertEquals(server(42), ViewerSequence.around(ViewerItem.Server(42)))
    }

    @Test
    fun `an item listed twice appears once`() {
        ViewerSequence.set(server(1, 2, 1))

        assertEquals(server(1, 2), ViewerSequence.around(ViewerItem.Server(1)))
    }

    @Test
    fun `the phone's own photos page along with Iris's, in the grid's order`() {
        ViewerSequence.setRecords(
            listOf(
                MediaRecord(index = 5, arquivo = "IMG_0001.jpg"),
                MediaRecord(index = -1, arquivo = "IMG_0002.jpg", deviceUri = "content://media/photo/2"),
                MediaRecord(index = 6, arquivo = "IMG_0003.jpg"),
            )
        )

        val device = ViewerItem.Device("content://media/photo/2")
        assertEquals(
            listOf(ViewerItem.Server(5), device, ViewerItem.Server(6)),
            ViewerSequence.around(device),
        )
    }

    @Test
    fun `a viewer restored after process death opens on its item, not the saved page`() {
        // Process death: the grid's sequence is gone, the saved state is not.
        ViewerSequence.set(emptyList())
        val start = ViewerItem.Server(88)

        val sequence = ViewerSequence.around(start)
        // The item the user had swiped to belonged to the lost sequence.
        val page = ViewerSequence.pageOf(sequence, savedKey = ViewerItem.Server(91).key, start = start)

        assertEquals(listOf(start), sequence)
        assertEquals(0, page)
    }

    @Test
    fun `a viewer recreated with its sequence returns to the item it was on`() {
        ViewerSequence.set(server(7, 3, 9))
        val start = ViewerItem.Server(3)

        val sequence = ViewerSequence.around(start)

        assertEquals(2, ViewerSequence.pageOf(sequence, savedKey = ViewerItem.Server(9).key, start = start))
        assertEquals(1, ViewerSequence.pageOf(sequence, savedKey = start.key, start = start))
    }

    @Test
    fun `server items carry their stable database id and look up by it`() {
        val first = MediaRecord(index = 5, dbId = 42, arquivo = "IMG_0042.jpg")
        val second = MediaRecord(index = 6, dbId = 43, arquivo = "IMG_0043.jpg")
        ViewerSequence.setRecords(listOf(first, second))

        val item = ViewerItem.of(first) as ViewerItem.Server
        assertEquals(42, item.dbId)
        assertEquals("server:id:42", item.key)
        assertEquals(first, ViewerSequence.record(ViewerItem.Server(index = 999, dbId = 42)))
    }
}
