package com.iris.app.data.update

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import okhttp3.OkHttpClient
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer

class AppUpdatesTest {

    @Test
    fun `only a strictly higher stable version is an update`() {
        assertTrue(isNewer("0.10.0", "0.9.0")) // numeric, not alphabetical
        assertTrue(isNewer("1.0.0", "0.99.99"))
        assertTrue(isNewer("v0.9.1", "0.9.0"))
        assertFalse(isNewer("0.9.0", "0.9.0"))
        assertFalse(isNewer("0.8.5", "0.9.0"))
        assertFalse(isNewer("1.0.0-rc.1", "0.9.0"))
        assertFalse(isNewer("1.0.0", "0.9.0-dev"))
    }

    private fun release(tag: String, assets: String, flags: String = "") = """
        {"tag_name": "$tag", "html_url": "https://example.com/r", $flags
         "assets": [$assets], "body": "notes"}
    """

    private val apk = """{"name": "iris-0.10.0.apk", "browser_download_url": "https://example.com/iris-0.10.0.apk"}"""

    @Test
    fun `a release with an APK becomes an app release`() {
        val parsed = parseLatestRelease(
            release("v0.10.0", """{"name": "notes.txt", "browser_download_url": "https://example.com/n"}, $apk""")
        )
        assertEquals(AppRelease("0.10.0", "https://example.com/iris-0.10.0.apk"), parsed)
    }

    @Test
    fun `drafts, pre-releases, odd tags and releases without an APK are ignored`() {
        assertNull(parseLatestRelease(release("v0.10.0", apk, """"draft": true,""")))
        assertNull(parseLatestRelease(release("v0.10.0", apk, """"prerelease": true,""")))
        assertNull(parseLatestRelease(release("v0.10.0-rc.1", apk)))
        assertNull(parseLatestRelease(release("nightly", apk)))
        assertNull(parseLatestRelease(release("v0.10.0", "")))
        assertNull(parseLatestRelease("not json"))
    }

    @Test
    fun `an APK served over plain HTTP is not offered`() {
        val insecure = """{"name": "iris.apk", "browser_download_url": "http://example.com/iris.apk"}"""
        assertNull(parseLatestRelease(release("v0.10.0", insecure)))
    }

    @Test
    fun `a release is asked for again with its ETag and a 304 means unchanged`() {
        val github = MockWebServer()
        github.start()
        try {
            github.enqueue(MockResponse().setHeader("ETag", "\"abc\"").setBody(release("v0.10.0", apk)))
            github.enqueue(MockResponse().setResponseCode(304))
            val client = OkHttpClient()
            val url = github.url("/latest").toString()

            val first = fetchLatestRelease(client, url, etag = null)
            assertEquals(LatestRelease.Found(AppRelease("0.10.0", "https://example.com/iris-0.10.0.apk"), "\"abc\""), first)
            assertEquals(LatestRelease.Unchanged, fetchLatestRelease(client, url, (first as LatestRelease.Found).etag))

            assertNull(github.takeRequest().getHeader("If-None-Match"))
            assertEquals("\"abc\"", github.takeRequest().getHeader("If-None-Match"))
        } finally {
            github.shutdown()
        }
    }

    @Test
    fun `a release whose APK is not attached yet, or no answer, is unavailable`() {
        val github = MockWebServer()
        github.start()
        try {
            github.enqueue(MockResponse().setHeader("ETag", "\"x\"").setBody(release("v0.10.0", "")))
            github.enqueue(MockResponse().setResponseCode(403))
            val url = github.url("/latest").toString()

            // No ETag is kept from it, so the next check sees the APK once it is attached.
            assertEquals(LatestRelease.Unavailable, fetchLatestRelease(OkHttpClient(), url, null))
            assertEquals(LatestRelease.Unavailable, fetchLatestRelease(OkHttpClient(), url, null))
        } finally {
            github.shutdown()
        }
    }

    @Test
    fun `the server's answer names the release, and anything else sends the app to GitHub`() {
        val server = MockWebServer()
        server.start()
        try {
            server.enqueue(MockResponse().setBody("""{"version": "0.14.0", "apk_url": "https://example.com/iris.apk"}"""))
            server.enqueue(MockResponse().setBody("""{"version": null, "apk_url": null}"""))
            server.enqueue(MockResponse().setResponseCode(401))
            server.enqueue(MockResponse().setResponseCode(404)) // a server older than the route
            server.enqueue(MockResponse().setBody("""{"version": "0.14.0", "apk_url": "http://example.com/iris.apk"}"""))
            val base = server.url("/").toString()
            val client = OkHttpClient()

            assertEquals(
                LatestRelease.Found(AppRelease("0.14.0", "https://example.com/iris.apk"), etag = null),
                fetchServerRelease(client, base),
            )
            repeat(4) { assertEquals(LatestRelease.Unavailable, fetchServerRelease(client, base)) }
            assertEquals("/api/app/latest-release", server.takeRequest().path)
        } finally {
            server.shutdown()
        }
    }
}
