package com.iris.app.data.remote

import com.iris.app.data.local.DeviceAuthStore
import com.iris.app.data.remote.security.ConnectionSecurity
import com.iris.app.data.remote.security.InMemoryServerSecurityStore
import com.iris.app.data.remote.security.ServerOrigin
import com.iris.app.data.remote.security.ServerSecurity
import okhttp3.Request
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import java.util.concurrent.TimeUnit

/** The local network address carries requests only while it proves to be the paired server (#48). */
class LocalRouteTest {
    @Before
    fun readTextsFromResources() = com.iris.app.ui.text.TestStrings.install()

    @After
    fun restoreResolver() = com.iris.app.ui.text.TestStrings.uninstall()

    private val main = MockWebServer()
    private val local = MockWebServer()

    @Before
    fun start() {
        main.start()
        local.start()
    }

    @After
    fun stop() {
        main.shutdown()
        runCatching { local.shutdown() }
    }

    private fun health(instanceId: String) = MockResponse()
        .setHeader("Content-Type", "application/json")
        .setBody("""{"status":"ok","mode":"multiuser","instance_id":"$instanceId"}""")

    private fun client(
        credentials: DeviceAuthStore = Credentials(),
        security: ConnectionSecurity = ConnectionSecurity.Unrestricted,
    ) = IrisApiClient(main.url("/").toString(), credentials, connectionSecurity = security).apply {
        setLocalAddress(local.url("/").toString())
    }

    private fun IrisApiClient.get(path: String): Int =
        authenticatedOkHttpClient.newCall(Request.Builder().url(main.url(path)).build()).execute().use { it.code }

    @Test
    fun requests_stay_on_the_main_address_until_the_local_one_is_checked() {
        val client = client()
        main.enqueue(MockResponse().setBody("thumb"))

        assertEquals(200, client.get("/thumbs/1.jpg"))

        assertEquals("/thumbs/1.jpg", main.takeRequest().path)
        assertEquals(0, local.requestCount)
    }

    @Test
    fun the_same_server_at_the_local_address_carries_requests_and_their_token() {
        val client = client()
        local.enqueue(health("instance-1"))
        local.enqueue(MockResponse().setBody("thumb"))

        assertTrue(client.checkLocalRoute())
        assertEquals(200, client.get("/thumbs/1.jpg"))

        assertEquals("/healthz", local.takeRequest().path)
        val routed = local.takeRequest()
        assertEquals("/thumbs/1.jpg", routed.path)
        assertEquals("Bearer access-token", routed.getHeader("Authorization"))
        assertEquals(0, main.requestCount)
    }

    @Test
    fun another_server_at_the_local_address_never_gets_the_token() {
        val client = client()
        local.enqueue(health("someone-else"))
        main.enqueue(MockResponse().setBody("thumb"))

        assertFalse(client.checkLocalRoute())
        assertEquals(200, client.get("/thumbs/1.jpg"))

        val probe = local.takeRequest()
        assertEquals("/healthz", probe.path)
        assertNull(probe.getHeader("Authorization"))
        assertEquals(1, local.requestCount)
        assertEquals("Bearer access-token", main.takeRequest().getHeader("Authorization"))
    }

    @Test
    fun a_session_that_does_not_know_its_server_installation_keeps_the_main_address() {
        val client = client(Credentials(instanceId = null))

        assertFalse(client.checkLocalRoute())
        assertEquals(0, local.requestCount)
    }

    @Test
    fun a_local_address_that_stops_answering_falls_back_to_the_main_one_in_the_same_call() {
        val client = client()
        local.enqueue(health("instance-1"))
        assertTrue(client.checkLocalRoute())
        local.shutdown()
        main.enqueue(MockResponse().setBody("thumb"))
        main.enqueue(MockResponse().setBody("thumb"))

        assertEquals(200, client.get("/thumbs/1.jpg"))
        assertNull("the route is off until the next check", client.localRoute.active)
        assertEquals(200, client.get("/thumbs/2.jpg"))

        assertEquals("/thumbs/1.jpg", main.takeRequest(1, TimeUnit.SECONDS)?.path)
        assertEquals("/thumbs/2.jpg", main.takeRequest(1, TimeUnit.SECONDS)?.path)
    }

    @Test
    fun an_expired_token_on_the_local_route_is_refreshed_and_the_request_retried_there() {
        val credentials = Credentials()
        val client = client(credentials)
        local.enqueue(health("instance-1"))
        local.enqueue(MockResponse().setResponseCode(401))
        local.enqueue(MockResponse().setBody("thumb"))
        main.enqueue(
            MockResponse().setHeader("Content-Type", "application/json").setBody(
                """{"access_token":"fresh","refresh_token":"next","expires_in":900,"token_type":"bearer","device_id":"device-id"}"""
            )
        )

        assertTrue(client.checkLocalRoute())
        assertEquals(200, client.get("/thumbs/1.jpg"))

        assertEquals("/api/auth/devices/refresh", main.takeRequest().path)
        local.takeRequest() // /healthz
        local.takeRequest() // the 401
        assertEquals("Bearer fresh", local.takeRequest().getHeader("Authorization"))
    }

    @Test
    fun a_server_paired_by_identity_key_is_not_reached_over_local_cleartext() {
        val store = InMemoryServerSecurityStore()
        store.put(ServerOrigin.of(main.url("/")), ServerSecurity(cleartextAllowed = true, identityKeySha256 = "ab".repeat(32)))
        val client = client(security = ConnectionSecurity(store))

        assertFalse(client.checkLocalRoute())
        assertEquals(0, local.requestCount)
    }

    @Test
    fun the_local_address_takes_the_main_address_connection_policy() {
        val store = InMemoryServerSecurityStore()
        val policy = ServerSecurity(cleartextAllowed = true)
        store.put(ServerOrigin.of(main.url("/")), policy)

        client(security = ConnectionSecurity(store))

        assertEquals(policy, store.get(ServerOrigin.of(local.url("/"))))
    }

    private class Credentials(
        private var accessToken: String? = "access-token",
        private var refreshToken: String? = "refresh-token",
        private val instanceId: String? = "instance-1",
    ) : DeviceAuthStore {
        override fun getAccessToken(): String? = accessToken
        override fun getRefreshToken(): String? = refreshToken
        override fun getDeviceId(): String? = "device-id"
        override fun serverInstanceId(): String? = instanceId
        override fun replaceTokensAtomically(accessToken: String, refreshToken: String, expiresInSeconds: Long) {
            this.accessToken = accessToken
            this.refreshToken = refreshToken
        }

        override fun clearCredentials() {
            accessToken = null
            refreshToken = null
        }
    }
}
