package com.iris.app.ui.components

import coil.intercept.Interceptor
import coil.request.ImageRequest
import coil.request.ImageResult
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock

/**
 * The order of the app's image requests: what is on screen comes first, and an
 * address is downloaded once even when two requests want it at the same time
 * (Coil runs both, and the second is not even cached). The second waits for
 * the first and finds the image in the cache; if the first was cancelled or
 * failed, the second downloads it itself.
 */
class ImageTraffic {
    private class Turn(val mutex: Mutex = Mutex(), var users: Int = 0)

    private val turns = HashMap<String, Turn>()
    private val onScreen = MutableStateFlow(0)

    /** A request of something on screen; [url] is null when it is not downloaded. */
    suspend fun <T> forScreen(url: String?, load: suspend () -> T): T {
        onScreen.update { it + 1 }
        try {
            return oneAtATime(url, load)
        } finally {
            onScreen.update { it - 1 }
        }
    }

    /** A request ahead of the screen: starts only while the screen waits for nothing. */
    suspend fun <T> aheadOfScreen(url: String?, load: suspend () -> T): T {
        onScreen.first { it == 0 }
        return oneAtATime(url, load)
    }

    private suspend fun <T> oneAtATime(url: String?, load: suspend () -> T): T {
        if (url == null) return load()
        val turn = synchronized(turns) { turns.getOrPut(url, ::Turn).also { it.users++ } }
        try {
            return turn.mutex.withLock { load() }
        } finally {
            synchronized(turns) { if (--turn.users == 0) turns.remove(url) }
        }
    }
}

/** Puts every request of the image loader through [traffic]. */
class ImageTrafficInterceptor(private val traffic: ImageTraffic = ImageTraffic()) : Interceptor {
    override suspend fun intercept(chain: Interceptor.Chain): ImageResult {
        val request = chain.request
        val url = request.data.toString().takeIf { it.startsWith("http://") || it.startsWith("https://") }
        return if (request.tags.tag(AheadOfScreen::class.java) != null) {
            traffic.aheadOfScreen(url) { chain.proceed(request) }
        } else {
            traffic.forScreen(url) { chain.proceed(request) }
        }
    }

    /** Marks a request as fetched ahead. */
    object AheadOfScreen
}

/** Marks this request as one fetched ahead of the screen ([ImageTraffic.aheadOfScreen]). */
fun ImageRequest.Builder.aheadOfScreen(): ImageRequest.Builder =
    tag(ImageTrafficInterceptor.AheadOfScreen::class.java, ImageTrafficInterceptor.AheadOfScreen)
