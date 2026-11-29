package com.iris.app.data.remote

import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull

/**
 * The server's address on the home network, used instead of the main address
 * while it is known to reach the same server (issue #48).
 *
 * A VPN tunnel whose encryption runs on the phone limits a first sync to what
 * the phone's CPU can encrypt. At home the tunnel is not needed. The main
 * address stays the session's origin: tokens are attached for it, and a
 * request is only moved to the local address once [IrisApiClient.checkLocalRoute]
 * has seen the paired server answer there. Any connection failure turns the
 * route off until the next check.
 */
class LocalRoute {
    /** The address the user saved, or null when there is none. */
    @Volatile
    var configured: HttpUrl? = null
        private set

    @Volatile
    private var verified: HttpUrl? = null

    /** The local address requests go to now, or null when they go to the main one. */
    val active: HttpUrl? get() = verified

    fun configure(address: String?) {
        configured = address?.trim()?.takeIf(String::isNotEmpty)
            ?.let { IrisApiClient.normalizeBaseUrl(it).toHttpUrlOrNull() }
        verified = null
    }

    /** Use [address] from now on; ignored unless it is still the configured one. */
    fun activate(address: HttpUrl) {
        if (sameOrigin(address, configured)) verified = configured
    }

    fun turnOff() {
        verified = null
    }

    /** [url] moved to the local address, or null when the route is off or [url] is not for [main]. */
    fun rewrite(url: HttpUrl, main: HttpUrl): HttpUrl? {
        val local = verified ?: return null
        if (!sameOrigin(url, main)) return null
        return url.newBuilder().scheme(local.scheme).host(local.host).port(local.port).build()
    }

    /** Whether [url] is on the local address in use. */
    fun carries(url: HttpUrl): Boolean = sameOrigin(url, verified)

    companion object {
        fun sameOrigin(a: HttpUrl, b: HttpUrl?): Boolean =
            b != null && a.scheme == b.scheme && a.host.equals(b.host, ignoreCase = true) && a.port == b.port
    }
}
