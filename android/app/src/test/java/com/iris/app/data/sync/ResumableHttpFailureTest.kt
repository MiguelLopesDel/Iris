package com.iris.app.data.sync

import com.iris.app.data.sync.ResumableUploadTransfer.Companion.httpFailureAction
import com.iris.app.data.sync.ResumableUploadTransfer.Companion.requestFailureAction
import org.junit.Assert.assertEquals
import org.junit.Test

class ResumableHttpFailureTest {

    @Test
    fun `a passing server refusal sends the item again instead of failing it`() {
        for (code in listOf(408, 429, 500, 503)) {
            assertEquals("HTTP $code", HttpFailureAction.SEND_AGAIN, httpFailureAction(code, remoteUploadStarted = false))
        }
    }

    @Test
    fun `an upload the server forgot is reserved again`() {
        assertEquals(HttpFailureAction.RESERVE_AGAIN, httpFailureAction(404, remoteUploadStarted = true))
    }

    @Test
    fun `a full library keeps the item waiting for room`() {
        assertEquals(HttpFailureAction.SEND_AGAIN, httpFailureAction(413, remoteUploadStarted = false))
    }

    @Test
    fun `a refused request that says nothing about the photo does not fail it`() {
        for (code in listOf(403, 404, 405, 421, 426)) {
            assertEquals("HTTP $code", HttpFailureAction.SEND_AGAIN, requestFailureAction(code, remoteUploadStarted = false))
        }
        assertEquals(HttpFailureAction.RESERVE_AGAIN, requestFailureAction(404, remoteUploadStarted = true))
        assertEquals(HttpFailureAction.FAIL, requestFailureAction(400, remoteUploadStarted = false))
    }

    @Test
    fun `a refusal of the item itself stays final`() {
        assertEquals(HttpFailureAction.FAIL, httpFailureAction(413, remoteUploadStarted = true))
        assertEquals(HttpFailureAction.FAIL, httpFailureAction(404, remoteUploadStarted = false))
    }
}
