package com.iris.app.ui.screens.gallery

import android.app.Application
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.lazy.grid.GridCells
import androidx.compose.foundation.lazy.grid.LazyVerticalGrid
import androidx.compose.foundation.lazy.grid.rememberLazyGridState
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.test.getUnclippedBoundsInRoot
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.performTouchInput
import androidx.compose.ui.unit.dp
import com.iris.app.data.model.TimelineBucket
import com.iris.app.data.model.TimelineDayBucket
import com.iris.app.data.model.TimelineResponse
import java.time.LocalDate
import java.time.LocalDateTime
import java.time.ZoneOffset
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode

@RunWith(RobolectricTestRunner::class)
@GraphicsMode(GraphicsMode.Mode.NATIVE)
@Config(sdk = [34], application = Application::class, qualifiers = "pt-rBR-w360dp-h700dp")
class FastScrollbarTest {

    @get:Rule
    val compose = createComposeRule()

    private val timeline = TimelineResponse(
        total = 100,
        buckets = listOf(
            TimelineBucket("2024-12", 60, 0), TimelineBucket("2020-01", 30, 60), TimelineBucket("unknown", 10, 90),
        ),
        days = listOf(
            TimelineDayBucket("2024-12-28", 40, 0), TimelineDayBucket("2024-12-02", 20, 40),
            TimelineDayBucket("2020-01-15", 30, 60), TimelineDayBucket("unknown", 10, 90),
        ),
    )

    private fun at(text: String) = LocalDateTime.parse(text).toEpochSecond(ZoneOffset.UTC).toDouble()

    @Test
    fun `each day takes the length of its items`() {
        val rail = LibraryRail(timeline, ZoneOffset.UTC)
        assertEquals("2024-12-28", rail.entryAt(0f))
        assertEquals("2024-12-02", rail.entryAt(0.5f))
        assertEquals("2020-01-15", rail.entryAt(0.75f))
        assertEquals("unknown", rail.entryAt(1f))
        assertTrue(rail.isNewest("2024-12-28"))
    }

    @Test
    fun `an item falls inside its day`() {
        val rail = LibraryRail(timeline, ZoneOffset.UTC)
        assertEquals(0.2f, rail.fractionOf(at("2024-12-28T12:00:00")), 0.01f)
        assertEquals(0.75f, rail.fractionOf(at("2020-01-15T12:00:00")), 0.01f)
        // Only on the phone: newer than all, between two days, older than all.
        assertEquals(0f, rail.fractionOf(at("2025-02-01T12:00:00")), 0.01f)
        assertEquals(0.6f, rail.fractionOf(at("2022-02-01T12:00:00")), 0.01f)
        assertEquals(0.9f, rail.fractionOf(at("2010-02-01T12:00:00")), 0.01f)
        assertEquals(0.9f, rail.fractionOf(0.0), 0.01f)
    }

    @Test
    fun `a server without days is read by month`() {
        val rail = LibraryRail(timeline.copy(days = emptyList()), ZoneOffset.UTC)
        assertEquals("2020-01", rail.entryAt(0.7f))
        assertTrue(rail.fractionOf(at("2024-12-28T12:00:00")) < rail.fractionOf(at("2024-12-02T12:00:00")))
    }

    @Test
    fun `dragging says the whole date and letting go opens it once`() {
        val opened = mutableListOf<String?>()
        show(LibraryRail(timeline)) { opened += it }

        compose.onNodeWithTag(GALLERY_RAIL_TAG).performTouchInput {
            down(Offset(centerX, 10f))
            moveTo(Offset(centerX, height * 0.3f))
            moveTo(Offset(centerX, height * 0.75f))
        }
        compose.waitForIdle()
        compose.mainClock.advanceTimeBy(100)
        compose.waitForIdle()
        assertEquals("15 de janeiro de 2020", compose.onNodeWithTag(GALLERY_RAIL_LABEL_TAG).fetchSemanticsNode().config[SemanticsProperties.Text].joinToString())
        val label = compose.onNodeWithTag(GALLERY_RAIL_LABEL_TAG).getUnclippedBoundsInRoot()
        assertTrue("${label.right - label.left} wide", label.right - label.left > 120.dp)
        assertTrue(label.left >= 0.dp && label.right <= 330.dp)

        compose.onNodeWithTag(GALLERY_RAIL_TAG).performTouchInput { up() }
        compose.mainClock.advanceTimeBy(100)
        assertEquals(listOf<String?>("2020-01-15"), opened)
    }

    @Test
    fun `the top of the rail is the start of the gallery`() {
        val opened = mutableListOf<String?>()
        show(LibraryRail(timeline)) { opened += it }
        compose.onNodeWithTag(GALLERY_RAIL_TAG).performTouchInput {
            down(Offset(centerX, 200f))
            moveTo(Offset(centerX, 100f))
            moveTo(Offset(centerX, 0f))
            up()
        }
        compose.mainClock.advanceTimeBy(100)
        assertEquals(null, opened.last())
    }

    private fun show(rail: LibraryRail, onOpen: (String?) -> Unit) {
        compose.setContent {
            val grid = rememberLazyGridState()
            Box(Modifier.fillMaxSize()) {
                LazyVerticalGrid(GridCells.Fixed(3), Modifier.testTag("grid"), grid) {
                    items(300) { Box(Modifier.height(120.dp)) }
                }
                FastScrollbar(
                    gridState = grid,
                    sections = listOf(DateSection("Hoje", emptyList())),
                    rail = rail,
                    dateAtTop = { null },
                    opening = false,
                    onOpen = onOpen,
                    modifier = Modifier.align(Alignment.CenterEnd).fillMaxHeight(),
                )
            }
        }
        // The rail answers only while it shows, for a second after the grid moves.
        compose.waitForIdle()
        compose.mainClock.autoAdvance = false
        compose.onNodeWithTag("grid").performTouchInput {
            down(center); moveBy(Offset(0f, -100f)); moveBy(Offset(0f, -100f))
        }
        compose.mainClock.advanceTimeBy(200)
        compose.onNodeWithTag("grid").performTouchInput { up() }
        compose.mainClock.advanceTimeBy(100)
    }
}
