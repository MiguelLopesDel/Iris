package com.iris.app

import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import java.io.ByteArrayOutputStream
import java.time.Instant
import java.time.LocalDate
import java.time.YearMonth
import java.time.ZoneId
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.RecordedRequest
import okio.Buffer

/**
 * A server with a library of numbered drawings, four a day going back in time,
 * one in ten a video. It pages and counts by month as Iris does, and may
 * change while the app reads it.
 */
internal class SyntheticLibrary(
    count: Int,
    private val newest: Instant,
    /** How long each page and thumbnail takes to answer, as over a real network. */
    private val latencyMillis: Long = 0,
) : Dispatcher() {

    data class Item(val id: Int, val seconds: Long) {
        val isVideo: Boolean get() = id % 10 == 0
        val name: String get() = if (isVideo) "VID_%04d.mp4".format(id) else "IMG_%04d.jpg".format(id)
    }

    /** Newest first. */
    @Volatile
    var items: List<Item> = List(count) { n -> Item(id = n + 1, seconds = newest.epochSecond - n * SECONDS_APART) }

    /** The pages of the gallery asked for, as "page/size". */
    val pages = CopyOnWriteArrayList<String>()

    /** How many times the days of the library were answered. */
    val timelines = AtomicInteger()

    fun of(mediaType: String) = when (mediaType) {
        "video" -> items.filter { it.isVideo }
        "image" -> items.filterNot { it.isVideo }
        "audio" -> emptyList()
        else -> items
    }

    fun monthOf(item: Item): String = YearMonth.from(Instant.ofEpochSecond(item.seconds).atZone(ZoneId.systemDefault())).toString()

    fun dayOf(item: Item): String = LocalDate.from(Instant.ofEpochSecond(item.seconds).atZone(ZoneId.systemDefault())).toString()

    override fun dispatch(request: RecordedRequest): MockResponse {
        val url = requireNotNull(request.requestUrl)
        val path = url.encodedPath
        val mediaType = url.queryParameter("media_type") ?: "all"
        if (path.startsWith("/thumbs/")) {
            return MockResponse().setHeader("Content-Type", "image/png")
                .setHeadersDelay(latencyMillis, TimeUnit.MILLISECONDS)
                .setBody(Buffer().write(drawing(path.split("/")[2].toInt())))
        }
        val record = Regex("/api/records/(\\d+)").matchEntire(path)?.groupValues?.get(1)?.toInt()
        val json = when {
            path == "/healthz" -> """{"status":"ok","mode":"multiuser"}"""
            path == "/api/info" -> """{"total_records":${items.size},"model_name":"fixture","multiuser":true}"""
            path == "/api/sync/changes" -> """{"changes":[],"next_cursor":0,"has_more":false}"""
            path == "/api/records/on-this-day" -> """{"date":"2026-01-01","years":[]}"""
            path == "/api/records/timeline" -> {
                timelines.incrementAndGet()
                val shown = of(mediaType)
                var offset = 0
                val buckets = shown.groupBy(::monthOf).map { (month, of) ->
                    """{"month":"$month","count":${of.size},"offset":$offset}""".also { offset += of.size }
                }
                if (url.queryParameter("granularity") == "day") {
                    var dayOffset = 0
                    val days = shown.groupBy(::dayOf).map { (day, of) ->
                        """{"day":"$day","count":${of.size},"offset":$dayOffset}""".also { dayOffset += of.size }
                    }
                    """{"total":${shown.size},"buckets":[${buckets.joinToString()}],"days":[${days.joinToString()}]}"""
                } else {
                    """{"total":${shown.size},"buckets":[${buckets.joinToString()}]}"""
                }
            }
            path == "/api/records" -> page(
                of(mediaType),
                asked = url.queryParameter("page")!!.toInt(),
                size = url.queryParameter("per_page")!!.toInt(),
            )
            record != null -> json(items.first { index(it) == record })
            path.endsWith("/metadata") -> """{"index":0,"exists":true,"curated":{},"full":{}}"""
            else -> return MockResponse().setResponseCode(404).setBody("""{"detail":"not in the fixture"}""")
        }
        return MockResponse().setHeader("Content-Type", "application/json; charset=utf-8")
            .setHeadersDelay(latencyMillis, TimeUnit.MILLISECONDS).setBody(json)
    }

    private fun page(shown: List<Item>, asked: Int, size: Int): String {
        pages += "$asked/$size"
        val totalPages = maxOf(1, (shown.size + size - 1) / size)
        val page = minOf(asked, totalPages)
        val records = shown.drop((page - 1) * size).take(size).joinToString { json(it) }
        val videos = of("video").size
        return """{"page":$page,"per_page":$size,"total":${shown.size},"total_pages":$totalPages,"records":[$records],""" +
            """"type_counts":{"image":${items.size - videos},"video":$videos,"audio":0}}"""
    }

    /** As in Iris, a position in the catalogue: what is removed moves the later ones. */
    private fun index(item: Item): Int {
        val now = items
        val known = indexes.takeIf { it.first === now }
            ?: (now to now.map { it.id }.sorted().withIndex().associate { (position, id) -> id to position }).also { indexes = it }
        return known.second.getValue(item.id)
    }

    @Volatile
    private var indexes: Pair<List<Item>, Map<Int, Int>> = emptyList<Item>() to emptyMap()

    private fun json(item: Item): String =
        """{"index":${index(item)},"db_id":${item.id},"arquivo":"${item.name}","file_mtime":${item.seconds},"file_size":1000,""" +
            """"media_type":"${if (item.isVideo) "video" else "image"}","thumbnail_url":"/thumbs/${item.id}/key.png","persons":[]}"""

    private fun drawing(id: Int): ByteArray {
        val bitmap = Bitmap.createBitmap(160, 160, Bitmap.Config.ARGB_8888)
        Canvas(bitmap).apply {
            drawColor(Color.HSVToColor(floatArrayOf(id * 37f % 360, 0.45f, 0.75f)))
            drawText("$id", 80f, 95f, Paint().apply { color = Color.WHITE; textSize = 44f; textAlign = Paint.Align.CENTER })
        }
        return ByteArrayOutputStream().also { bitmap.compress(Bitmap.CompressFormat.PNG, 100, it) }.toByteArray()
    }

    companion object {
        const val SECONDS_APART = 6 * 3600L
    }
}
