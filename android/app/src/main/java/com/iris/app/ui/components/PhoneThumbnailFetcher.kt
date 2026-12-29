package com.iris.app.ui.components

import android.content.ContentResolver
import android.net.Uri
import android.os.Build
import android.os.CancellationSignal
import android.util.Size
import androidx.core.graphics.drawable.toDrawable
import coil.ImageLoader
import coil.decode.DataSource
import coil.fetch.DrawableResult
import coil.fetch.FetchResult
import coil.fetch.Fetcher
import coil.request.ImageRequest
import coil.request.Options
import coil.size.pxOrElse
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.suspendCancellableCoroutine

/**
 * Draws a grid cell of a phone photo or video from the thumbnail Android
 * keeps, instead of reading and shrinking the whole camera file on every pass
 * of the grid. Only for requests marked [phoneThumbnail]; when Android has
 * none to give, Coil goes on to read the file itself.
 */
class PhoneThumbnailFetcher(private val uri: Uri, private val options: Options) : Fetcher {

    override suspend fun fetch(): FetchResult? {
        // Android has no thumbnail to ask for before 10.
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) return null
        val width = options.size.width.pxOrElse { return null }
        val height = options.size.height.pxOrElse { return null }
        val signal = CancellationSignal()
        return try {
            val bitmap = suspendCancellableCoroutine { continuation ->
                continuation.invokeOnCancellation { signal.cancel() }
                continuation.resumeWith(
                    runCatching { options.context.contentResolver.loadThumbnail(uri, Size(width, height), signal) }
                )
            }
            DrawableResult(bitmap.toDrawable(options.context.resources), isSampled = true, dataSource = DataSource.DISK)
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            null
        }
    }

    class Factory : Fetcher.Factory<Uri> {
        override fun create(data: Uri, options: Options, imageLoader: ImageLoader): Fetcher? {
            if (data.scheme != ContentResolver.SCHEME_CONTENT) return null
            if (options.tags.tag(Marker::class.java) == null) return null
            return PhoneThumbnailFetcher(data, options)
        }
    }

    internal object Marker
}

/** Marks a request for a small preview, which Android's own thumbnail of a phone file may answer. */
fun ImageRequest.Builder.phoneThumbnail(): ImageRequest.Builder =
    tag(PhoneThumbnailFetcher.Marker::class.java, PhoneThumbnailFetcher.Marker)
