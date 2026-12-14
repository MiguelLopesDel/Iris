package com.iris.app

import android.content.ContentValues
import android.net.Uri
import android.provider.MediaStore
import android.graphics.Bitmap
import android.graphics.Color
import android.media.MediaScannerConnection
import android.os.Build
import android.os.Environment
import androidx.test.core.app.ActivityScenario
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import androidx.test.espresso.Espresso.onView
import androidx.test.espresso.assertion.ViewAssertions.matches
import androidx.test.espresso.matcher.ViewMatchers.isDisplayed
import androidx.test.espresso.matcher.ViewMatchers.withId
import androidx.compose.ui.graphics.asAndroidBitmap
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.captureToImage
import androidx.compose.ui.test.junit4.createEmptyComposeRule
import androidx.compose.ui.test.onAllNodesWithContentDescription
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onFirst
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.onRoot
import androidx.compose.ui.test.printToLog
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performImeAction
import androidx.compose.ui.test.performTextClearance
import androidx.compose.ui.test.performTextInput
import androidx.compose.ui.test.performTouchInput
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.swipeDown
import androidx.compose.ui.test.swipeLeft
import androidx.compose.ui.test.swipeUp
import com.iris.app.ui.screens.gallery.BACKUP_STATUS_TAG
import com.iris.app.ui.screens.gallery.GALLERY_GRID_TAG
import androidx.compose.ui.test.performScrollTo
import androidx.compose.ui.test.performScrollToIndex
import androidx.compose.ui.test.click
import androidx.compose.ui.test.hasSetTextAction
import com.iris.app.data.net.isActiveNetworkMetered
import com.iris.app.data.remote.IrisApiClient
import com.iris.app.data.local.DeviceGalleryReader
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import okio.Buffer
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.ClassRule
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.util.Base64
import java.util.concurrent.CountDownLatch
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference

/**
 * Emulator-only UI smoke coverage for the main app routes. The fixture server
 * returns synthetic records; this test never contacts a configured home server
 * or reads the device's personal media.
 */
@RunWith(AndroidJUnit4::class)
class InterfaceSmokeTest {

    @get:Rule
    val compose = createEmptyComposeRule()

    private lateinit var server: MockWebServer
    private lateinit var app: IrisApplication
    private var scenario: ActivityScenario<MainActivity>? = null
    private val unhandledPaths = CopyOnWriteArrayList<String>()
    private val requestedPaths = CopyOnWriteArrayList<String>()
    private val mediaAuthorizationHeaders = CopyOnWriteArrayList<String>()
    private lateinit var fixture: FixtureDispatcher
    private var localFixtureUri: Uri? = null
    private var shellMediaPermissionsAdopted = false

    @Before
    fun setUp() {
        server = MockWebServer()
        fixture = FixtureDispatcher(unhandledPaths, requestedPaths, mediaAuthorizationHeaders)
        server.dispatcher = fixture
        server.start()

        app = InstrumentationRegistry.getInstrumentation()
            .targetContext.applicationContext as IrisApplication
        runBlocking { withTimeout(10_000) { app.isServerConfigurationReady.first { it } } }

        val url = server.url("/").toString()
        runBlocking { app.settingsRepository.updateServerUrl(url) }
        app.apiClient.updateBaseUrl(url)
        app.allowCleartext(server)
        app.credentialsStore.saveSession(
            deviceId = "ui-fixture-device",
            accessToken = "ui-fixture-token",
            refreshToken = "ui-fixture-refresh",
            expiresInSeconds = 3600,
            username = "ui-teste",
            serverOrigin = IrisApiClient.getOrigin(url)
        )
        runBlocking {
            app.credentialsStore.accountIdentity.value?.let { accountKey ->
                app.settingsRepository.answerBackupSetupPrompt(accountKey, configureFolders = false)
            }
        }
        scenario = ActivityScenario.launch(MainActivity::class.java)
        waitForDescription("foto-teste.jpg")
    }

    @After
    fun tearDown() {
        scenario?.close()
        localFixtureUri?.let { runCatching { app.contentResolver.delete(it, null, null) } }
        if (shellMediaPermissionsAdopted) {
            InstrumentationRegistry.getInstrumentation().uiAutomation.dropShellPermissionIdentity()
            shellMediaPermissionsAdopted = false
        }
        if (::app.isInitialized) app.credentialsStore.clearCredentials()
        if (::app.isInitialized && ::server.isInitialized) app.allowCleartext(server, allowed = false)
        if (::server.isInitialized) server.shutdown()
    }

    @Test
    fun a_photo_taken_while_the_gallery_is_open_appears_without_refreshing() {
        fixture.emptyRecords = true
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            instrumentation.uiAutomation.adoptShellPermissionIdentity(
                android.Manifest.permission.READ_MEDIA_IMAGES,
                android.Manifest.permission.READ_MEDIA_VIDEO,
                android.Manifest.permission.READ_MEDIA_VISUAL_USER_SELECTED
            )
            shellMediaPermissionsAdopted = true
        } else {
            runShellCommand(instrumentation, "pm grant ${app.packageName} ${android.Manifest.permission.READ_EXTERNAL_STORAGE}")
            runShellCommand(instrumentation, "pm grant ${app.packageName} ${android.Manifest.permission.WRITE_EXTERNAL_STORAGE}")
        }
        // Let the gallery load what exists now, with media access in place.
        pullToRefresh()
        compose.waitForIdle()
        // A finished background sync also reloads the gallery; keep it out so
        // only the MediaStore observer can make the new photo appear.
        androidx.work.WorkManager.getInstance(app).cancelAllWork().result.get()
        Thread.sleep(1_500)
        val name = "live-${System.nanoTime()}.jpg"

        // Saved by "another app" while the gallery is on screen; nobody taps refresh.
        localFixtureUri = insertLocalPhoto(name)

        try {
            // The newest item sorts first, so it appears at the top of the grid.
            compose.waitUntil(10_000) {
                compose.onAllNodesWithContentDescription(name, substring = true)
                    .fetchSemanticsNodes().isNotEmpty()
            }
        } catch (error: androidx.compose.ui.test.ComposeTimeoutException) {
            compose.onRoot().printToLog("IrisGalleryLiveFailure")
            throw error
        }
    }

    @Test
    fun gallery_shows_device_media_when_server_library_is_empty() {
        fixture.emptyRecords = true
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            instrumentation.uiAutomation.adoptShellPermissionIdentity(
                android.Manifest.permission.READ_MEDIA_IMAGES,
                android.Manifest.permission.READ_MEDIA_VIDEO,
                android.Manifest.permission.READ_MEDIA_VISUAL_USER_SELECTED
            )
            shellMediaPermissionsAdopted = true
        } else {
            runShellCommand(instrumentation, "pm grant ${app.packageName} ${android.Manifest.permission.READ_EXTERNAL_STORAGE}")
            runShellCommand(instrumentation, "pm grant ${app.packageName} ${android.Manifest.permission.WRITE_EXTERNAL_STORAGE}")
            assertTrue(
                "Legacy storage permission was not granted on API ${Build.VERSION.SDK_INT}",
                androidx.core.content.ContextCompat.checkSelfPermission(
                    app,
                    android.Manifest.permission.READ_EXTERNAL_STORAGE
                ) == android.content.pm.PackageManager.PERMISSION_GRANTED
            )
        }
        localFixtureUri = insertLocalPhoto("local-only-fixture.jpg")
        val devicePage = runBlocking { DeviceGalleryReader(app).page(1, 24, "all") }
        assertTrue(
            "API ${Build.VERSION.SDK_INT} MediaStore reader did not return the inserted local image: $devicePage",
            devicePage.records.any { it.arquivo == "local-only-fixture.jpg" }
        )

        pullToRefresh()

        // A fresh Iris server can have no uploaded items. The phone's gallery
        // still needs to render its local media instead of an empty server list.
        val galleryGrid = compose.onNodeWithTag(GALLERY_GRID_TAG)
        // The generated photo has the newest capture date and therefore sorts
        // at the beginning. Prior attempts to page toward it with repeated
        // swipes could leave the lazy grid parked at the end.
        galleryGrid.performScrollToIndex(0)
        compose.waitForIdle()
        try {
            compose.waitUntil(15_000) {
                compose.onAllNodesWithContentDescription("local-only-fixture.jpg", substring = true)
                    .fetchSemanticsNodes().isNotEmpty()
            }
        } catch (error: androidx.compose.ui.test.ComposeTimeoutException) {
            compose.onRoot().printToLog("IrisGalleryLocalFailure")
            throw error
        }
        compose.waitUntil(10_000) {
            compose.onAllNodesWithContentDescription("local-only-fixture.jpg", substring = true)
                .fetchSemanticsNodes()
                .any { node ->
                    val descriptions = if (node.config.contains(SemanticsProperties.ContentDescription)) {
                        node.config[SemanticsProperties.ContentDescription]
                    } else {
                        emptyList()
                    }
                    "Prévia indisponível" !in descriptions && "Carregando prévia" !in descriptions
                }
        }
        // Device media remains available after logout; only the private server
        // collection is gated by account authentication.
        app.credentialsStore.clearCredentials()
        compose.waitUntil(10_000) {
            compose.onAllNodesWithContentDescription("Só neste aparelho", substring = true)
                .fetchSemanticsNodes().isNotEmpty() &&
                compose.onAllNodesWithText("Login Necessário", substring = true)
                    .fetchSemanticsNodes().isEmpty()
        }
        compose.onNodeWithContentDescription("local-only-fixture.jpg", substring = true).performClick()
        // The device viewer has the server viewer's bars; its title is the photo's date.
        waitForText("Informações")
        assertTrue("Opening device media must not request a server record", requestedPaths.none { it == "/api/records/-1" })
    }

    private fun runShellCommand(
        instrumentation: android.app.Instrumentation,
        command: String,
    ) {
        val descriptor = instrumentation.uiAutomation.executeShellCommand(command)
        FileInputStream(descriptor.fileDescriptor).use { it.readBytes() }
        descriptor.close()
    }

    @Test
    fun main_routes_and_media_detail_render_with_server_fixtures() {
        // Gallery and fast word / filename search.
        compose.onNodeWithText("Busca").performClick()
        waitForText("Buscar")
        compose.onNodeWithText("Descreva uma lembrança, cena ou texto…").performClick()
        compose.onNodeWithText("Descreva uma lembrança, cena ou texto…").performTextInput("praia")
        compose.onNode(hasSetTextAction()).performImeAction()
        waitForDescription("foto-teste.jpg")
        compose.onNodeWithText("Nome do arquivo").performClick()
        waitForDescription("foto-teste.jpg")

        // Collections, collection contents, and the people branch.
        compose.onNodeWithText("Álbuns").performClick()
        waitForText("Viagem de Teste")
        compose.onNodeWithText("Viagem de Teste").performClick()
        waitForDescription("foto-teste.jpg")
        compose.onNodeWithContentDescription("Voltar").performClick()
        waitForText("Viagem de Teste")
        compose.onNodeWithText("Pessoas").performClick()
        waitForText("Pessoa de Teste")
        compose.onNodeWithText("Pessoa de Teste").performClick()
        waitForDescription("foto-teste.jpg")
        compose.onNodeWithContentDescription("Voltar").performClick()
        scenario?.onActivity { it.onBackPressedDispatcher.onBackPressed() }
        waitForText("Viagem de Teste")

        // Shared space list (a tab of Álbuns), shared album/content, and member sheet.
        compose.onNodeWithText("Compartilhados").performClick()
        waitForText("Família de Teste")
        compose.onNodeWithText("Família de Teste").performClick()
        waitForText("Praia de Teste · 1")
        waitForDescription("foto-familia.jpg")
        compose.onNodeWithContentDescription("Membros").performClick()
        waitForText("Ana Teste")
        scenario?.onActivity { it.onBackPressedDispatcher.onBackPressed() }
        waitForText("Família de Teste")

        // Device sync and server settings: backup opens from the gallery's
        // status icon, settings from the backup screen.
        scenario?.onActivity { it.onBackPressedDispatcher.onBackPressed() }
        compose.onNodeWithText("Galeria").performClick()
        compose.onNodeWithTag(BACKUP_STATUS_TAG).performClick()
        waitForText("Backup")
        waitForText("ui-teste")
        compose.onNodeWithContentDescription("Configurações").performClick()
        waitForText("Configurações do Servidor")
        // Below the appearance choices, which open the screen.
        compose.waitUntil(15_000) {
            compose.onAllNodesWithText("Servidor Iris Conectado").fetchSemanticsNodes().isNotEmpty()
        }
        compose.onNodeWithText("Servidor Iris Conectado").performScrollTo().assertIsDisplayed()
        compose.onNodeWithContentDescription("Voltar").performClick()
        waitForText("ui-teste")
        compose.onNodeWithContentDescription("Voltar").performClick()

        // Open a media record: the viewer opens with its actions showing.
        waitForDescription("foto-teste.jpg")
        compose.onNodeWithContentDescription("foto-teste.jpg").performTouchInput { click() }
        waitForRequestPath("/api/records/0")
        waitForText("Compartilhar")
        waitForText("Lixeira")
        // Information opens from the menu (and from the title).
        compose.onNodeWithContentDescription("Mais opções").performClick()
        compose.onNodeWithText("Sobre").performClick()
        waitForText("Detalhes")
        scenario?.onActivity { it.onBackPressedDispatcher.onBackPressed() }

        assertTrue("No unexpected API paths: ${unhandledPaths.joinToString()}", unhandledPaths.isEmpty())
    }

    @Test
    fun new_account_gets_a_backup_choice_and_can_decline_without_enabling_it() {
        val url = server.url("/").toString()
        app.credentialsStore.saveSession(
            deviceId = "ui-onboarding-device",
            accessToken = "ui-onboarding-token",
            refreshToken = "ui-onboarding-refresh",
            expiresInSeconds = 3600,
            username = "ui-onboarding-${System.nanoTime()}",
            serverOrigin = IrisApiClient.getOrigin(url)
        )

        compose.onNodeWithTag(BACKUP_STATUS_TAG).performClick()
        waitForText("Quer configurar o backup automático?")
        compose.onNodeWithText("Agora não").performClick()
        compose.waitUntil(5_000) {
            compose.onAllNodesWithText("Quer configurar o backup automático?")
                .fetchSemanticsNodes().isEmpty()
        }
        compose.onNodeWithText("Backup automático contínuo").assertIsDisplayed()
    }

    @Test
    fun empty_and_error_states_render_and_retry() {
        fixture.emptyCollections = true
        fixture.personsStatusCode = 503
        fixture.emptySpaces = true

        compose.onNodeWithText("Álbuns").performClick()
        waitForText("Crie um álbum no Iris para reunir fotos e vídeos.")

        compose.onNodeWithText("Pessoas").performClick()
        waitForText("Erro ao carregar pessoas")
        fixture.personsStatusCode = 200
        compose.onNodeWithText("Tentar novamente").performClick()
        waitForText("Pessoa de Teste")
        scenario?.onActivity { it.onBackPressedDispatcher.onBackPressed() }
        waitForText("Crie um álbum no Iris para reunir fotos e vídeos.")

        compose.onNodeWithText("Compartilhados").performClick()
        waitForText("Nenhum grupo ainda")

        assertTrue("No unexpected API paths: ${unhandledPaths.joinToString()}", unhandledPaths.isEmpty())
    }

    @Test
    fun device_login_form_sends_credentials_and_establishes_session() {
        app.credentialsStore.clearCredentials()
        compose.onNodeWithTag(BACKUP_STATUS_TAG).performClick()
        waitForText("Conectar Dispositivo")

        compose.onNodeWithText("Nome de usuário").performTextInput("ui-teste")
        compose.onNodeWithText("Senha").performTextInput("senha-fixture-segura")
        compose.onNodeWithText("Entrar e Sincronizar").performClick()

        waitForText("Dispositivo Conectado")
        assertTrue("Login endpoint was not called", fixture.loginRequestBodies.isNotEmpty())
        val body = fixture.loginRequestBodies.last()
        assertTrue("Username missing from login form body: $body", body.contains("username=ui-teste"))
        // The phone names itself; nobody has to type it.
        val sentName = body.split('&').first { it.startsWith("device_name=") }.substringAfter('=')
        assertEquals(
            com.iris.app.data.local.DeviceName.of(app),
            java.net.URLDecoder.decode(sentName.replace("+", "%2B"), "UTF-8"),
        )
        assertTrue("Password missing from login form body", body.contains("password=senha-fixture-segura"))
        assertTrue("The successful login was not persisted", app.credentialsStore.hasValidCredentials())
        assertTrue("No unexpected API paths: ${unhandledPaths.joinToString()}", unhandledPaths.isEmpty())
    }

    @Test
    fun after_signing_in_from_the_gallery_the_gallery_tab_opens_the_gallery() {
        app.credentialsStore.clearCredentials()
        waitForText("Fazer Login")
        compose.onNodeWithText("Fazer Login").performClick()
        waitForText("Conectar Dispositivo")

        compose.onNodeWithText("Nome de usuário").performTextInput("ui-teste")
        compose.onNodeWithText("Senha").performTextInput("senha-fixture-segura")
        compose.onNodeWithText("Entrar e Sincronizar").performClick()
        waitForText("Dispositivo Conectado")

        // Sign-in opens from the gallery as its own screen, without the tab
        // bar; going back must land on the gallery, not on the sync screen.
        scenario?.onActivity { it.onBackPressedDispatcher.onBackPressed() }
        waitForDescription("foto-teste.jpg")
        assertTrue(
            "The Galeria tab kept showing the sync screen",
            compose.onAllNodesWithText("Dispositivo Conectado").fetchSemanticsNodes().isEmpty()
        )
    }

    @Test
    fun logout_hides_private_gallery_and_requires_login() {
        // The fixture is authenticated and the private photo is already on screen.
        waitForDescription("foto-teste.jpg")
        compose.waitUntil(10_000) {
            runBlocking { app.mediaCatalog.cachedCount() > 0 }
        }

        val healthRequestsBeforeLogout = requestedPaths.count { it == "/healthz" }
        app.credentialsStore.clearCredentials()
        compose.waitUntil(10_000) {
            requestedPaths.count { it == "/healthz" } > healthRequestsBeforeLogout
        }

        waitForText("Login Necessário")
        compose.waitUntil(5_000) {
            compose.onAllNodesWithContentDescription("foto-teste.jpg")
                .fetchSemanticsNodes().isEmpty() &&
                runBlocking { app.mediaCatalog.cachedCount() == 0 }
        }

        // A cold launch without credentials must not rehydrate the previous account's mirror.
        scenario?.close()
        scenario = ActivityScenario.launch(MainActivity::class.java)
        waitForText("Login Necessário")
        assertTrue(
            "Private photo remained visible after logout",
            compose.onAllNodesWithContentDescription("foto-teste.jpg").fetchSemanticsNodes().isEmpty()
        )
    }

    @Test
    fun logout_while_media_viewer_is_open_returns_to_login_gate() {
        compose.onNodeWithContentDescription("foto-teste.jpg").performTouchInput { click() }
        waitForRequestPath("/api/records/0")
        waitForText("Compartilhar")

        app.credentialsStore.clearCredentials()

        waitForText("Login Necessário")
        compose.waitUntil(10_000) {
            compose.onAllNodesWithText("Compartilhar").fetchSemanticsNodes().isEmpty() &&
                compose.onAllNodesWithContentDescription("foto-teste.jpg").fetchSemanticsNodes().isEmpty() &&
                runBlocking { app.mediaCatalog.cachedCount() == 0 }
        }
        assertTrue(
            "The authenticated media viewer remained visible after logout",
            compose.onAllNodesWithText("Compartilhar").fetchSemanticsNodes().isEmpty()
        )
    }

    @Test
    fun logout_clears_a_saved_private_tab_before_it_can_be_reopened() {
        compose.onNodeWithText("Álbuns").performClick()
        waitForText("Viagem de Teste")

        app.credentialsStore.clearCredentials()

        waitForText("Login Necessário")
        compose.onNodeWithText("Álbuns").performClick()
        compose.waitUntil(5_000) {
            compose.onAllNodesWithText("Viagem de Teste").fetchSemanticsNodes().isEmpty()
        }
        assertTrue(
            "A saved private tab restored a collection from the previous session",
            compose.onAllNodesWithText("Viagem de Teste").fetchSemanticsNodes().isEmpty()
        )
    }

    @Test
    fun rename_photo_and_open_authenticated_video_player() {
        compose.onNodeWithContentDescription("foto-teste.jpg").performTouchInput { click() }
        waitForRequestPath("/api/records/0")
        // Renaming is rare, so it sits in the ⋮ menu.
        waitForDescription("Mais opções")
        compose.onNodeWithContentDescription("Mais opções").performClick()
        waitForText("Renomear")
        compose.onNodeWithText("Renomear").performClick()
        waitForText("A extensão é mantida pelo servidor.")
        compose.onNodeWithText("Nome").performTextClearance()
        compose.onNodeWithText("Nome").performTextInput("foto-renomeada")

        val renameActions = compose.onAllNodesWithText("Renomear", substring = false)
        compose.waitUntil(5_000) { renameActions.fetchSemanticsNodes().size >= 2 }
        renameActions.get(renameActions.fetchSemanticsNodes().lastIndex).performClick()
        compose.waitUntil(10_000) { fixture.renameRequestBodies.isNotEmpty() }
        assertTrue(
            "Rename used the wrong filename: ${fixture.renameRequestBodies.last()}",
            fixture.renameRequestBodies.last().contains("name=foto-renomeada")
        )
        // This fixture has no capture date, so the viewer's title is its file name.
        waitForText("foto-renomeada.jpg")

        compose.onNodeWithContentDescription("Voltar").performClick()
        waitForDescription("video-teste.mp4")
        compose.onNodeWithContentDescription("video-teste.mp4").performTouchInput { click() }
        waitForRequestPath("/api/records/1")
        // A video shows its still and a play button; the player starts when pressed.
        waitForDescription("Reproduzir vídeo")
        compose.onNodeWithContentDescription("Reproduzir vídeo").performClick()
        waitForRequestPath("/media/library/video-teste.mp4")
        onView(withId(androidx.media3.ui.R.id.exo_content_frame))
            .check(matches(isDisplayed()))
        assertTrue(
            "Video request did not carry the authenticated session: ${mediaAuthorizationHeaders.joinToString()}",
            mediaAuthorizationHeaders.any { it == "Bearer ui-fixture-token" }
        )

        assertTrue("No unexpected API paths: ${unhandledPaths.joinToString()}", unhandledPaths.isEmpty())
    }

    /**
     * The grid fetches the thumbnails of the next screen and the viewer the
     * page after those it builds, from lists that carry no path; each image is
     * asked of the server once, also when it comes on screen meanwhile (#77).
     */
    @Test
    fun next_images_are_fetched_ahead_each_one_once() {
        fixture.lightRecords = 90
        pullToRefresh()
        waitForDescription("IMG_0000.jpg")

        fun asked(prefix: String) = requestedPaths.filter { it.startsWith(prefix) }
        fun settled(prefix: String): List<String> {
            var before = -1
            compose.waitUntil(15_000) {
                val now = asked(prefix).size
                (now > 0 && now == before).also { before = now; Thread.sleep(700) }
            }
            return asked(prefix)
        }

        val shown = compose.onAllNodesWithContentDescription("IMG_", substring = true).fetchSemanticsNodes().size
        val thumbnails = settled("/thumbs/")
        assertTrue("$shown shown, ${thumbnails.size} asked", thumbnails.size > shown)
        assertTrue("$shown shown, ${thumbnails.size} asked", thumbnails.size <= shown * 2 + 6)
        compose.onNodeWithTag(GALLERY_GRID_TAG).performTouchInput { swipeUp() }
        compose.waitForIdle()
        assertEquals("each thumbnail once", emptyList<String>(), repeated(settled("/thumbs/")))

        // The viewer, opened on one in the middle of the grid, then a swipe on.
        compose.onNodeWithTag(GALLERY_GRID_TAG).performScrollToIndex(31)
        waitForDescription("IMG_0030.jpg")
        compose.onNodeWithContentDescription("IMG_0030.jpg").performClick()
        waitForText("Compartilhar")
        // Two away only where data is free; the neighbours are the pager's own.
        val metered = isActiveNetworkMetered(app)
        fun originals(range: IntRange) = range.map { "/media/library/IMG_%04d.jpg".format(it) }
        waitForRequestPath(originals(31..31).single())
        assertEquals(if (metered) originals(29..31) else originals(28..32), settled("/media/library/IMG_").sorted())

        compose.onRoot().performTouchInput { swipeLeft() }
        waitForRequestPath(originals(32..32).single())
        if (!metered) waitForRequestPath(originals(33..33).single())
        assertEquals(if (metered) originals(29..32) else originals(28..33), settled("/media/library/IMG_").sorted())
    }

    /**
     * Opening a photo shows the thumbnail the grid drew, before the server has
     * answered anything, and it gives way to the original with nothing dark in
     * between. It is not downloaded again for that.
     */
    @Test
    fun the_viewer_opens_on_the_thumbnail_until_the_original_is_there() {
        // Same shape as the original, whose right half is transparent.
        fixture.thumbnailPng = halves(300, 200, Color.RED, Color.RED)
        fixture.originalPng = halves(900, 600, Color.GREEN, Color.TRANSPARENT)
        val details = CountDownLatch(1)
        val originals = CountDownLatch(1)
        fixture.detailsGate = details
        fixture.originalsGate = originals
        fixture.lightRecords = 12
        try {
            pullToRefresh()
            waitForDescription("IMG_0005.jpg")
            compose.waitUntil(15_000) { requestsTo("/thumbs/") >= 12 }
            Thread.sleep(700)
            val thumbnails = requestsTo("/thumbs/")

            compose.onNodeWithContentDescription("IMG_0005.jpg").performClick()
            // Nothing but the grid's thumbnail is there to draw.
            compose.waitUntil(15_000) { viewerColors() == Color.RED to Color.RED }
            assertEquals("the originals are not known yet", emptyList<String>(), requestedPaths.filter { it.startsWith("/media/library/IMG_") })

            details.countDown()
            waitForRequestPath("/media/library/IMG_0005.jpg")
            assertEquals(Color.RED to Color.RED, viewerColors())

            originals.countDown()
            val seen = LinkedHashSet<Int>()
            compose.waitUntil(15_000) { viewerColors().first.also(seen::add) == Color.GREEN }
            assertTrue("nothing in between: ${seen.map(Integer::toHexString)}", (seen - setOf(Color.RED, Color.GREEN)).isEmpty())
            compose.waitForIdle()
            // Through the transparent half the viewer's background shows, not the thumbnail.
            assertEquals(Color.GREEN to Color.BLACK, viewerColors())
            assertEquals("no thumbnail asked again", thumbnails, requestsTo("/thumbs/"))
        } finally {
            details.countDown()
            originals.countDown()
        }
    }

    private fun requestsTo(prefix: String) = requestedPaths.count { it.startsWith(prefix) }

    /** What is drawn left and right of the middle of the screen. */
    private fun viewerColors(): Pair<Int, Int> {
        val screen = compose.onRoot().captureToImage().asAndroidBitmap()
        fun at(x: Int) = screen.getPixel(x, screen.height / 2)
        return at(screen.width / 4) to at(screen.width * 3 / 4)
    }

    private fun halves(width: Int, height: Int, left: Int, right: Int): ByteArray {
        val bitmap = Bitmap.createBitmap(width, height, Bitmap.Config.ARGB_8888)
        for (x in 0 until width) for (y in 0 until height) bitmap.setPixel(x, y, if (x < width / 2) left else right)
        return java.io.ByteArrayOutputStream().also { bitmap.compress(Bitmap.CompressFormat.PNG, 100, it) }.toByteArray()
    }

    private fun repeated(paths: List<String>) = paths.groupingBy { it }.eachCount().filterValues { it > 1 }.keys.toList()

    private fun waitForText(text: String, timeoutMillis: Long = 15_000) {
        compose.waitUntil(timeoutMillis) {
            compose.onAllNodesWithText(text, substring = true).fetchSemanticsNodes().isNotEmpty()
        }
        // A screen may show the same word twice (a title and a status line).
        compose.onAllNodesWithText(text, substring = true).onFirst().assertIsDisplayed()
    }

    private fun waitForDescription(description: String, timeoutMillis: Long = 15_000) {
        try {
            compose.waitUntil(timeoutMillis) {
                runCatching {
                    compose.onNodeWithContentDescription(description).fetchSemanticsNode()
                }.isSuccess
            }
        } catch (error: androidx.compose.ui.test.ComposeTimeoutException) {
            compose.onRoot().printToLog("IrisGalleryTest")
            throw AssertionError(
                "Timed out waiting for '$description'; API paths=${requestedPaths.joinToString()}; " +
                    "unhandled=${unhandledPaths.joinToString()}",
                error
            )
        }
        compose.onNodeWithContentDescription(description).assertIsDisplayed()
    }

    private fun waitForRequestPath(path: String, timeoutMillis: Long = 15_000) {
        compose.waitUntil(timeoutMillis) { requestedPaths.contains(path) }
    }

    private class FixtureDispatcher(
        private val unhandledPaths: MutableList<String>,
        private val requestedPaths: MutableList<String>,
        private val mediaAuthorizationHeaders: MutableList<String>
    ) : Dispatcher() {
        @Volatile
        var emptyCollections = false

        @Volatile
        var personsStatusCode = 200

        @Volatile
        var emptySpaces = false

        @Volatile
        var emptyRecords = false

        /** How many photos the gallery has instead of the usual two, listed as light lists are. */
        @Volatile
        var lightRecords = 0

        /** What the light list's thumbnails and originals draw; a tiny empty image when not set. */
        @Volatile
        var thumbnailPng: ByteArray? = null

        @Volatile
        var originalPng: ByteArray? = null

        /** Hold back the items' details and their originals until counted down. */
        @Volatile
        var detailsGate: CountDownLatch? = null

        @Volatile
        var originalsGate: CountDownLatch? = null

        private val png: ByteArray by lazy {
            val bitmap = Bitmap.createBitmap(8, 8, Bitmap.Config.ARGB_8888)
            java.io.ByteArrayOutputStream().also { bitmap.compress(Bitmap.CompressFormat.PNG, 100, it) }.toByteArray()
        }

        private fun lightRecord(index: Int, path: String = "null") =
            """{"index":$index,"db_id":${1000 + index},"arquivo":"${"IMG_%04d.jpg".format(index)}","resolved_path":$path,"file_size":1000,"media_type":"image","thumbnail_url":"/thumbs/$index/key.jpg","persons":[]}"""

        private fun lightAnswer(path: String): MockResponse? {
            if (path.startsWith("/thumbs/") || path.startsWith("/media/")) {
                val original = path.startsWith("/media/")
                if (original) originalsGate?.await(30, TimeUnit.SECONDS)
                val body = (if (original) originalPng else thumbnailPng) ?: png
                return MockResponse().setHeader("Content-Type", "image/png").setBody(Buffer().write(body))
                    .setHeadersDelay(50, TimeUnit.MILLISECONDS)
            }
            val detail = Regex("/api/records/(\\d+)").matchEntire(path)?.groupValues?.get(1)?.toInt()
            if (detail != null) detailsGate?.await(30, TimeUnit.SECONDS)
            val json = when {
                path == "/api/records" ->
                    """{"page":1,"per_page":$lightRecords,"total":$lightRecords,"total_pages":1,"missing_count":null,"records":[${(0 until lightRecords).joinToString { lightRecord(it) }}]}"""
                detail != null -> lightRecord(detail, path = "\"library/${"IMG_%04d.jpg".format(detail)}\"")
                else -> return null
            }
            return MockResponse().setHeader("Content-Type", "application/json; charset=utf-8").setBody(json)
        }

        @Volatile
        private var photoFilename = "foto-teste.jpg"

        val loginRequestBodies = CopyOnWriteArrayList<String>()
        val renameRequestBodies = CopyOnWriteArrayList<String>()

        override fun dispatch(request: RecordedRequest): MockResponse {
            val path = request.requestUrl?.encodedPath.orEmpty()
            requestedPaths += path
            if (lightRecords > 0) lightAnswer(path)?.let { return it }
            if (path.startsWith("/media/")) {
                mediaAuthorizationHeaders += request.getHeader("Authorization").orEmpty()
                return MockResponse()
                    .setResponseCode(200)
                    .setHeader("Content-Type", if (path.endsWith(".mp4")) "video/mp4" else "image/jpeg")
                    .setHeader("Accept-Ranges", "bytes")
                    .setBody(Buffer().write(videoFixtureBytes))
            }

            var status = 200
            val json = when {
                path == "/healthz" -> """{"status":"ok","mode":"multiuser"}"""
                path == "/api/info" -> """{"total_records":2,"model_name":"fixture","multiuser":true,"faiss_index_exists":true}"""
                path == "/api/sync/changes" -> """{"changes":[],"next_cursor":0,"has_more":false}"""
                request.method == "POST" && path == "/api/auth/devices/login" -> {
                    loginRequestBodies += request.body.readUtf8()
                    """{"user":{"id":1,"username":"ui-teste","display_name":"Usuário de Teste"},"access_token":"login-fixture-token","refresh_token":"login-fixture-refresh","device_id":"login-fixture-device","expires_in":3600}"""
                }
                request.method == "POST" && path == "/api/records/0/rename" -> {
                    val body = request.body.readUtf8()
                    renameRequestBodies += body
                    photoFilename = body.substringAfter("name=", "foto-renomeada") + ".jpg"
                    """{"name":"$photoFilename"}"""
                }
                path == "/api/records" -> if (emptyRecords) {
                    """{"page":1,"per_page":24,"total":0,"total_pages":1,"records":[]}"""
                } else if (request.requestUrl?.queryParameter("collection_ids") == "1") {
                    """{"page":1,"per_page":24,"total":1,"total_pages":1,"records":[$photoRecord]}"""
                } else {
                    recordsResponse
                }
                path == "/api/records/on-this-day" -> """{"date":"2026-09-23","years":[]}"""
                path == "/api/records/timeline" -> """{"total":2,"buckets":[{"month":"2026-09","count":2,"offset":0}]}"""
                path == "/api/records/0" -> photoRecord
                path == "/api/records/1" -> videoRecord
                path == "/api/records/0/metadata" -> """{"index":0,"exists":true,"curated":{},"full":{}}"""
                path == "/api/records/1/metadata" -> """{"index":1,"exists":true,"curated":{},"full":{}}"""
                path == "/api/collections" -> if (emptyCollections) {
                    """{"collections":[]}"""
                } else {
                    """{"collections":[{"id":1,"name":"Viagem de Teste","count":1}]}"""
                }
                path == "/api/albums/smart" -> """{"albums":[{"key":"all","count":2,"cover_url":""},{"key":"videos","count":1,"cover_url":""},{"key":"favorites","count":0,"cover_url":""}]}"""
                path == "/api/concepts" -> """{"concepts":[]}"""
                path == "/api/persons" -> {
                    status = personsStatusCode
                    if (status == 200) {
                        """{"persons":[{"id":1,"name":"Pessoa de Teste","media_count":1}]}"""
                    } else {
                        """{"detail":"fixture temporarily unavailable"}"""
                    }
                }
                path == "/api/persons/1/media" -> """{"person_id":1,"person_name":"Pessoa de Teste","total":1,"results":[$photoRecord]}"""
                path == "/api/spaces" -> if (emptySpaces) {
                    """{"spaces":[]}"""
                } else {
                    """{"spaces":[{"id":1,"name":"Família de Teste","role":"viewer"}]}"""
                }
                path == "/api/spaces/1" -> """{"space":{"id":1,"name":"Família de Teste","role":"viewer"}}"""
                path == "/api/spaces/1/albums" -> """{"albums":[{"id":1,"name":"Praia de Teste","count":1,"cover_url":null}]}"""
                path == "/api/spaces/1/items" || path == "/api/spaces/1/albums/1/items" -> spaceItems
                path == "/api/spaces/1/members" -> """{"members":[{"user_id":1,"username":"ana","display_name":"Ana Teste","role":"manager","is_you":false}]}"""
                path == "/api/spaces/1/search" -> """{"items":[{"id":1,"name":"foto-familia.jpg","media_type":"image","added_by_username":"ana","added_at":"2026-09-23T00:00:00Z","can_remove":false}],"next_before":null,"semantic":false}"""
                path == "/api/search" || path == "/api/search/words" || path == "/api/search/meaning" ||
                    path == "/api/search/filename" || path == "/api/search/random" ||
                    path.startsWith("/api/search/similar/") -> searchResponse
                else -> {
                    status = 404
                    unhandledPaths += "${request.method} $path"
                    """{"detail":"Unhandled fixture path: $path"}"""
                }
            }
            return MockResponse()
                .setResponseCode(status)
                .setHeader("Content-Type", "application/json; charset=utf-8")
                .setBody(json)
        }

        private val photoRecord: String
            get() = """{"index":0,"db_id":101,"arquivo":"$photoFilename","media_type":"image","persons":[{"id":1,"name":"Pessoa de Teste"}],"tags":"praia, teste"}"""
        private val videoRecord = """{"index":1,"db_id":102,"arquivo":"video-teste.mp4","resolved_path":"library/video-teste.mp4","media_type":"video"}"""
        private val recordsResponse = """{"page":1,"per_page":24,"total":2,"total_pages":1,"records":[$photoRecord,$videoRecord]}"""
        private val searchResponse = """{"query":"praia","total":1,"results":[$photoRecord]}"""
        private val spaceItems = """{"items":[{"id":1,"name":"foto-familia.jpg","media_type":"image","added_by_username":"ana","added_at":"2026-09-23T00:00:00Z","can_remove":false,"thumbnail_url":null,"original_url":null}],"next_before":null}"""
    }

    companion object {
        @get:ClassRule
        @JvmStatic
        val portugueseUi = PortugueseUiRule()

        // Small generated clip: keeps video preview/playback transport hermetic.
        private val videoFixtureBytes: ByteArray by lazy {
            Base64.getMimeDecoder().decode(
                """
                AAAAIGZ0eXBpc29tAAACAGlzb21pc282aXNvMm1wNDEAAAMsbW9vdgAAAGxtdmhkAAAAAAAAAAAAAAAAAAAD6AAAAAAAAQAAAQAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAgAAAi90cmFrAAAAXHRraGQAAAADAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAABAAAAAAEAAAABAAAAAAAHLbWRpYQAAACBtZGhkAAAAAAAAAAAAAAAAAAAoAAAAAABVxAAAAAAALWhkbHIAAAAAAAAAAHZpZGUAAAAAAAAAAAAAAABWaWRlb0hhbmRsZXIAAAABdm1pbmYAAAAUdm1oZAAAAAEAAAAAAAAAAAAAACRkaW5mAAAAHGRyZWYAAAAAAAAAAQAAAAx1cmwgAAAAAQAAATZzdGJsAAAA6nN0c2QAAAAAAAAAAQAAANptcDR2AAAAAAAAAAEAAAAAAAAAAAAAAAAAAAAAAEAAQABIAAAASAAAAAAAAAABE0xhdmM2MS4xOS4xMDEgbXBlZzQAAAAAAAAAAAAAAAAAGP//AAAAYGVzZHMAAAAAA4CAgE8AAQAEgICAQSARAAAAAAMNQAADDUAFgICALwAAAbABAAABtYkTAAABAAAAASAAxI2IAFUCBAgUQwAAAbJMYXZjNjEuMTkuMTAxBoCAgAECAAAAEHBhc3AAAAABAAAAAQAAABRidHJ0AAAAAAADDUAAAw1AAAAAEHN0dHMAAAAAAAAAAAAAABBzdHNjAAAAAAAAAAAAAAAUc3RzegAAAAAAAAAAAAAAAAAAABBzdGNvAAAAAAAAAAAAAAAobXZleAAAACB0cmV4AAAAAAAAAAEAAAABAAAAAAAAAAAAAAAAAAAAYXVkdGEAAABZbWV0YQAAAAAAAAAhaGRscgAAAAAAAAAAbWRpcmFwcGwAAAAAAAAAAAAAAAAsaWxzdAAAACSpdG9vAAAAHGRhdGEAAAABAAAAAExhdmY2MS43LjEwMwAAAHxtb29mAAAAEG1maGQAAAAAAAAAAQAAAGR0cmFmAAAAJHRmaGQAAAA5AAAAAQAAAAAAAANMAAAEAAAAAFIBAQAAAAAAFHRmZHQBAAAAAAAAAAAAAAAAAAAkdHJ1bgAAAgUAAAADAAAAhAIAAAAAAABSAAAAVwAAAFcAAAEIbWRhdAAAAbMAEAcAAAG2EMIjFDbCEDajbb+Ntv422/cAAKIRihthCBtRtt/G238bbfsAAMIRihthCBtRtt/G238bbfsAAOIRihthCBtRtt/G238bbfsAAAG2UeEEMYobYQgbQY22/DG234Y22/cAAKIBjFDbCEDaDG234Y22/DG2378AAMIBjFDbCEDaDG234Y22/DG2378AAOIBjFDbCEDaDG234Y22/DG2378AAAG2UsEEMYobYQgbQY22/DG234Y22/cAAKIBjFDbCEDaDG234Y22/DG2378AAMIBjFDbCEDaDG234Y22/DG2378AAOIBjFDbCEDaDG234Y22/DG2378AAABDbWZyYQAAACt0ZnJhAQAAAAAAAAEAAAAAAAAAAQAAAAAAAAAAAAAAAAAAA0wBAQEAAAAQbWZybwAAAAAAAABD
                """.trimIndent()
            )
        }
    }

    @Suppress("DEPRECATION")
    private fun insertLocalPhoto(filename: String): Uri {
        val bitmap = Bitmap.createBitmap(2, 2, Bitmap.Config.ARGB_8888)
        if (Build.VERSION.SDK_INT < 29) {
            return try {
                val directory = File(
                    Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_PICTURES),
                    "IrisTest"
                )
                check(directory.isDirectory || directory.mkdirs())
                val image = File(directory, filename)
                FileOutputStream(image).use { output ->
                    check(bitmap.compress(Bitmap.CompressFormat.JPEG, 90, output))
                }
                val scannedUri = AtomicReference<Uri?>()
                val scanCompleted = CountDownLatch(1)
                MediaScannerConnection.scanFile(
                    app,
                    arrayOf(image.absolutePath),
                    arrayOf("image/jpeg")
                ) { _, uri ->
                    scannedUri.set(uri)
                    scanCompleted.countDown()
                }
                check(scanCompleted.await(10, TimeUnit.SECONDS)) { "Media scanner did not finish indexing $filename" }
                requireNotNull(scannedUri.get()) { "Media scanner did not return a URI for $filename" }
            } finally {
                bitmap.recycle()
            }
        }

        val values = ContentValues().apply {
            put(MediaStore.MediaColumns.DISPLAY_NAME, filename)
            put(MediaStore.MediaColumns.MIME_TYPE, "image/jpeg")
            put(MediaStore.Images.Media.DATE_TAKEN, System.currentTimeMillis())
            put(MediaStore.MediaColumns.RELATIVE_PATH, "${Environment.DIRECTORY_PICTURES}/IrisTest")
            put(MediaStore.MediaColumns.IS_PENDING, 1)
        }
        val uri = requireNotNull(app.contentResolver.insert(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, values))
        try {
            requireNotNull(app.contentResolver.openOutputStream(uri)).use { output ->
                check(bitmap.compress(Bitmap.CompressFormat.JPEG, 90, output))
            }
        } finally {
            bitmap.recycle()
        }
        if (Build.VERSION.SDK_INT >= 29) {
            app.contentResolver.update(uri, ContentValues().apply {
                put(MediaStore.MediaColumns.IS_PENDING, 0)
            }, null, null)
        }
        return uri
    }

    /** The gallery reloads by pulling it down; it has no refresh button. */
    private fun pullToRefresh() {
        compose.onNodeWithTag(GALLERY_GRID_TAG).performTouchInput { swipeDown() }
        compose.waitForIdle()
    }
}
