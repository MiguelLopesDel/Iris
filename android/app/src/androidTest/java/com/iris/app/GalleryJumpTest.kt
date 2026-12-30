package com.iris.app

import android.content.ContentValues
import android.graphics.Bitmap
import android.media.ExifInterface
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.provider.MediaStore
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.semantics.getOrNull
import androidx.compose.ui.test.hasContentDescription
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.junit4.createEmptyComposeRule
import androidx.compose.ui.test.onAllNodesWithContentDescription
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performScrollToNode
import androidx.compose.ui.test.performTouchInput
import androidx.compose.ui.test.swipeDown
import androidx.compose.ui.test.swipeUp
import androidx.test.core.app.ActivityScenario
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import com.iris.app.data.LibraryChanges
import com.iris.app.data.local.DeviceGalleryReader
import com.iris.app.data.remote.IrisApiClient
import com.iris.app.ui.screens.gallery.GALLERY_BACK_TO_NEWEST_TAG
import com.iris.app.ui.screens.gallery.GALLERY_CALENDAR_MONTH_BUTTON_TAG
import com.iris.app.ui.screens.gallery.GALLERY_GRID_TAG
import com.iris.app.ui.screens.gallery.GALLERY_MONTHS_TAG
import java.time.Instant
import java.time.YearMonth
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.time.format.TextStyle
import java.util.Locale
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import okhttp3.mockwebserver.MockWebServer
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Assume.assumeTrue
import org.junit.Before
import org.junit.ClassRule
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith

/** The gallery taken to a month of a library of 2,000 synthetic items, and scrolled both ways from it. */
@RunWith(AndroidJUnit4::class)
class GalleryJumpTest {

    companion object {
        @get:ClassRule
        @JvmStatic
        val portugueseUi = PortugueseUiRule()
    }

    @get:Rule
    val compose = createEmptyComposeRule()

    private val server = MockWebServer()
    // Noon of the last day of a past year: no section is "today", and months are whole.
    private val library = SyntheticLibrary(
        count = 2_000,
        newest = YearMonth.of(2024, 12).atEndOfMonth().atTime(12, 0).atZone(ZoneId.systemDefault()).toInstant(),
    )
    private lateinit var app: IrisApplication
    private lateinit var scenario: ActivityScenario<MainActivity>
    private val onPhone = mutableListOf<Uri>()
    private var permissionsAdopted = false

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
            deviceId = "jump-device", accessToken = "jump-token", refreshToken = "jump-refresh",
            expiresInSeconds = 3600, username = "alice", serverOrigin = IrisApiClient.getOrigin(url),
        )
        runBlocking {
            app.credentialsStore.accountIdentity.value?.let {
                app.settingsRepository.answerBackupSetupPrompt(it, configureFolders = false)
            }
        }
    }

    private fun open() {
        scenario = ActivityScenario.launch(MainActivity::class.java)
        waitFor("the newest item") { library.items.first().name in shown() }
    }

    @After
    fun tearDown() {
        if (::scenario.isInitialized) scenario.close()
        onPhone.forEach { runCatching { app.contentResolver.delete(it, null, null) } }
        if (permissionsAdopted) InstrumentationRegistry.getInstrumentation().uiAutomation.dropShellPermissionIdentity()
        app.credentialsStore.clearCredentials()
        app.allowCleartext(server, allowed = false)
        server.shutdown()
    }

    @Test
    fun a_month_opens_and_the_gallery_scrolls_both_ways_from_it() {
        open()
        val pagesBefore = library.pages.size
        val month = YearMonth.of(2024, 3)
        jumpTo(month)

        val first = library.items.indexOfFirst { library.monthOf(it) == "2024-03" }
        waitFor("the first item of the month at the top") { shown().firstOrNull() == library.items[first].name }
        compose.onNodeWithText("31 de março de 2024").fetchSemanticsNode()
        waitForQuiet()
        // The month is over a thousand items down: what lies between was never asked.
        // (Pages of 200 are the background sync's.)
        val asked = library.pages.drop(pagesBefore).filterNot { it.endsWith("/200") }
        assertTrue("asked $asked", asked.size <= 8)

        // Up, to newer items: nothing missing, and the place never jumps.
        var seen = first
        repeat(12) {
            compose.onNodeWithTag(GALLERY_GRID_TAG).performTouchInput { swipeDown(startY = centerY, endY = bottom - 10f, durationMillis = 300) }
            seen = assertContiguousFrom(seen, towardsNewer = true)
        }
        assertTrue("did not scroll up from $first: $seen", seen < first - 30)

        // Down again, past where the jump landed.
        repeat(25) {
            compose.onNodeWithTag(GALLERY_GRID_TAG).performTouchInput { swipeUp(startY = centerY, endY = top + 10f, durationMillis = 300) }
            seen = assertContiguousFrom(seen, towardsNewer = false)
        }
        assertTrue("did not scroll down past $first: $seen", seen > first + 30)

        // And back to the start.
        compose.onNodeWithTag(GALLERY_BACK_TO_NEWEST_TAG).performClick()
        waitFor("the newest item again") { shown().firstOrNull() == library.items.first().name }
        compose.waitForIdle()
        assertTrue(compose.onAllNodesWithContentDescription("Ir para uma data").fetchSemanticsNodes().isNotEmpty())
        assertEquals(0, nodes(GALLERY_BACK_TO_NEWEST_TAG))
    }

    @Test
    fun a_month_opens_within_the_kind_chosen() {
        open()
        compose.onNodeWithText("Vídeos").performClick()
        val videos = library.of("video")
        waitFor("only videos") { shown().firstOrNull() == videos.first().name }

        jumpTo(YearMonth.of(2024, 2), mediaType = "video")

        val first = videos.indexOfFirst { library.monthOf(it) == "2024-02" }
        waitFor("the month's first video") { shown().firstOrNull() == videos[first].name }
        assertTrue(shown().all { it.startsWith("VID_") })
        waitForQuiet()
        compose.onNodeWithTag(GALLERY_GRID_TAG).performTouchInput { swipeDown(startY = centerY, endY = bottom - 10f, durationMillis = 300) }
        waitFor("newer videos above") { shown().firstOrNull()?.let { name -> videos.indexOfFirst { it.name == name } < first } == true }
    }

    @Test
    fun the_place_is_kept_when_the_library_changes_and_after_the_viewer() {
        open()
        jumpTo(YearMonth.of(2024, 3))
        var first = library.items.indexOfFirst { library.monthOf(it) == "2024-03" }
        waitFor("the month") { shown().firstOrNull() == library.items[first].name }
        waitForQuiet()

        // With the day's heading at the top, the viewer and back, the library changed meanwhile.
        val before = positionOf(library.items[first].name)
        openViewerAndChange(library.items[first + 1].name) { library.items = library.items.drop(5) }
        assertEquals(before, positionOf(library.items[first - 5].name))
        first -= 5

        compose.onNodeWithTag(GALLERY_GRID_TAG).performTouchInput { swipeUp(startY = centerY, endY = top + 10f, durationMillis = 300) }
        waitForQuiet()
        val top = shown().first()

        // Uploads at the start and a deletion just above: positions and the server's indexes all move.
        val added = (1..30).map { SyntheticLibrary.Item(id = 5_001 + it, seconds = library.items.first().seconds + 60L * it) }.reversed()
        library.items = added + library.items.filterIndexed { position, _ -> position != first - 2 }
        LibraryChanges.changed()
        waitForQuiet()
        assertEquals(top, shown().first())

        // The viewer, opened there, shows that item; closing it returns to the same place.
        openViewerAndChange(shown().first { it.startsWith("IMG_") }) { library.items = library.items.drop(3) }
        assertEquals(top, shown().first())

        // Scrolling on finds the list whole, the new items included in the count.
        var seen = library.items.indexOfFirst { it.name == top }
        repeat(4) {
            compose.onNodeWithTag(GALLERY_GRID_TAG).performTouchInput { swipeDown(startY = centerY, endY = bottom - 10f, durationMillis = 300) }
            seen = assertContiguousFrom(seen, towardsNewer = true)
        }
    }

    @Test
    fun photos_only_on_the_phone_keep_their_place_around_the_month() {
        assumeTrue(Build.VERSION.SDK_INT >= 33)
        InstrumentationRegistry.getInstrumentation().uiAutomation.adoptShellPermissionIdentity(
            android.Manifest.permission.READ_MEDIA_IMAGES,
            android.Manifest.permission.READ_MEDIA_VIDEO,
            android.Manifest.permission.READ_MEDIA_VISUAL_USER_SELECTED,
        )
        permissionsAdopted = true
        val first = library.items.first { library.monthOf(it) == "2024-03" }
        // Newer than the month's first item on the server; between its second and third; of the next month.
        val newest = insertPhoto("PHONE_A.jpg", first.seconds + 1_800)
        insertPhoto("PHONE_B.jpg", first.seconds - SyntheticLibrary.SECONDS_APART - 1_800)
        insertPhoto("PHONE_C.jpg", first.seconds + 90_000)

        // The positions the jump counts by are those of the order it reads.
        val reader = DeviceGalleryReader(app)
        runBlocking {
            val all = reader.slice(0, 1_000, "all")
            assertEquals(first.seconds + 1_800.0, all.first { it.arquivo == "PHONE_A.jpg" }.fileMtime)
            assertEquals(all.map { it.deviceUri }, reader.page(1, 1_000, "all").records.map { it.deviceUri })
            for (record in all.filter { it.arquivo.startsWith("PHONE_") }) {
                assertEquals(all.count { it.fileMtime!! > record.fileMtime!! }, reader.countNewerThan(record.fileMtime!!, "all"))
                assertEquals(all.drop(1).take(5).map { it.deviceUri }, reader.slice(1, 5, "all").map { it.deviceUri })
            }
            assertEquals(0, reader.countNewerThan(0.0, "video"))
        }

        scenario = ActivityScenario.launch(MainActivity::class.java)
        waitFor("the gallery") { shown().isNotEmpty() }
        jumpTo(YearMonth.of(2024, 3))

        val second = library.items[library.items.indexOf(first) + 1]
        waitFor("the phone's photo first") {
            shown().take(4) == listOf("PHONE_A.jpg", first.name, second.name, "PHONE_B.jpg")
        }
        waitForQuiet()
        compose.onNodeWithTag(GALLERY_GRID_TAG).performTouchInput { swipeDown(startY = centerY, endY = bottom - 10f, durationMillis = 300) }
        waitFor("the photo of the next month above") { "PHONE_C.jpg" in shown() }

        // Deleted from the phone meanwhile: it leaves, and the rest stays where it was.
        val top = shown().first()
        app.contentResolver.delete(newest, null, null)
        waitFor("the deleted photo to leave") { "PHONE_A.jpg" !in shown() }
        waitForQuiet()
        assertEquals(top, shown().first())
    }

    private fun openViewerAndChange(name: String, change: () -> Unit) {
        compose.onNodeWithContentDescription(name, substring = true).performClick()
        waitFor("the viewer") { compose.onAllNodesWithText("Compartilhar").fetchSemanticsNodes().isNotEmpty() }
        change()
        LibraryChanges.changed()
        waitForQuiet()
        scenario.onActivity { it.onBackPressedDispatcher.onBackPressed() }
        waitFor("the gallery") { nodes(GALLERY_GRID_TAG) == 1 }
        waitForQuiet()
    }

    private fun positionOf(name: String) =
        compose.onNodeWithContentDescription(name, substring = true).fetchSemanticsNode().positionInRoot

    private fun jumpTo(month: YearMonth, mediaType: String = "all") {
        compose.onNodeWithContentDescription("Ir para uma data").performClick()
        waitFor("the calendar") { nodes(GALLERY_MONTHS_TAG) == 1 }
        // Opens on the current month's days: tap month -> pick target month -> pick its newest day.
        compose.onNodeWithTag(GALLERY_CALENDAR_MONTH_BUTTON_TAG).performClick()
        compose.onNodeWithTag("calendar-month-$month").performClick()
        val newestDay = library.of(mediaType).first { library.monthOf(it) == month.toString() }.let(library::dayOf)
        compose.onNodeWithTag("calendar-day-$newestDay").performClick()
        waitFor("the sheet to close") { nodes(GALLERY_MONTHS_TAG) == 0 }
    }

    /** The items on screen, in reading order; of the rows at its edges, those with more than half showing. */
    private fun shown(): List<String> = runCatching {
        val grid = compose.onNodeWithTag(GALLERY_GRID_TAG).fetchSemanticsNode().boundsInRoot
        compose.onAllNodes(
            hasContentDescription("IMG_", substring = true)
                .or(hasContentDescription("VID_", substring = true))
                .or(hasContentDescription("PHONE_", substring = true))
        ).fetchSemanticsNodes()
            // The grid keeps some cards that left the screen, with the place they had.
            .filter { it.layoutInfo.isPlaced }
            .filter { it.positionInRoot.y + it.size.height / 2 in grid.top..grid.bottom }
            .sortedWith(compareBy({ it.positionInRoot.y }, { it.positionInRoot.x }))
            .mapNotNull { node ->
                node.config.getOrNull(SemanticsProperties.ContentDescription)
                    ?.firstOrNull { it.startsWith("IMG_") || it.startsWith("VID_") || it.startsWith("PHONE_") }
            }
    }.getOrDefault(emptyList())

    /** The items on screen follow each other in the library and touch the part seen before; returns the first's position. */
    private fun assertContiguousFrom(seen: Int, towardsNewer: Boolean): Int {
        waitForQuiet()
        val names = shown()
        val start = library.items.indexOfFirst { it.name == names.first() }
        assertEquals(library.items.subList(start, start + names.size).map { it.name }, names)
        val distance = if (towardsNewer) seen - start else start - seen
        assertTrue("moved $distance items in one swipe, from $seen to $start", distance in 0..60)
        return start
    }

    private fun nodes(tag: String) = compose.onAllNodes(androidx.compose.ui.test.hasTestTag(tag)).fetchSemanticsNodes().size

    /** Until the grid has stopped and the server is no longer asked. */
    private fun waitForQuiet() {
        var before: Any? = null
        waitFor("a quiet grid") {
            Thread.sleep(250)
            val now = shown() to server.requestCount
            (now == before).also { before = now }
        }
    }

    private fun waitFor(what: String, condition: () -> Boolean) {
        try {
            compose.waitUntil(15_000, condition)
        } catch (error: androidx.compose.ui.test.ComposeTimeoutException) {
            throw AssertionError("Waited for $what; on screen: ${shown()}; pages: ${library.pages}", error)
        }
    }

    private fun insertPhoto(name: String, seconds: Long): Uri {
        val resolver = app.contentResolver
        val uri = resolver.insert(
            MediaStore.Images.Media.EXTERNAL_CONTENT_URI,
            ContentValues().apply {
                put(MediaStore.MediaColumns.DISPLAY_NAME, name)
                put(MediaStore.MediaColumns.MIME_TYPE, "image/jpeg")
                put(MediaStore.MediaColumns.RELATIVE_PATH, "${Environment.DIRECTORY_PICTURES}/IrisTest")
                put(MediaStore.MediaColumns.IS_PENDING, 1)
            },
        )!!
        onPhone += uri
        val bitmap = Bitmap.createBitmap(32, 32, Bitmap.Config.ARGB_8888)
        resolver.openOutputStream(uri)!!.use { bitmap.compress(Bitmap.CompressFormat.JPEG, 90, it) }
        // The media store reads the date from the file when the photo is published.
        resolver.openFileDescriptor(uri, "rw")!!.use { file ->
            ExifInterface(file.fileDescriptor).apply {
                val taken = Instant.ofEpochSecond(seconds).atZone(ZoneId.systemDefault())
                setAttribute(ExifInterface.TAG_DATETIME_ORIGINAL, taken.format(DateTimeFormatter.ofPattern("yyyy:MM:dd HH:mm:ss")))
                setAttribute(ExifInterface.TAG_OFFSET_TIME_ORIGINAL, taken.offset.id)
                saveAttributes()
            }
        }
        resolver.update(uri, ContentValues().apply { put(MediaStore.MediaColumns.IS_PENDING, 0) }, null, null)
        return uri
    }
}
