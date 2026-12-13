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
 * Bounded and cancelled: [update] names what is wanted now; whatever was
 * asked before and is no longer wanted (or kept, because it is on screen) is
 * cancelled, and at most [limit] are asked at once. Nothing is decoded and
 * nothing goes to the memory cache: a prefetched image costs disk, not RAM,
 * until it is shown.
 */
class ImagePrefetcher(
    private val limit: Int,
    /** Starts fetching a URL; returns how to cancel it. */
    private val fetch: (String) -> () -> Unit,
) {
    private val active = LinkedHashMap<String, () -> Unit>()

    /** The URLs being fetched, oldest first. */
    val inFlight: Set<String> get() = active.keys

    /**
     * Fetch [ahead] (nearest first, cut at [limit]); keep fetching what is in
     * [keep] (already on screen: its own request will find it), cancel the rest.
     */
    @Synchronized
    fun update(ahead: List<String>, keep: Collection<String> = emptyList()) {
        val wanted = ahead.asSequence().filter { it.isNotBlank() }.distinct().take(limit).toList()
        val stay = wanted.toHashSet().apply { addAll(keep) }
        val iterator = active.entries.iterator()
        while (iterator.hasNext()) {
            val (url, cancel) = iterator.next()
            if (url !in stay) {
                cancel()
                iterator.remove()
            }
        }
        for (url in wanted) {
            if (url !in active && active.size < limit) active[url] = fetch(url)
        }
    }

    /** Cancels everything (the screen went away). */
    @Synchronized
    fun clear() = update(emptyList())

    companion object {
        /** Fetches into [loader]'s disk cache only: no decode, no memory cache. */
        fun coil(context: Context, loader: ImageLoader, limit: Int): ImagePrefetcher =
            ImagePrefetcher(limit) { url ->
                val request = ImageRequest.Builder(context)
                    .data(url)
                    .memoryCachePolicy(CachePolicy.DISABLED)
                    .diskCachePolicy(CachePolicy.ENABLED)
                    // The bytes reach the disk cache before any decoder runs;
                    // this one draws nothing, so no bitmap is ever allocated.
                    .decoderFactory { _, _, _ -> Decoder { DecodeResult(ColorDrawable(0), isSampled = false) } }
                    .build()
                val disposable = loader.enqueue(request)
                return@ImagePrefetcher { disposable.dispose() }
            }
    }
}

/** An [ImagePrefetcher] for this screen, cancelled when the screen leaves. */
@Composable
fun rememberImagePrefetcher(limit: Int): ImagePrefetcher {
    val context = LocalContext.current
    val prefetcher = remember(limit) {
        ImagePrefetcher.coil(context.applicationContext, context.imageLoader, limit)
    }
    DisposableEffect(prefetcher) { onDispose { prefetcher.clear() } }
    return prefetcher
}
