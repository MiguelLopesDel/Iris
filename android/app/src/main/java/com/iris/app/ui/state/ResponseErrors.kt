package com.iris.app.ui.state

import com.iris.app.ui.text.appString
import com.iris.app.R
import com.iris.app.data.repository.ServerTooOldException
import java.net.SocketException
import java.net.SocketTimeoutException
import java.net.UnknownHostException
import kotlinx.serialization.SerializationException

/**
 * Whether a request failed because the answer was not the JSON the app reads:
 * an HTML page from a wrong address or a proxy, most often. Matched by type:
 * the message check it replaces looked for "Unexpected token", which the
 * library never writes ("Unexpected JSON token at offset ..."), so the friendly
 * message never showed.
 */
fun isUnreadableResponse(error: Throwable): Boolean =
    generateSequence(error) { it.cause }.take(8).any { it is SerializationException }

/**
 * Whether nothing answered: refused, no answer in time, no way there or an
 * unknown name. Matched by type: the message varies with the Android version
 * and the kind of failure.
 */
fun isServerUnreachable(error: Throwable): Boolean =
    generateSequence(error) { it.cause }.take(8).any {
        it is SocketException || it is SocketTimeoutException || it is UnknownHostException
    }

/**
 * What to tell the user about [error]: that the server did not answer, that
 * the address answers something else, or [fallback], what the screen was
 * doing. Never the exception's own text, which is technical and in English.
 */
fun userMessage(error: Throwable, fallback: String): String = when {
    error is ServerTooOldException -> appString(R.string.error_server_too_old_for_this)
    isServerUnreachable(error) -> appString(R.string.error_server_unreachable)
    isUnreadableResponse(error) -> appString(R.string.error_unexpected_response)
    else -> fallback
}
