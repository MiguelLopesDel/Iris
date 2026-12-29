package com.iris.app.ui.screens.collections

import com.iris.app.data.model.MediaRecord
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class CollectionErrorScreenTest {

    @Test
    fun `a failed later page keeps the loaded photos on screen`() {
        val loaded = CollectionMediaUiState(
            collectionId = 1, collectionName = "Férias", members = listOf(MediaRecord(index = 1)), page = 1,
        )

        assertFalse(loaded.copy(error = "O servidor respondeu 500").showsErrorScreen)
    }

    @Test
    fun `an item pushed into the next page by a new one is not shown twice`() {
        fun item(id: Int, index: Int = id) = MediaRecord(index = index, dbId = id)

        assertEquals(listOf(1, 2, 3), withPage(listOf(item(1), item(2)), listOf(item(2), item(3))).map { it.dbId })
        // The catalogue moved: the same item at another position, another item at a position in use.
        assertEquals(
            listOf(1, 2, 4),
            withPage(listOf(item(1), item(2)), listOf(item(2, 7), item(3, 1), item(4, 8))).map { it.dbId },
        )
    }

    @Test
    fun `a collection that could not load at all shows the error`() {
        assertTrue(CollectionMediaUiState(collectionId = 1, collectionName = "Férias", error = "offline").showsErrorScreen)
    }
}
