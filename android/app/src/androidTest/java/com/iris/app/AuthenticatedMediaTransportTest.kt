package com.iris.app

import android.net.Uri
import android.graphics.Bitmap
import android.graphics.Color
import androidx.media3.datasource.DataSpec
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import com.iris.app.data.remote.IrisApiClient
import com.iris.app.data.remote.IrisMediaDataSourceFactory
import com.iris.app.ui.components.ImagePrefetcher
import coil.decode.DataSource
import coil.request.ImageRequest
import coil.request.SuccessResult
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.delay
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okio.Buffer
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith

/**
 * Runs on an emulator. It proves Media3 uses the same authenticated client as
 * the JSON API, so private video playback cannot silently regress to 401.
 */
@RunWith(AndroidJUnit4::class)
class AuthenticatedMediaTransportTest {

    private lateinit var server: MockWebServer
    private lateinit var app: IrisApplication

    @Before
    fun setUp() {
        server = MockWebServer()
        server.start()
        app = InstrumentationRegistry.getInstrumentation().targetContext.applicationContext as IrisApplication
        // The app applies its saved server URL asynchronously at startup; set
        // ours only after that, or it can land later and point the client at
        // a stale port, which then (correctly) withholds the token.
        runBlocking { withTimeout(10_000) { app.isServerConfigurationReady.first { it } } }
        val serverUrl = server.url("/").toString()
        runBlocking {
            app.settingsRepository.updateServerUrl(serverUrl)
            withTimeout(10_000) {
                while (app.apiClient.baseUrl != IrisApiClient.normalizeBaseUrl(serverUrl)) delay(10)
            }
        }
        app.apiClient.updateBaseUrl(serverUrl)
        app.allowCleartext(server)
        app.credentialsStore.saveSession(
            deviceId = "instrumentation-device",
            accessToken = "video-token",
            refreshToken = "refresh-token",
            expiresInSeconds = 3600,
            username = "instrumentation",
            serverOrigin = IrisApiClient.getOrigin(serverUrl)
        )
    }

    @After
    fun tearDown() {
        app.credentialsStore.clearCredentials()
        app.allowCleartext(server, allowed = false)
        server.shutdown()
    }

    @Test
    fun media3_sends_bearer_token_for_private_video() {
        server.enqueue(MockResponse().setResponseCode(200).setBody("tiny-video-payload"))
        val dataSource = IrisMediaDataSourceFactory(app.apiClient.authenticatedOkHttpClient).createDataSource()
        val spec = DataSpec(Uri.parse(server.url("/media/private-video.mp4").toString()))

        dataSource.open(spec)
        val buffer = ByteArray(32)
        dataSource.read(buffer, 0, buffer.size)
        dataSource.close()

        assertEquals("Bearer video-token", server.takeRequest().getHeader("Authorization"))
    }

    @Test
    fun coil_sends_bearer_token_for_private_thumbnail() = runBlocking {
        server.enqueue(
            MockResponse()
                .setResponseCode(200)
                .setHeader("Content-Type", "image/png")
                .setBody(Buffer().write(tinyPng()))
        )
        val request = ImageRequest.Builder(app)
            .data(server.url("/thumbs/private-photo.png").toString())
            .build()

        val result = app.newImageLoader().execute(request)

        assertEquals(SuccessResult::class, result::class)
        assertEquals("Bearer video-token", server.takeRequest().getHeader("Authorization"))
    }

    /**
     * A cell scrolled into view while its thumbnail is being fetched ahead
     * draws that download; it does not ask for the image a second time (#77).
     */
    @Test
    fun image_fetched_ahead_is_downloaded_once() = runBlocking {
        server.enqueue(
            MockResponse()
                .setHeader("Content-Type", "image/png")
                .setBody(Buffer().write(tinyPng()))
                .setBodyDelay(500, java.util.concurrent.TimeUnit.MILLISECONDS)
        )
        val loader = app.newImageLoader()
        val url = server.url("/thumbs/ahead-${System.nanoTime()}.png").toString()

        ImagePrefetcher.coil(app, loader, atOnce = 1).update(listOf(url))
        server.takeRequest()
        val shown = withTimeout(10_000) { loader.execute(ImageRequest.Builder(app).data(url).build()) }

        assertEquals(SuccessResult::class, shown::class)
        assertEquals(DataSource.DISK, (shown as SuccessResult).dataSource)
        assertEquals(1, server.requestCount)
    }

    @OptIn(coil.annotation.ExperimentalCoilApi::class)
    @Test
    fun image_fetched_ahead_costs_disk_and_no_memory() = runBlocking {
        server.enqueue(MockResponse().setHeader("Content-Type", "image/png").setBody(Buffer().write(tinyPng())))
        val loader = app.newImageLoader()
        val url = server.url("/thumbs/ahead-${System.nanoTime()}.png").toString()

        ImagePrefetcher.coil(app, loader, atOnce = 1).update(listOf(url))

        withTimeout(10_000) {
            while (loader.diskCache!!.openSnapshot(url)?.use { true } != true) delay(20)
        }
        assertEquals(0, loader.memoryCache!!.size)
    }

    private fun tinyPng(): ByteArray {
        val bitmap = Bitmap.createBitmap(1, 1, Bitmap.Config.ARGB_8888)
        bitmap.eraseColor(Color.MAGENTA)
        return java.io.ByteArrayOutputStream().use { output ->
            bitmap.compress(Bitmap.CompressFormat.PNG, 100, output)
            output.toByteArray()
        }
    }
}
