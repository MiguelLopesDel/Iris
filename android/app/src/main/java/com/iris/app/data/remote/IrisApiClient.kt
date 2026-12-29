package com.iris.app.data.remote

import com.iris.app.R
import com.iris.app.data.local.DeviceAuthStore
import com.iris.app.data.local.DeviceSessionCredentials
import com.iris.app.performance.IrisPerformanceEventListener
import com.iris.app.performance.PerformanceMonitor
import com.iris.app.ui.text.appString
import kotlinx.serialization.json.Json
import com.iris.app.data.remote.security.ConnectionSecurity
import com.iris.app.data.remote.security.ServerIdentityMismatchException
import com.iris.app.data.remote.security.ServerIdentityVerifier
import com.iris.app.data.remote.security.ServerOrigin
import okhttp3.Authenticator
import okhttp3.ConnectionPool
import okhttp3.Dispatcher
import okhttp3.FormBody
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.Interceptor
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.Route
import okhttp3.logging.HttpLoggingInterceptor
import retrofit2.Retrofit
import retrofit2.converter.kotlinx.serialization.asConverterFactory
import okhttp3.ResponseBody.Companion.toResponseBody
import java.io.IOException
import java.net.URLEncoder
import java.nio.charset.StandardCharsets
import java.util.concurrent.TimeUnit

class IrisApiClient(
    initialBaseUrl: String = "http://10.0.2.2:8000/",
    private val credentialsStore: DeviceAuthStore? = null,
    private val performanceMonitor: PerformanceMonitor? = null,
    /** Per-server TLS trust and HTTP consent. The app passes its persisted policy; tests may omit it. */
    val connectionSecurity: ConnectionSecurity = ConnectionSecurity.Unrestricted,
) {
    // One pool for every client, so a change of trust can drop all open connections at once.
    private val connectionPool = ConnectionPool()

    @Volatile
    var baseUrl: String = normalizeBaseUrl(initialBaseUrl)
        private set

    private val json = RESPONSE_JSON

    private val tokenRefreshLock = Any()

    // Custom safe logger: NEVER log passwords, refresh tokens, or media bytes (Rule 51)
    private val safeLoggingInterceptor = Interceptor { chain ->
        val request = chain.request()
        val path = request.url.encodedPath
        // Strip sensitive info from log lines
        val sanitizedUrl = request.url.newBuilder().query(null).build().toString()
        val response = chain.proceed(request)
        response
    }

    /**
     * Browsing must fail promptly when a VPN path stalls. Uploads keep the
     * longer client timeout because they can legitimately transfer large files.
     */
    private val browsingTimeoutInterceptor = Interceptor { chain ->
        val request = chain.request()
        val isBrowseRequest = request.method == "GET" && (
            request.url.encodedPath.endsWith("/healthz") ||
                request.url.encodedPath.contains("/api/info") ||
                request.url.encodedPath.contains("/api/records")
            )
        val path = request.url.encodedPath
        val isModelSearch = path.endsWith("/api/duplicates") ||
            (path.contains("/api/search") && WORD_SEARCHES.none { path.endsWith(it) })
        if (isModelSearch) {
            // The first search by content may load the model, minutes on a busy
            // hard disk: given up on earlier, it failed just before the answer.
            chain.withReadTimeout(180, TimeUnit.SECONDS).proceed(request)
        } else if (isBrowseRequest) {
            chain
                .withConnectTimeout(8, TimeUnit.SECONDS)
                .withReadTimeout(15, TimeUnit.SECONDS)
                .proceed(request)
        } else {
            chain.proceed(request)
        }
    }

    /** The server's home-network address, used only while it proves to be this server (#48). */
    val localRoute = LocalRoute()

    /**
     * Runs after the token was attached for the main address: a request for it
     * goes to the local address instead while the route is on. When the local
     * address fails to answer, the same request goes to the main address and
     * the route stays off until the next [checkLocalRoute].
     */
    private val localRouteInterceptor = Interceptor { chain ->
        val original = chain.request()
        val main = baseUrl.toHttpUrlOrNull()
        val localUrl = main?.let { localRoute.rewrite(original.url, it) }
        // A body that can be written only once could not be sent again to the main address.
        if (localUrl == null || original.body?.isOneShot() == true) return@Interceptor chain.proceed(original)
        try {
            requireLocalIdentity(localUrl, main)
            chain.withConnectTimeout(LOCAL_CONNECT_TIMEOUT_SECONDS.toInt(), TimeUnit.SECONDS)
                .proceed(original.newBuilder().url(localUrl).build())
        } catch (failure: IOException) {
            if (chain.call().isCanceled()) throw failure
            localRoute.turnOff()
            chain.proceed(original)
        }
    }

    /**
     * Throws unless the server at the local address may receive this session's
     * credentials. A server paired by code must prove its identity key there
     * as it does at the main address (over HTTPS); an older pairing has only
     * the instance id that [checkLocalRoute] compared.
     */
    private fun requireLocalIdentity(localUrl: okhttp3.HttpUrl, main: okhttp3.HttpUrl) {
        val pinned = connectionSecurity.securityFor(ServerOrigin.of(main)).identityKeySha256 ?: return
        if (!localUrl.isHttps) throw IOException("HTTPS required for paired server")
        identityVerifier.requireIdentity(localUrl, pinned, credentialsStore?.serverInstanceId())
    }

    /**
     * Saves [address] as the server's local network address (blank removes it).
     * The local address gets the main address's connection policy (HTTP
     * consent, trust mode, pinned certificates and identity key): it is the
     * same server, reached another way.
     */
    fun setLocalAddress(address: String?) {
        localRoute.configure(address)
        val local = localRoute.configured ?: return
        val main = baseUrl.toHttpUrlOrNull() ?: return
        if (LocalRoute.sameOrigin(local, main)) return
        val mainPolicy = connectionSecurity.securityFor(ServerOrigin.of(main))
        connectionSecurity.update(ServerOrigin.of(local)) { mainPolicy }
    }

    /**
     * Turns the local route on when the configured local address answers as the
     * paired server, off otherwise. Blocking: call off the main thread, when a
     * sync starts and when the network changes.
     */
    fun checkLocalRoute(): Boolean {
        val local = localRoute.configured
        val main = baseUrl.toHttpUrlOrNull()
        val proven = local != null && main != null && !LocalRoute.sameOrigin(local, main) &&
            runCatching { isSameServer(local, main) }.getOrDefault(false)
        if (proven) localRoute.activate(local!!) else localRoute.turnOff()
        return proven
    }

    private fun isSameServer(local: okhttp3.HttpUrl, main: okhttp3.HttpUrl): Boolean {
        val instanceId = credentialsStore?.serverInstanceId()
        if (connectionSecurity.securityFor(ServerOrigin.of(main)).identityKeySha256 != null) {
            requireLocalIdentity(local, main)
            return true
        }
        if (instanceId.isNullOrBlank()) return false
        val request = Request.Builder().url(local.newBuilder().encodedPath("/healthz").query(null).build()).build()
        val body = bareOkHttpClient.newBuilder()
            .connectTimeout(LOCAL_CONNECT_TIMEOUT_SECONDS, TimeUnit.SECONDS)
            .build()
            .newCall(request).execute().use { response ->
                if (!response.isSuccessful) return false
                response.body?.string().orEmpty()
            }
        val health = json.decodeFromString<com.iris.app.data.model.HealthResponse>(body)
        return health.instanceId == instanceId
    }

    private fun authInterceptor(expectedSessionIdentity: String?) = Interceptor { chain ->
        val original = chain.request()
        val requestUrl = original.url
        val path = requestUrl.encodedPath

        // Host security check: NEVER leak Bearer token to a different host or port
        val currentBaseHttpUrl = baseUrl.toHttpUrlOrNull()
        val isTargetingCurrentServer = currentBaseHttpUrl != null &&
            requestUrl.host == currentBaseHttpUrl.host &&
            requestUrl.port == currentBaseHttpUrl.port

        // Nothing that carries a credential leaves for a server that has not proved
        // it is the one this app paired with (password, tokens, refresh alike).
        if (isTargetingCurrentServer) {
            identityRefusal(original)?.let { return@Interceptor it }
        }

        // Do not add Bearer token to login or refresh endpoints
        if (path.contains("/auth/devices/login") || path.contains("/auth/devices/refresh")) {
            return@Interceptor chain.proceed(original)
        }

        val sessionCredentials = if (expectedSessionIdentity == null) null else {
            credentialsStore?.getSessionCredentials(expectedSessionIdentity)
                ?: return@Interceptor sessionChangedResponse(original)
        }
        val storedOrigin = sessionCredentials?.serverOrigin ?: credentialsStore?.getServerOrigin()
        val isOriginValid = storedOrigin.isNullOrBlank() || storedOrigin == getOrigin(baseUrl)

        val token = if (isTargetingCurrentServer && isOriginValid) {
            sessionCredentials?.accessToken ?: if (expectedSessionIdentity == null) credentialsStore?.getAccessToken() else null
        } else {
            null
        }

        val newRequest = if (!token.isNullOrBlank()) {
            original.newBuilder()
                .header("Authorization", "Bearer $token")
                .build()
        } else {
            original
        }
        val response = chain.proceed(newRequest)

        // A reverse proxy or an Iris setup/login guard can redirect an API call to
        // HTML. Convert that response into JSON-shaped 401 instead of letting
        // Retrofit report an opaque "Unexpected JSON token" parse error.
        val redirectLocation = response.header("Location")
        if ((response.code == 302 || response.code == 303 || response.code == 307 || response.code == 308) &&
            (redirectLocation?.contains("/login") == true || redirectLocation?.contains("/setup") == true)
        ) {
            val jsonMediaType = "application/json".toMediaType()
            return@Interceptor response.newBuilder()
                .code(401)
                .message("Autenticação necessária")
                .body("{\"detail\":\"${appString(R.string.api_auth_required)}\"}".toResponseBody(jsonMediaType))
                .build()
        }

        response
    }

    /** Checks the paired server's identity key ([ServerIdentityVerifier]) where one was pinned. */
    private val identityVerifier = ServerIdentityVerifier(client = { bareOkHttpClient })

    /**
     * Null when the request may go: the server proved its identity, or this
     * server was paired before identity keys existed. Otherwise a local answer
     * that says so; nothing reached the network. A server that cannot be
     * asked raises the usual network error.
     */
    private fun identityRefusal(request: Request): Response? {
        val url = request.url
        val pinned = connectionSecurity.securityFor(ServerOrigin.of(url)).identityKeySha256 ?: return null
        // A challenge over cleartext HTTP cannot bind the proof to the later
        // request that carries credentials. Require TLS for identity-paired servers.
        if (!url.isHttps) {
            return Response.Builder()
                .request(request)
                .protocol(okhttp3.Protocol.HTTP_1_1)
                .code(HTTPS_REQUIRED_CODE)
                .message("HTTPS required for paired server")
                .body(
                    "{\"detail\":\"${appString(R.string.api_https_required)}\"}"
                        .toResponseBody("application/json".toMediaType())
                )
                .build()
        }
        return try {
            identityVerifier.requireIdentity(url, pinned, credentialsStore?.serverInstanceId())
            null
        } catch (mismatch: ServerIdentityMismatchException) {
            Response.Builder()
                .request(request)
                .protocol(okhttp3.Protocol.HTTP_1_1)
                .code(IDENTITY_MISMATCH_CODE)
                .message("Server identity not proven")
                .body(
                    """{"detail":"${appString(R.string.identity_api_detail, mismatch.message?.replace("\"", "'").orEmpty()).replace("\"", "'")}"}"""
                        .toResponseBody("application/json".toMediaType())
                )
                .build()
        }
    }

    /** Forget verified identities: the next request proves the server again. */
    fun forgetVerifiedIdentities() = identityVerifier.forget()

    private fun sessionChangedResponse(request: Request): Response = Response.Builder()
        .request(request)
        .protocol(okhttp3.Protocol.HTTP_1_1)
        .code(409)
        .message("Device session changed")
        .body("{\"detail\":\"Device session changed\"}".toResponseBody("application/json".toMediaType()))
        .build()

    /**
     * The token refresh waits as long as other API calls. The server replaces the refresh
     * token when it answers; giving up first (it took 23 s on a busy disk, against 15 s
     * here) left the app with a token the server had already replaced.
     */
    private val refreshOkHttpClient by lazy {
        bareOkHttpClient.newBuilder().readTimeout(60, TimeUnit.SECONDS).build()
    }

    /**
     * Ends a device session on the server, with the refresh token the app is about to forget.
     * Blocking. False when the server did not confirm it: the app signs out all the same.
     */
    fun endDeviceSession(credentials: DeviceSessionCredentials): Boolean {
        val refreshToken = credentials.refreshToken?.takeIf(String::isNotBlank) ?: return false
        val origin = credentials.serverOrigin
        // The token belongs to the server that issued it, never to another one.
        if (!origin.isNullOrBlank() && origin != getOrigin(baseUrl)) return false
        val request = Request.Builder()
            .url("${baseUrl.removeSuffix("/")}/api/auth/devices/logout")
            .post(
                FormBody.Builder()
                    .add("device_id", credentials.deviceId)
                    .add("refresh_token", refreshToken)
                    .build()
            )
            .build()
        return try {
            identityRefusal(request)?.let { it.close(); return false }
            bareOkHttpClient.newCall(request).execute().use { it.isSuccessful }
        } catch (_: IOException) {
            false
        }
    }

    private val bareOkHttpClient by lazy {
        OkHttpClient.Builder()
            .connectTimeout(15, TimeUnit.SECONDS)
            .readTimeout(15, TimeUnit.SECONDS)
            .addInterceptor(ServerCompat.interceptor)
            .connectionPool(connectionPool)
            .applyConnectionSecurity()
            .applyPerformanceMonitor()
            .build()
    }

    /** Close every open connection: the next request handshakes again under the current policy. */
    fun resetConnections() = connectionPool.evictAll()

    @Volatile
    private var lastRefreshFailedAt = 0L

    private fun responseCount(response: Response): Int {
        var count = 1
        var prior = response.priorResponse
        while (prior != null) {
            count++
            prior = prior.priorResponse
        }
        return count
    }

    private fun tokenAuthenticator(expectedSessionIdentity: String?): Authenticator = Authenticator { _: Route?, response ->
        val store = credentialsStore ?: return@Authenticator null
        if (expectedSessionIdentity != null && store.getSessionIdentity() != expectedSessionIdentity) {
            return@Authenticator null
        }
        if (responseCount(response) >= 3) return@Authenticator null

        val currentBaseHttpUrl = baseUrl.toHttpUrlOrNull()
        // A request the local route carried is for this same server.
        val onLocalRoute = localRoute.carries(response.request.url)
        if (currentBaseHttpUrl == null || (!onLocalRoute && (
            response.request.url.host != currentBaseHttpUrl.host ||
                response.request.url.port != currentBaseHttpUrl.port
            ))
        ) return@Authenticator null

        val initialCredentials = if (expectedSessionIdentity == null) null else {
            store.getSessionCredentials(expectedSessionIdentity) ?: return@Authenticator null
        }
        val storedOrigin = initialCredentials?.serverOrigin ?: store.getServerOrigin()
        if (!storedOrigin.isNullOrBlank() && storedOrigin != getOrigin(baseUrl)) return@Authenticator null

        if (response.request.url.encodedPath.contains("/auth/devices/refresh")) {
            if (expectedSessionIdentity == null) store.clearCredentials()
            else store.clearCredentialsIfSession(expectedSessionIdentity)
            return@Authenticator null
        }

        synchronized(tokenRefreshLock) {
            if (expectedSessionIdentity != null && store.getSessionIdentity() != expectedSessionIdentity) {
                return@synchronized null
            }
            val credentials = if (expectedSessionIdentity == null) null else {
                store.getSessionCredentials(expectedSessionIdentity) ?: return@synchronized null
            }
            val deviceId = credentials?.deviceId ?: store.getDeviceId() ?: return@synchronized null
            val refreshToken = credentials?.refreshToken ?: store.getRefreshToken() ?: return@synchronized null
            val currentToken = credentials?.accessToken ?: store.getAccessToken()
            val requestToken = response.request.header("Authorization")?.removePrefix("Bearer ")?.trim()

            if (currentToken != null && currentToken != requestToken) {
                return@synchronized response.request.newBuilder()
                    .header("Authorization", "Bearer $currentToken")
                    .build()
            }
            if (System.currentTimeMillis() - lastRefreshFailedAt < 10_000L) return@synchronized null
            if (identityRefusal(response.request) != null) return@synchronized null

            val refreshRequest = Request.Builder()
                .url("${baseUrl.removeSuffix("/")}/api/auth/devices/refresh")
                .post(
                    FormBody.Builder()
                        .add("device_id", deviceId)
                        .add("refresh_token", refreshToken)
                        .build()
                )
                .build()

            try {
                // Closed on every path: a refused refresh left its connection leaked.
                refreshOkHttpClient.newCall(refreshRequest).execute().use { refreshResponse ->
                if (refreshResponse.isSuccessful) {
                    val body = refreshResponse.body?.string() ?: ""
                    val parsed = json.decodeFromString<com.iris.app.data.model.DeviceRefreshResponse>(
                        json.parseToJsonElement(body).toString()
                    )
                    val replaced = if (expectedSessionIdentity == null) {
                        store.replaceTokensAtomically(parsed.accessToken, parsed.refreshToken, parsed.expiresIn)
                        true
                    } else {
                        store.replaceTokensAtomicallyForSession(
                            expectedSessionIdentity,
                            parsed.accessToken,
                            parsed.refreshToken,
                            parsed.expiresIn
                        )
                    }
                    if (!replaced) return@synchronized null
                    lastRefreshFailedAt = 0L
                    return@synchronized response.request.newBuilder()
                        .header("Authorization", "Bearer ${parsed.accessToken}")
                        .build()
                }
                if (refreshResponse.code == 401) {
                    if (expectedSessionIdentity == null) store.clearCredentials()
                    else store.clearCredentialsIfSession(expectedSessionIdentity)
                } else {
                    lastRefreshFailedAt = System.currentTimeMillis()
                }
                null
                }
            } catch (_: Exception) {
                lastRefreshFailedAt = System.currentTimeMillis()
                null
            }
        }
    }

    private fun createOkHttpClient(expectedSessionIdentity: String?): OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(60, TimeUnit.SECONDS)
        .writeTimeout(60, TimeUnit.SECONDS)
        .followRedirects(false)
        .followSslRedirects(false)
        .addInterceptor(ServerCompat.interceptor)
        .addInterceptor(authInterceptor(expectedSessionIdentity))
        .addInterceptor(browsingTimeoutInterceptor)
        .addInterceptor(safeLoggingInterceptor)
        .addInterceptor(localRouteInterceptor)
        .authenticator(tokenAuthenticator(expectedSessionIdentity))
        // Keep the same request concurrency limit as the browsing client.
        .dispatcher(Dispatcher().apply { maxRequestsPerHost = 16 })
        .connectionPool(connectionPool)
        .applyConnectionSecurity()
        .applyPerformanceMonitor()
        .build()

    private val okHttpClient = createOkHttpClient(expectedSessionIdentity = null)

    val authenticatedOkHttpClient: OkHttpClient
        get() = okHttpClient

    @Volatile
    private var cachedService: IrisApiService? = null
    @Volatile
    private var cachedServiceSessionIdentity: String? = null

    private data class BoundServiceCache(
        val baseUrl: String,
        val sessionIdentity: String,
        val service: IrisApiService
    )

    @Volatile
    private var cachedBoundService: BoundServiceCache? = null

    val apiService: IrisApiService
        get() {
            val sessionIdentity = credentialsStore?.getSessionIdentity()
            val current = cachedService
            if (current != null && cachedServiceSessionIdentity == sessionIdentity) return current
            return synchronized(this) {
                if (cachedService != null && cachedServiceSessionIdentity == sessionIdentity) {
                    cachedService!!
                } else {
                    createService(sessionIdentity).also {
                        cachedService = it
                        cachedServiceSessionIdentity = sessionIdentity
                    }
                }
            }
        }

    /**
     * API facade for one immutable credential session. If the session changes
     * before a request reaches OkHttp, that request is rejected locally rather
     * than being sent with the next account's token.
     */
    fun apiServiceForSession(sessionIdentity: String): IrisApiService {
        require(sessionIdentity.isNotBlank()) { "A session identity is required" }
        val cached = cachedBoundService
        if (cached?.baseUrl == baseUrl && cached.sessionIdentity == sessionIdentity) return cached.service
        return synchronized(this) {
            val current = cachedBoundService
            if (current?.baseUrl == baseUrl && current.sessionIdentity == sessionIdentity) {
                current.service
            } else {
                createService(sessionIdentity).also {
                    cachedBoundService = BoundServiceCache(baseUrl, sessionIdentity, it)
                }
            }
        }
    }

    fun updateBaseUrl(newUrl: String) {
        val normalized = normalizeBaseUrl(newUrl)
        if (normalized != baseUrl) {
            synchronized(this) {
                val oldOrigin = getOrigin(baseUrl)
                val newOrigin = getOrigin(normalized)
                if (oldOrigin.isNotBlank() && newOrigin.isNotBlank() && oldOrigin != newOrigin) {
                    val storedOrigin = credentialsStore?.getServerOrigin()
                    if (!storedOrigin.isNullOrBlank() && storedOrigin != newOrigin) {
                        credentialsStore.clearCredentials()
                    }
                }
                baseUrl = normalized
                // The local address was proven for the previous server.
                localRoute.turnOff()
                cachedService = null
                cachedServiceSessionIdentity = null
                cachedBoundService = null
            }
        }
    }

    private fun createService(expectedSessionIdentity: String? = null): IrisApiService {
        val contentType = "application/json".toMediaType()
        return Retrofit.Builder()
            .baseUrl(baseUrl)
            .client(if (expectedSessionIdentity == null) okHttpClient else createOkHttpClient(expectedSessionIdentity))
            .addConverterFactory(json.asConverterFactory(contentType))
            .build()
            .create(IrisApiService::class.java)
    }

    private fun OkHttpClient.Builder.applyConnectionSecurity(): OkHttpClient.Builder =
        connectionSecurity.apply(this)

    private fun OkHttpClient.Builder.applyPerformanceMonitor(): OkHttpClient.Builder = apply {
        performanceMonitor?.let { eventListenerFactory(IrisPerformanceEventListener.factory(it)) }
    }

    fun resolveMediaUrl(path: String?): String {
        if (path.isNullOrBlank()) return ""
        val normalized = path.trim().trimStart('/')
        val encodedSegments = normalized.split('/').joinToString("/") {
            URLEncoder.encode(it, StandardCharsets.UTF_8.name()).replace("+", "%20")
        }
        return "${baseUrl.removeSuffix("/")}/media/$encodedSegments"
    }

    fun resolveThumbnailUrl(thumbnailPath: String?): String {
        if (thumbnailPath.isNullOrBlank()) return ""
        if (thumbnailPath.startsWith("http://") || thumbnailPath.startsWith("https://")) {
            return thumbnailPath
        }
        val cleanPath = thumbnailPath.trim().trimStart('/')
        return "${baseUrl.removeSuffix("/")}/$cleanPath"
    }

    fun resolveFaceThumbnailUrl(faceId: Int): String {
        return "${baseUrl.removeSuffix("/")}/api/faces/$faceId/thumb"
    }

    companion object {
        /** Searches answered without a model: they fail as promptly as any other request. */
        private val WORD_SEARCHES = listOf("/words", "/filename", "/random", "/facets", "/warm")
        /** The local answer when a server did not prove its identity ("misdirected request"). */
        const val IDENTITY_MISMATCH_CODE = 421
        /** A paired identity cannot protect credentials sent over cleartext HTTP. */
        const val HTTPS_REQUIRED_CODE = 426
        /** A local address answers at once or not at all; waiting longer only delays the fallback. */
        const val LOCAL_CONNECT_TIMEOUT_SECONDS = 3L
        /**
         * How every server response is decoded. Exposed so tests assert against
         * the real configuration instead of a copy that can drift from it —
         * `coerceInputValues` in particular is what lets a null from the server
         * fall back to a model's default rather than failing the whole response.
         */
        val RESPONSE_JSON = Json {
            ignoreUnknownKeys = true
            isLenient = true
            coerceInputValues = true
        }

        fun normalizeBaseUrl(url: String): String {
            var trimmed = url.trim()
            if (trimmed.isBlank()) return "http://127.0.0.1:8000/"
            if (!trimmed.startsWith("http://") && !trimmed.startsWith("https://")) {
                trimmed = "http://$trimmed"
            }
            if (!trimmed.endsWith("/")) {
                trimmed = "$trimmed/"
            }
            return trimmed
        }

        fun getOrigin(url: String): String {
            val httpUrl = url.toHttpUrlOrNull() ?: return ""
            return "${httpUrl.scheme}://${httpUrl.host}:${httpUrl.port}"
        }
    }
}
