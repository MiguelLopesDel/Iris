package com.iris.app.ui.screens

import com.iris.app.data.model.SpaceItem
import com.iris.app.ui.screens.spaces.spaceMediaContent
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class SpaceMediaContentTest {
    private fun shown(type: String) = spaceMediaContent(
        SpaceItem(id = 1, name = "item", mediaType = type, thumbnailUrl = "/thumb", originalUrl = "/file"),
    ) { "server:$it" }

    @Test
    fun `a photo opens as its own file and can be zoomed`() {
        assertEquals("server:/file", shown("image").image)
        assertEquals("server:/thumb", shown("image").preview)
        assertFalse(shown("image").isPlayable)
    }

    @Test
    fun `a video shows its poster and plays`() {
        assertEquals("server:/thumb", shown("video").image)
        assertTrue(shown("video").isPlayable)
    }

    @Test
    fun `an audio plays without a picture`() {
        assertNull(shown("audio").image)
        assertNull(shown("audio").preview)
        assertTrue(shown("audio").isPlayable)
    }
}
