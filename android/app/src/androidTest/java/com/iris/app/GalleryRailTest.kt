package com.iris.app

import android.graphics.Bitmap
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.semantics.getOrNull
import androidx.compose.ui.test.hasContentDescription
import androidx.compose.ui.test.hasTestTag
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.junit4.createEmptyComposeRule
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performTouchInput
import androidx.compose.ui.test.swipeUp
import androidx.test.core.app.ActivityScenario
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import com.iris.app.data.LibraryChanges
import com.iris.app.data.remote.IrisApiClient
import com.iris.app.ui.screens.gallery.GALLERY_GRID_TAG
import com.iris.app.ui.screens.gallery.GALLERY_RAIL_LABEL_TAG
import com.iris.app.ui.screens.gallery.GALLERY_RAIL_TAG
import java.io.File
import java.time.YearMonth
import java.time.ZoneId
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import okhttp3.mockwebserver.MockWebServer
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.ClassRule
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith

/**
 * The real app over a library of 18,000 synthetic items, on a server that takes
 * a while to answer: scrolled, and taken along the rail at the side. Leaves
 * screenshots in the app's files ("screens"), to be looked at.
 */
@RunWith(AndroidJUnit4::class)
class GalleryRailTest {

    companion object {
        @get:ClassRule
        @JvmStatic
        val portugueseUi = PortugueseUiRule()
    }

    @get:Rule
    val compose = createEmptyComposeRule()

    private val server = MockWebServer()
    private val library = SyntheticLibrary(
        count = 18_000,
        newest = YearMonth.of(2024, 12).atEndOfMonth().atTime(12, 0).atZone(ZoneId.systemDefault()).toInstant(),
        latencyMillis = 40,
    )
    private lateinit var app: IrisApplication
    private lateinit var scenario: ActivityScenario<MainActivity>

    @Before
    fun setUp() {
        server.dispatcher = library
        server.start()
        app = InstrumentationRegistry.getInstrumentation().targetContext.applicationContext as IrisApplication
        val url = server.url("/").toString()
        runBlocking {
            withTimeout(10_000) { app.isServerConfigurationReady.first { it } }
            app.settingsRepository.updateServerUrl(url)
        }
        app.apiClient.updateBaseUrl(url)
        app.allowCleartext(server)
        app.credentialsStore.saveSession(
            deviceId = "rail-device", accessToken = "rail-token", refreshToken = "rail-refresh",
            expiresInSeconds = 3600, username = "alice", serverOrigin = IrisApiClient.getOrigin(url),
        )
        runBlocking {
            app.credentialsStore.accountIdentity.value?.let {
                app.settingsRepository.answerBackupSetupPrompt(it, configureFolders = false)
            }
        }
        scenario = ActivityScenario.launch(MainActivity::class.java)
        waitFor("the newest item") { library.items.first().name in shown() }
    }

    @After
    fun tearDown() {
        if (::scenario.isInitialized) scenario.close()
        app.credentialsStore.clearCredentials()
        app.allowCleartext(server, allowed = false)
        server.shutdown()
    }

    @Test
    fun scrolling_down_never_waits_for_the_next_page() {
        picture("1-open")
        assertEquals(1, compose.onAllNodes(hasText("16.200 fotos · 1.800 vídeos")).fetchSemanticsNodes().size)
        waitForQuiet()
        val waits = mutableListOf<Int>()
        repeat(15) { swipe ->
            compose.onNodeWithTag(GALLERY_GRID_TAG).performTouchInput {
                swipeUp(startY = bottom - 40f, endY = top + 40f, durationMillis = 180)
            }
            if (compose.onAllNodes(hasText("Carregando mais", substring = true)).fetchSemanticsNodes().isNotEmpty()) waits += swipe
            if (swipe % 5 == 4) picture("2-scrolled-$swipe")
        }
        assertTrue("met the end of what was loaded at swipes $waits; pages ${library.pages}", waits.isEmpty())
    }

    @Test
    fun the_next_page_comes_though_the_first_is_being_read_again() {
        // The library changes all along, as while a backup runs, and each time the gallery reads its start again.
        repeat(8) {
            LibraryChanges.changed()
            compose.onNodeWithTag(GALLERY_GRID_TAG).performTouchInput {
                swipeUp(startY = bottom - 40f, endY = top + 40f, durationMillis = 180)
            }
        }
        compose.onNodeWithTag(GALLERY_GRID_TAG).performTouchInput {
            swipeUp(startY = bottom - 40f, endY = top + 40f, durationMillis = 180)
        }
        waitFor("the pages after the first") { library.pages.any { it.startsWith("2/72") || it.startsWith("3/72") } }
        waitFor("the end of the wait") {
            compose.onAllNodes(hasText("Carregando mais", substring = true)).fetchSemanticsNodes().none { it.layoutInfo.isPlaced }
        }
        picture("7-changing-library")
    }

    @Test
    fun the_rail_covers_the_whole_library_and_says_the_date() {
        waitForQuiet()
        assertTrue("the days were never asked", library.timelines.get() > 0)
        showRail(up = true)
        val rail = compose.onNodeWithTag(GALLERY_RAIL_TAG)
        rail.performTouchInput {
            down(Offset(centerX, 60f))
            moveTo(Offset(centerX, height * 0.2f))
            moveTo(Offset(centerX, height * 0.5f))
        }
        compose.mainClock.autoAdvance = true
        compose.waitForIdle()
        val half = library.items[library.items.size / 2]
        val label = labelShown()
        picture("3-dragging-half")
        val year = library.dayOf(half).take(4)
        assertTrue("$label is not a day of $year", Regex("\\d{1,2} de \\p{L}+ de $year").matches(label))
        // The whole date is drawn, inside the screen.
        val box = compose.onNodeWithTag(GALLERY_RAIL_LABEL_TAG).fetchSemanticsNode()
        val density = app.resources.displayMetrics.density
        assertTrue("the label is ${box.size.width / density} dp wide", box.size.width / density > 100)
        assertTrue(box.boundsInRoot.left >= 0f)

        rail.performTouchInput { up() }
        waitFor("the middle of the library") {
            shown().firstOrNull()?.let { name -> library.dayOf(library.items.first { it.name == name }).take(4) == year } == true
        }
        compose.onNodeWithText(label).fetchSemanticsNode()
        picture("4-released-half")

        // To the very end, in one movement.
        val pages = library.pages.size
        showRail(up = true)
        rail.performTouchInput {
            down(Offset(centerX, height * 0.5f))
            moveTo(Offset(centerX, height * 0.8f))
            moveTo(Offset(centerX, height - 1f))
            up()
        }
        compose.mainClock.autoAdvance = true
        waitFor("the oldest item") { library.items.last().name in shown() }
        picture("5-end")
        val asked = library.pages.drop(pages).filterNot { it.endsWith("/200") }
        assertTrue("asked $asked", asked.size <= 12)

        // And back to the newest.
        showRail(up = false)
        rail.performTouchInput {
            down(Offset(centerX, height - 40f))
            moveTo(Offset(centerX, height * 0.4f))
            moveTo(Offset(centerX, 0f))
            up()
        }
        compose.mainClock.autoAdvance = true
        waitFor("the newest item again") { shown().firstOrNull() == library.items.first().name }
        picture("6-newest")
    }

    /** Moves the grid a little: the rail answers only while it shows, so the clock is left stopped for the drag. */
    private fun showRail(up: Boolean) {
        compose.waitForIdle()
        compose.mainClock.autoAdvance = false
        val step = Offset(0f, if (up) -120f else 120f)
        compose.onNodeWithTag(GALLERY_GRID_TAG).performTouchInput { down(center); moveBy(step); moveBy(step) }
        compose.mainClock.advanceTimeBy(200)
        compose.onNodeWithTag(GALLERY_GRID_TAG).performTouchInput { up() }
        compose.mainClock.advanceTimeBy(100)
    }

    private fun labelShown(): String = compose.onNodeWithTag(GALLERY_RAIL_LABEL_TAG).fetchSemanticsNode()
        .config[SemanticsProperties.Text].joinToString("") { it.text }

    private fun shown(): List<String> = runCatching {
        val grid = compose.onNode(hasTestTag(GALLERY_GRID_TAG)).fetchSemanticsNode().boundsInRoot
        compose.onAllNodes(hasContentDescription("IMG_", substring = true).or(hasContentDescription("VID_", substring = true)))
            .fetchSemanticsNodes()
            // The grid keeps some cards that left the screen, with the place they had.
            .filter { it.layoutInfo.isPlaced }
            .filter { it.positionInRoot.y + it.size.height / 2 in grid.top..grid.bottom }
            .sortedWith(compareBy({ it.positionInRoot.y }, { it.positionInRoot.x }))
            .mapNotNull { node ->
                node.config.getOrNull(SemanticsProperties.ContentDescription)
                    ?.firstOrNull { it.startsWith("IMG_") || it.startsWith("VID_") }
            }
    }.getOrDefault(emptyList())

    /** Until the server has not been asked for a while. */
    private fun waitForQuiet() {
        var before = -1
        waitFor("a quiet server") {
            Thread.sleep(1_500)
            (server.requestCount == before).also { before = server.requestCount }
        }
    }

    private fun waitFor(what: String, condition: () -> Boolean) {
        try {
            compose.waitUntil(20_000, condition)
        } catch (error: androidx.compose.ui.test.ComposeTimeoutException) {
            picture("failed-${what.replace(' ', '-')}")
            throw AssertionError("Waited for $what; on screen: ${shown()}; pages: ${library.pages}", error)
        }
    }

    private fun picture(name: String) {
        val screen = InstrumentationRegistry.getInstrumentation().uiAutomation.takeScreenshot() ?: return
        val folder = File(app.getExternalFilesDir(null), "screens").apply { mkdirs() }
        File(folder, "$name.png").outputStream().use { screen.compress(Bitmap.CompressFormat.PNG, 100, it) }
    }
}
