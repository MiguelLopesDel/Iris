package com.iris.app.ui.screens

import com.iris.app.data.model.DuplicateGroup
import com.iris.app.data.model.DuplicateItem
import com.iris.app.ui.screens.duplicates.duplicateRows
import org.junit.Assert.assertEquals
import org.junit.Test

class DuplicateRowsTest {
    private fun group(vararg ids: Int) =
        DuplicateGroup(items = ids.map { DuplicateItem(index = it, dbId = it * 10, arquivo = "foto-$it.jpg") })

    @Test
    fun `a group left with one item after the trash is no longer a duplicate`() {
        val rows = duplicateRows(listOf(group(1, 2), group(3, 4, 5)), gone = setOf(20, 30))
        assertEquals(listOf(listOf(40, 50)), rows.map { row -> row.map { it.dbId } })
    }
}
