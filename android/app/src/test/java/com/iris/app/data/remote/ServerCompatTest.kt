package com.iris.app.data.remote

import org.junit.Assert.assertEquals
import org.junit.Test

class ServerCompatTest {
    @Test
    fun `reads the protocol a server announces`() {
        assertEquals(2, ServerCompat.serverProtocol("iris/0.15.0; protocol=2; min-protocol=1"))
        assertEquals(7, ServerCompat.serverProtocol(" iris/1.0 ;protocol=7"))
    }

    @Test
    fun `a server from before the header is protocol 1`() {
        assertEquals(1, ServerCompat.serverProtocol("iris/0.14.1"))
        assertEquals(1, ServerCompat.serverProtocol("garbage"))
    }

    @Test
    fun `the app says what it is`() {
        assert(ServerCompat.clientHeader.matches(Regex("android/[0-9.]+(-[A-Za-z0-9.]+)?; protocol=${ServerCompat.PROTOCOL}")))
    }
}
