package com.iris.app.ui.screens.detail

import kotlin.math.max
import kotlin.math.min

/**
 * The plain logic behind selecting a photo's text on the phone: the
 * characters the recognizer found, which one a finger is on, how a selection
 * grows, and what gets copied. Kept free of Android types so it is tested on
 * the JVM. Positions here are in image pixels.
 */
internal object PhotoText {

    /** An axis-aligned box. */
    data class Box(val left: Float, val top: Float, val right: Float, val bottom: Float) {
        fun contains(x: Float, y: Float, slack: Float = 0f): Boolean =
            x >= left - slack && x <= right + slack && y >= top - slack && y <= bottom + slack

        /** Distance from a point to the box; zero inside it. */
        fun distanceTo(x: Float, y: Float): Float {
            val dx = max(max(left - x, 0f), x - right)
            val dy = max(max(top - y, 0f), y - bottom)
            return kotlin.math.sqrt(dx * dx + dy * dy)
        }

        fun union(other: Box) = Box(
            min(left, other.left), min(top, other.top), max(right, other.right), max(bottom, other.bottom),
        )
    }

    /**
     * One selectable piece of text, a character when the recognizer gives
     * them, in reading order; [word] and [line] number the word and line it
     * belongs to, so copying can put the spaces and line breaks back.
     */
    data class Glyph(val text: String, val box: Box, val word: Int, val line: Int)

    /** How an image lands in a view when fitted: view = d + image × scale. */
    data class Fit(val scale: Float, val dx: Float, val dy: Float) {
        fun toView(box: Box): Box = Box(
            left = dx + box.left * scale,
            top = dy + box.top * scale,
            right = dx + box.right * scale,
            bottom = dy + box.bottom * scale,
        )

        fun toImageX(x: Float): Float = (x - dx) / scale
        fun toImageY(y: Float): Float = (y - dy) / scale
    }

    fun fit(imageWidth: Int, imageHeight: Int, viewWidth: Float, viewHeight: Float): Fit {
        if (imageWidth <= 0 || imageHeight <= 0 || viewWidth <= 0f || viewHeight <= 0f) return Fit(1f, 0f, 0f)
        val scale = min(viewWidth / imageWidth, viewHeight / imageHeight)
        return Fit(
            scale = scale,
            dx = (viewWidth - imageWidth * scale) / 2f,
            dy = (viewHeight - imageHeight * scale) / 2f,
        )
    }

    /** The glyph under ([x], [y]), with [slack] around each box, or null; nearest wins an overlap. */
    fun glyphAt(glyphs: List<Glyph>, x: Float, y: Float, slack: Float = 0f): Int? =
        glyphs.indices
            .filter { glyphs[it].box.contains(x, y, slack) }
            .minByOrNull { glyphs[it].box.distanceTo(x, y) }

    /** The glyph closest to ([x], [y]): where a selection reaches when the finger is between words. */
    fun nearestGlyph(glyphs: List<Glyph>, x: Float, y: Float): Int? =
        glyphs.indices.minByOrNull { glyphs[it].box.distanceTo(x, y) }

    /** Every glyph of the word [index] is in: what a long press selects. */
    fun wordRange(glyphs: List<Glyph>, index: Int): IntRange {
        val word = glyphs[index].word
        var first = index
        var last = index
        while (first > 0 && glyphs[first - 1].word == word) first--
        while (last < glyphs.lastIndex && glyphs[last + 1].word == word) last++
        return first..last
    }

    /**
     * The selection after dragging from a long-pressed [word] to glyph [to]:
     * it keeps the whole word and grows towards the finger, either way.
     */
    fun extend(word: IntRange, to: Int): IntRange =
        if (to >= word.first) word.first..max(word.last, to) else to..word.last

    /** The text of [range], with a space between words and a line break between lines. */
    fun textOf(glyphs: List<Glyph>, range: IntRange): String = buildString {
        for (index in range) {
            val glyph = glyphs.getOrNull(index) ?: continue
            val previous = glyphs.getOrNull(index - 1)
            if (index != range.first && previous != null) {
                when {
                    previous.line != glyph.line -> append('\n')
                    previous.word != glyph.word -> append(' ')
                }
            }
            append(glyph.text)
        }
    }

    /** One box per line covering the glyphs of [range]: what the selection highlight draws. */
    fun lineBoxes(glyphs: List<Glyph>, range: IntRange): List<Box> =
        range.mapNotNull { glyphs.getOrNull(it) }
            .groupBy { it.line }
            .values
            .map { line -> line.map { it.box }.reduce(Box::union) }
}
