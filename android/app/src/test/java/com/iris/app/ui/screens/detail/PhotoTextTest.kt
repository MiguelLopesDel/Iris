package com.iris.app.ui.screens.detail

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class PhotoTextTest {
    // "ab cd" on one line, "ef" on the next: one glyph per character.
    private fun glyph(text: String, left: Float, top: Float, word: Int, line: Int) =
        PhotoText.Glyph(text, PhotoText.Box(left, top, left + 10f, top + 20f), word, line)

    private val glyphs = listOf(
        glyph("a", 0f, 0f, word = 0, line = 0),
        glyph("b", 10f, 0f, word = 0, line = 0),
        glyph("c", 30f, 0f, word = 1, line = 0),
        glyph("d", 40f, 0f, word = 1, line = 0),
        glyph("e", 0f, 40f, word = 2, line = 1),
        glyph("f", 10f, 40f, word = 2, line = 1),
    )

    @Test
    fun `a wide image fitted in a tall view is centred, and maps back`() {
        val fit = PhotoText.fit(200, 100, 100f, 300f)
        assertEquals(0.5f, fit.scale, 0.0001f)
        assertEquals(125f, fit.dy, 0.0001f)
        assertEquals(PhotoText.Box(5f, 130f, 45f, 135f), fit.toView(PhotoText.Box(10f, 10f, 90f, 20f)))
        assertEquals(10f, fit.toImageX(5f), 0.0001f)
        assertEquals(10f, fit.toImageY(130f), 0.0001f)
    }

    @Test
    fun `an empty view or image does not divide by zero`() {
        assertEquals(PhotoText.Fit(1f, 0f, 0f), PhotoText.fit(0, 100, 100f, 100f))
    }

    @Test
    fun `a press finds the character under it, with slack for a finger`() {
        assertEquals(2, PhotoText.glyphAt(glyphs, 35f, 10f))
        assertNull(PhotoText.glyphAt(glyphs, 25f, 30f))
        assertEquals(4, PhotoText.glyphAt(glyphs, 5f, 37f, slack = 5f))
    }

    @Test
    fun `between words the nearest character is taken`() {
        assertEquals(1, PhotoText.nearestGlyph(glyphs, 22f, 10f))
        assertEquals(5, PhotoText.nearestGlyph(glyphs, 100f, 100f))
    }

    @Test
    fun `a long press takes the whole word`() {
        assertEquals(2..3, PhotoText.wordRange(glyphs, 3))
        assertEquals(4..5, PhotoText.wordRange(glyphs, 4))
    }

    @Test
    fun `dragging keeps the pressed word and grows either way`() {
        assertEquals(2..4, PhotoText.extend(2..3, 4))
        assertEquals(0..3, PhotoText.extend(2..3, 0))
        assertEquals(2..3, PhotoText.extend(2..3, 2))
    }

    @Test
    fun `copied text puts back spaces between words and breaks between lines`() {
        assertEquals("ab cd\nef", PhotoText.textOf(glyphs, glyphs.indices))
        assertEquals("d\ne", PhotoText.textOf(glyphs, 3..4))
        assertEquals("b c", PhotoText.textOf(glyphs, 1..2))
    }

    @Test
    fun `the highlight is one box per line`() {
        assertEquals(
            listOf(PhotoText.Box(10f, 0f, 50f, 20f), PhotoText.Box(0f, 40f, 10f, 60f)),
            PhotoText.lineBoxes(glyphs, 1..4),
        )
    }
}
