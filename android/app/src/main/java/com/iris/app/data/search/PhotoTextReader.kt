package com.iris.app.data.search

import android.content.Context
import androidx.core.graphics.drawable.toBitmap
import coil.ImageLoader
import coil.request.ImageRequest
import coil.request.SuccessResult
import com.google.mlkit.vision.common.InputImage
import com.google.mlkit.vision.text.TextRecognition
import com.google.mlkit.vision.text.latin.TextRecognizerOptions
import java.io.Closeable
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException
import kotlinx.coroutines.suspendCancellableCoroutine

/** Reads the text written in the phone's photos, on the phone. */
class PhotoTextReader(private val context: Context) : Closeable {
    // Its own loader: these reads must not hold back the images on screen, nor what is fetched ahead of them.
    private val loader = ImageLoader.Builder(context).memoryCache(null).diskCache(null).build()
    private val recognizer = TextRecognition.getClient(TextRecognizerOptions.DEFAULT_OPTIONS)

    /** The text of the photo at [uri], blank when it has none; null when it cannot be opened. */
    suspend fun read(uri: String): String? {
        val request = ImageRequest.Builder(context)
            .data(uri)
            .size(READ_SIZE)
            .allowHardware(false)
            .build()
        val image = (loader.execute(request) as? SuccessResult)?.drawable?.toBitmap() ?: return null
        return suspendCancellableCoroutine { continuation ->
            recognizer.process(InputImage.fromBitmap(image, 0))
                .addOnSuccessListener { continuation.resume(it.text) }
                .addOnFailureListener { continuation.resumeWithException(it) }
        }
    }

    override fun close() {
        recognizer.close()
        loader.shutdown()
    }

    private companion object {
        /** The size the viewer's own "text in the photo" reads at. */
        const val READ_SIZE = 2048
    }
}
