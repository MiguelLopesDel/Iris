package com.iris.app.ui.components

import android.content.Context
import android.graphics.drawable.ColorDrawable
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.remember
import androidx.compose.ui.platform.LocalContext
import coil.ImageLoader
import coil.decode.DecodeResult
import coil.decode.Decoder
import coil.imageLoader
import coil.request.CachePolicy
import coil.request.ImageRequest

/**
 * Images fetched ahead of the screen into the image disk cache, so the next
 * scroll or swipe draws them without waiting for the server.
 *
 * Bounded and cancelled: [update] names what is wanted now; whatever was asked
 * before and is no longer wanted (or kept, because it is on screen) is
 * cancelled, and at most [atOnce] are fetched at the same time. Nothing is
 * decoded and nothing goes to the memory cache: a prefetched image costs disk,
 * not RAM, until it is shown.
 */
class ImagePrefetcher(
    private val atOnce: Int,
    /** Starts fetching a URL and calls back when it ended, well or not; returns how to cancel it. */
    private val fetch: (url: String, ended: () -> Unit) -> () -> Unit,
) {
    private class Fetch(var cancel: () -> Unit = {})

    private val active = LinkedHashMap<String, Fetch>()

    /** Fetched and still in the window, so not asked again at every step of a scroll. */
    private val ended = HashSet<String>()
    private var wanted: List<String> = emptyList()
    private var starting = false

    /** The URLs being fetched, oldest first. */
    val inFlight: Set<String> get() = active.keys

    /**
     * Fetch [ahead], nearest first; let finish what is in [keep] (it came on
     * screen, where its own request waits for this one: [ImageTraffic]) and
     * cancel the rest.
     */
    @Synchronized
    fun update(ahead: List<String>, keep: Collection<String> = emptyList()) {
        wanted = ahead.filter { it.isNotBlank() }.distinct()
        val stay = wanted.toHashSet().apply { addAll(keep) }
        ended.retainAll(stay)
        val gone = active.filterKeys { it !in stay }
        active.keys.removeAll(gone.keys)
        gone.values.forEach { it.cancel() }
        startNext()
    }

    /** Cancels everything (the screen went away). */
    @Synchronized
    fun clear() = update(emptyList())

    private fun startNext() {
        if (starting) return // a fetch that ended at once, inside the loop below
        starting = true
        while (active.size < atOnce) {
            val url = wanted.firstOrNull { it !in active && it !in ended } ?: break
            val started = Fetch()
            active[url] = started
            started.cancel = fetch(url) { onEnded(url, started) }
        }
        starting = false
    }

    @Synchronized
    private fun onEnded(url: String, fetch: Fetch) {
        if (active[url] !== fetch) return // cancelled, maybe asked again since
        active.remove(url)
        ended.add(url)
        startNext()
    }

    companion object {
        /** Fetches into [loader]'s disk cache only: no decode, no memory cache. */
        fun coil(context: Context, loader: ImageLoader, atOnce: Int): ImagePrefetcher =
            ImagePrefetcher(atOnce) { url, ended ->
                val request = ImageRequest.Builder(context)
                    .data(url)
                    .aheadOfScreen()
                    .memoryCachePolicy(CachePolicy.DISABLED)
                    .diskCachePolicy(CachePolicy.ENABLED)
                    // The bytes reach the disk cache before any decoder runs;
                    // this one draws nothing, so no bitmap is ever allocated.
                    .decoderFactory { _, _, _ -> Decoder { DecodeResult(ColorDrawable(0), isSampled = false) } }
                    .listener(onError = { _, _ -> ended() }, onSuccess = { _, _ -> ended() })
                    .build()
                val disposable = loader.enqueue(request)
                return@ImagePrefetcher { disposable.dispose() }
            }
    }
}

/** An [ImagePrefetcher] for this screen, cancelled when the screen leaves. */
@Composable
fun rememberImagePrefetcher(atOnce: Int): ImagePrefetcher {
    val context = LocalContext.current
    val prefetcher = remember(atOnce) {
        ImagePrefetcher.coil(context.applicationContext, context.imageLoader, atOnce)
    }
    DisposableEffect(prefetcher) { onDispose { prefetcher.clear() } }
    return prefetcher
}
