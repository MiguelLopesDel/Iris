package com.iris.app.data.remote

import com.iris.app.BuildConfig
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import okhttp3.Interceptor
import okhttp3.Response
import org.json.JSONObject

/**
 * Whether this app and the server it talks to still understand each other.
 *
 * Every request says which app this is (`X-Iris-Client: android/<version>;
 * protocol=<n>`); every answer says which server (`X-Iris-Server`). A server
 * that no longer serves this version answers 426 with what to do, and a server
 * older than this app needs is noticed from its header: both are shown to the
 * person instead of features failing in odd ways. See core/compat.py.
 */
object ServerCompat {
    /** The API protocol this app speaks (core/compat.py PROTOCOL when it was built). */
    const val PROTOCOL = 2

    /** The oldest server protocol this app works with. */
    const val MIN_SERVER_PROTOCOL = 1

    const val CLIENT_HEADER = "X-Iris-Client"
    const val SERVER_HEADER = "X-Iris-Server"

    data class State(
        /** The server's protocol from its last answer; null before any answer. */
        val serverProtocol: Int? = null,
        /** The server said this app is too old (HTTP 426): its message. */
        val appTooOld: String? = null,
    ) {
        val serverTooOld: Boolean get() = serverProtocol != null && serverProtocol < MIN_SERVER_PROTOCOL
    }

    private val _state = MutableStateFlow(State())
    val state: StateFlow<State> = _state.asStateFlow()

    val clientHeader: String get() = "android/${BuildConfig.VERSION_NAME}; protocol=$PROTOCOL"

    val interceptor = Interceptor { chain ->
        val response = chain.proceed(chain.request().newBuilder().header(CLIENT_HEADER, clientHeader).build())
        observe(response)
        response
    }

    internal fun observe(response: Response) {
        val protocol = response.header(SERVER_HEADER)?.let(::serverProtocol)
        val tooOld = if (response.code == 426) {
            runCatching { JSONObject(response.peekBody(16_384).string()).optString("detail") }
                .getOrNull()
                .orEmpty()
                .ifBlank { "Esta versão do app é antiga demais para o servidor." }
        } else {
            null
        }
        if (protocol == null && tooOld == null) return
        _state.update {
            it.copy(
                serverProtocol = protocol ?: it.serverProtocol,
                // Any served answer means this version works again (the server was rolled back).
                appTooOld = tooOld ?: if (response.isSuccessful) null else it.appTooOld,
            )
        }
    }

    /** The protocol in an `X-Iris-Server` header; 1 for a server from before it existed. */
    fun serverProtocol(header: String): Int =
        header.split(';')
            .map { it.trim() }
            .firstOrNull { it.startsWith("protocol=") }
            ?.removePrefix("protocol=")
            ?.toIntOrNull()
            ?: 1
}
