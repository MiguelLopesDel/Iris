package com.iris.app

import com.iris.app.data.remote.IrisApiClient
import kotlinx.coroutines.runBlocking
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Before
import org.junit.Test

/**
 * The grids ask for `light=true`: only what a cell shows, so the server reads
 * no item's text for a page; the viewer asks for the item itself, in full.
 */
class GridListsLightTest {
    private lateinit var server: MockWebServer
    private lateinit var client: IrisApiClient

    @Before
    fun start() {
        server = MockWebServer()
        server.start()
        client = IrisApiClient(server.url("/").toString())
    }

    @After
    fun stop() = server.shutdown()

    private fun lightOf(body: String, call: suspend () -> Unit): String? {
        server.enqueue(MockResponse().setHeader("Content-Type", "application/json").setBody(body))
        runBlocking { call() }
        return server.takeRequest().requestUrl?.queryParameter("light")
    }

    @Test
    fun `grid lists ask for the light answer`() {
        val api = client.apiService
        val search = """{"query":"","total":0,"results":[]}"""
        assertEquals("true", lightOf("""{"records":[]}""") { api.getRecords() })
        assertEquals("true", lightOf("""{"records":[]}""") { api.getCollectionMembers(1) })
        assertEquals("true", lightOf("""{"person_id":1,"results":[]}""") { api.getPersonMedia(1) })
        assertEquals("true", lightOf(search) { api.searchText("praia") })
        assertEquals("true", lightOf(search) { api.searchWords("praia") })
        assertEquals("true", lightOf(search) { api.searchMeaning("praia") })
        assertEquals("true", lightOf(search) { api.searchFilename("IMG") })
        assertEquals("true", lightOf(search) { api.searchSimilar(1) })
        assertEquals("true", lightOf(search) { api.searchRandom() })
        assertEquals("true", lightOf("""{"records":[]}""") { api.getFavorites() })
        assertEquals("true", lightOf("""{"records":[]}""") { api.getDocuments("notas") })
        assertEquals("true", lightOf("""{"date":"2026-01-01"}""") { api.getOnThisDay("2026-01-01") })
    }

    @Test
    fun `the viewer's own request is the full item`() {
        assertNull(lightOf("""{"index":1}""") { client.apiService.getRecordDetail(1) })
    }

    @Test
    fun `the viewer sends db_id when known so stale indices resolve to the right item`() {
        server.enqueue(MockResponse().setHeader("Content-Type", "application/json").setBody("""{"index":7,"db_id":42}"""))
        runBlocking { client.apiService.getRecordDetail(5, dbId = 42) }
        val request = server.takeRequest().requestUrl
        assertEquals("/api/records/5", request?.encodedPath)
        assertEquals("42", request?.queryParameter("db_id"))
    }
}
