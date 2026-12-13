package com.iris.app.ui.components

import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.launch
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import org.junit.Assert.assertEquals
import org.junit.Test

@OptIn(ExperimentalCoroutinesApi::class)
class ImageTrafficTest {
    private val traffic = ImageTraffic()
    private val events = mutableListOf<String>()

    private fun loading(name: String, until: CompletableDeferred<Unit>): suspend () -> Unit = {
        events += "$name starts"
        until.await()
        events += "$name ends"
    }

    @Test
    fun `nothing is fetched ahead while the screen waits for an image`() = runTest {
        val shown = CompletableDeferred<Unit>()
        launch { traffic.forScreen("a", loading("screen", shown)) }
        runCurrent()
        launch { traffic.aheadOfScreen("b", loading("ahead", CompletableDeferred(Unit))) }
        runCurrent()
        assertEquals(listOf("screen starts"), events)

        shown.complete(Unit)
        runCurrent()
        assertEquals(listOf("screen starts", "screen ends", "ahead starts", "ahead ends"), events)
    }

    @Test
    fun `an image that comes on screen while it is fetched ahead waits for that download`() = runTest {
        val fetched = CompletableDeferred<Unit>()
        launch { traffic.aheadOfScreen("a", loading("ahead", fetched)) }
        runCurrent()
        launch { traffic.forScreen("a", loading("screen", CompletableDeferred(Unit))) }
        launch { traffic.forScreen("b", loading("other", CompletableDeferred(Unit))) }
        runCurrent()
        assertEquals(listOf("ahead starts", "other starts", "other ends"), events)

        fetched.complete(Unit)
        runCurrent()
        assertEquals(listOf("ahead ends", "screen starts", "screen ends"), events.drop(3))
    }

    @Test
    fun `when the fetch ahead is cancelled or fails, the screen's request goes on by itself`() = runTest {
        val ahead = launch { traffic.aheadOfScreen("a", loading("ahead", CompletableDeferred())) }
        launch { runCatching { traffic.aheadOfScreen<Unit>("b") { error("offline") } } }
        runCurrent()
        launch { traffic.forScreen("a", loading("a", CompletableDeferred(Unit))) }
        launch { traffic.forScreen("b", loading("b", CompletableDeferred(Unit))) }
        runCurrent()
        ahead.cancel()
        runCurrent()

        assertEquals(listOf("ahead starts", "b starts", "b ends", "a starts", "a ends"), events)
    }

    @Test
    fun `files of the phone never wait for each other`() = runTest {
        launch { traffic.forScreen(null, loading("first", CompletableDeferred())) }.let { first ->
            runCurrent()
            launch { traffic.forScreen(null, loading("second", CompletableDeferred(Unit))) }
            runCurrent()
            assertEquals(listOf("first starts", "second starts", "second ends"), events)
            first.cancel()
        }
    }
}
