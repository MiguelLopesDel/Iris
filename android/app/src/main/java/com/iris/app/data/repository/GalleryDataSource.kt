package com.iris.app.data.repository

import com.iris.app.data.catalog.MediaCatalog
import com.iris.app.data.local.DeviceGalleryPage
import com.iris.app.data.local.DeviceGalleryReader
import com.iris.app.data.model.HealthResponse
import com.iris.app.data.model.LocalUploadJob
import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.OnThisDayResponse
import com.iris.app.data.model.RecognizedMedia
import com.iris.app.data.model.RecordsResponse
import com.iris.app.data.model.ServerInfo
import com.iris.app.data.model.TimelineResponse
import com.iris.app.data.remote.security.ConnectionMessages
import com.iris.app.data.remote.security.ConnectionProblem
import com.iris.app.data.remote.security.ServerOrigin
import java.time.LocalDate
import kotlinx.coroutines.flow.StateFlow

/** Narrow account/server boundary needed by [com.iris.app.ui.screens.gallery.GalleryViewModel]. */
interface GalleryAccountSource {
    val sessionIdentity: StateFlow<String?>
    val accountIdentity: StateFlow<String?>
    val serverReplaced: StateFlow<Boolean>
    fun hasValidCredentials(): Boolean
    fun offlineReason(failure: Throwable?): String?
    suspend fun checkServerHealth(): Result<HealthResponse>
    suspend fun getServerInfo(): Result<ServerInfo>
    suspend fun getOnThisDay(date: LocalDate): Result<OnThisDayResponse>
    suspend fun getUploadQueue(): List<LocalUploadJob>
    suspend fun getRecognizedMedia(): List<RecognizedMedia>
}

class IrisGalleryAccountSource(private val repository: IrisRepository) : GalleryAccountSource {
    override val sessionIdentity: StateFlow<String?> get() = repository.credentialsStore.sessionIdentity
    override val accountIdentity: StateFlow<String?> get() = repository.credentialsStore.accountIdentity
    override val serverReplaced: StateFlow<Boolean> get() = repository.credentialsStore.serverReplaced
    override fun hasValidCredentials(): Boolean = repository.credentialsStore.hasValidCredentials()
    override fun offlineReason(failure: Throwable?): String? {
        val origin = ServerOrigin.of(repository.apiClient.baseUrl) ?: return null
        val problem = failure?.let {
            ConnectionProblem.from(it, origin, repository.apiClient.connectionSecurity)
        }
        return problem?.let(ConnectionMessages::describe)
    }

    override suspend fun checkServerHealth(): Result<HealthResponse> = repository.checkServerHealth()
    override suspend fun getServerInfo(): Result<ServerInfo> = repository.getServerInfo()
    override suspend fun getOnThisDay(date: LocalDate): Result<OnThisDayResponse> = repository.getOnThisDay(date)
    override suspend fun getUploadQueue(): List<LocalUploadJob> = repository.getUploadQueue()
    override suspend fun getRecognizedMedia(): List<RecognizedMedia> = repository.getRecognizedMedia()
}

/** Data boundary for the unified device-and-server gallery. */
interface GalleryDataSource {
    suspend fun devicePage(page: Int, pageSize: Int, mediaType: String): DeviceGalleryPage
    suspend fun devicePage(
        page: Int,
        pageSize: Int,
        mediaType: String,
        knownTotal: Int?,
    ): DeviceGalleryPage = devicePage(page, pageSize, mediaType)

    /** [limit] of the phone's items from position [offset], newest first; empty without permission. */
    suspend fun deviceSlice(offset: Int, limit: Int, mediaType: String): List<MediaRecord>

    /** How many of the phone's items have a date after [seconds]. */
    suspend fun deviceNewerThan(seconds: Double, mediaType: String): Int
    suspend fun serverPage(page: Int, pageSize: Int, mediaType: String): Result<RecordsResponse>

    /** The server's items per month, each with where it starts in [serverPage]'s order. */
    suspend fun serverTimeline(mediaType: String): Result<TimelineResponse>
    suspend fun cachedRecords(offset: Int, limit: Int, mediaType: String): List<MediaRecord>
    suspend fun cachedCount(mediaType: String): Int
    suspend fun activateSession(sessionKey: String)
    suspend fun remember(records: List<MediaRecord>, sessionKey: String, isSessionCurrent: () -> Boolean)
    suspend fun clear()
}

/** Production adapter joining the existing server, MediaStore, and mirror stores. */
class DefaultGalleryDataSource(
    private val serverRepository: IrisRepository,
    private val catalog: MediaCatalog,
    private val deviceGalleryReader: DeviceGalleryReader,
) : GalleryDataSource {
    override suspend fun devicePage(page: Int, pageSize: Int, mediaType: String): DeviceGalleryPage =
        deviceGalleryReader.page(page, pageSize, mediaType)

    override suspend fun devicePage(
        page: Int,
        pageSize: Int,
        mediaType: String,
        knownTotal: Int?,
    ): DeviceGalleryPage = deviceGalleryReader.page(page, pageSize, mediaType, knownTotal)

    override suspend fun deviceSlice(offset: Int, limit: Int, mediaType: String): List<MediaRecord> =
        deviceGalleryReader.slice(offset, limit, mediaType)

    override suspend fun deviceNewerThan(seconds: Double, mediaType: String): Int =
        deviceGalleryReader.countNewerThan(seconds, mediaType)

    override suspend fun serverPage(
        page: Int,
        pageSize: Int,
        mediaType: String,
    ): Result<RecordsResponse> = serverRepository.getRecords(
        page = page,
        perPage = pageSize,
        sortBy = "data",
        mediaType = mediaType,
    )

    override suspend fun serverTimeline(mediaType: String): Result<TimelineResponse> =
        serverRepository.getTimeline(mediaType)

    override suspend fun cachedRecords(offset: Int, limit: Int, mediaType: String): List<MediaRecord> =
        catalog.cached(offset = offset, limit = limit, mediaType = mediaType)

    override suspend fun cachedCount(mediaType: String): Int = catalog.cachedCount(mediaType)

    override suspend fun activateSession(sessionKey: String) = catalog.activateSession(sessionKey)

    override suspend fun remember(
        records: List<MediaRecord>,
        sessionKey: String,
        isSessionCurrent: () -> Boolean,
    ) = catalog.remember(records, sessionKey, isSessionCurrent)

    override suspend fun clear() = catalog.clear()
}
