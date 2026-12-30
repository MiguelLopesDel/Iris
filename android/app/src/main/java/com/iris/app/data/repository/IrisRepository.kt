package com.iris.app.data.repository

import com.iris.app.R
import com.iris.app.data.local.DeviceCredentialsStore
import com.iris.app.data.local.UploadDatabaseHelper
import com.iris.app.data.model.ownMembership
import com.iris.app.data.model.DeviceLoginResponse
import com.iris.app.data.model.IrisCollection
import com.iris.app.data.model.IrisConcept
import com.iris.app.data.model.LocalUploadJob
import com.iris.app.data.model.SyncRun
import com.iris.app.data.sync.ServerSpeedTest
import com.iris.app.data.model.UploadJobState
import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.MediaScanPolicy
import com.iris.app.data.model.Person
import com.iris.app.data.model.PersonMediaResponse
import com.iris.app.data.model.RecordMetadataResponse
import com.iris.app.data.model.RecordsResponse
import com.iris.app.data.model.SearchResponse
import com.iris.app.data.model.ServerInfo
import com.iris.app.data.model.AddSpaceItemRequest
import com.iris.app.data.model.AddSpaceItemResponse
import com.iris.app.data.model.CreateSpaceRequest
import com.iris.app.data.model.SaveSpaceItemResponse
import com.iris.app.data.model.SpaceAlbum
import com.iris.app.data.model.SpaceItemsResponse
import com.iris.app.data.model.SpaceSearchResponse
import com.iris.app.data.model.SpaceMember
import com.iris.app.data.model.SpaceSummary
import com.iris.app.ui.text.appString
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MediaType.Companion.toMediaTypeOrNull
import okhttp3.MultipartBody
import okhttp3.RequestBody.Companion.toRequestBody
import retrofit2.HttpException
import com.iris.app.data.remote.IrisApiClient
import com.iris.app.data.remote.SessionServerCheck
import com.iris.app.data.sync.ChangeFeedSyncManager
import com.iris.app.data.sync.MediaStoreScanner
import com.iris.app.data.sync.SyncQueueCoordinator
import com.iris.app.data.sync.AccountSyncSession
import com.iris.app.data.sync.SyncUploadManager
import com.iris.app.data.model.mergeCollectionIds
import com.iris.app.performance.Metric
import com.iris.app.performance.PerformanceMonitor
import java.util.concurrent.atomic.AtomicBoolean

import kotlin.coroutines.cancellation.CancellationException

inline fun <T, R> T.runCatchingCancellable(block: T.() -> R): Result<R> {
    return try {
        Result.success(block())
    } catch (e: CancellationException) {
        throw e
    } catch (e: Throwable) {
        Result.failure(e)
    }
}

class IrisRepository(
    val apiClient: IrisApiClient,
    val credentialsStore: DeviceCredentialsStore,
    val dbHelper: UploadDatabaseHelper,
    val uploadManager: SyncUploadManager,
    val mediaScanner: MediaStoreScanner,
    val changeFeedSync: ChangeFeedSyncManager,
    private val performanceMonitor: PerformanceMonitor? = null,
) {
    suspend fun deviceLogin(
        username: String,
        password: String,
        deviceName: String
    ): Result<DeviceLoginResponse> = serverCall {
        // serverCall shows the server's own message, such as how long to wait
        // after too many attempts, instead of a bare "HTTP 429".
        val response = apiClient.apiService.deviceLogin(
            username = username,
            password = password,
            deviceName = deviceName,
            platform = "android"
        )
        credentialsStore.saveSession(
            deviceId = response.deviceId,
            accessToken = response.accessToken,
            refreshToken = response.refreshToken,
            expiresInSeconds = response.expiresIn,
            username = username,
            serverOrigin = IrisApiClient.getOrigin(apiClient.baseUrl),
            userId = response.user?.id
        )
        response
    }

    /** Signs out at once here; the server is told in the background, and may be out of reach. */
    fun logoutDevice() {
        val ended = credentialsStore.sessionIdentity.value?.let(credentialsStore::getSessionCredentials)
        credentialsStore.clearCredentials()
        if (ended != null) {
            CoroutineScope(Dispatchers.IO).launch { apiClient.endDeviceSession(ended) }
        }
    }

    suspend fun getUploadQueue(): List<LocalUploadJob> {
        val accountKey = credentialsStore.accountIdentity.value ?: return emptyList()
        return getUploadQueue(accountKey)
    }

    /** Reads only the requested account's queue, and refuses stale UI work after an account switch. */
    suspend fun getUploadQueue(expectedAccountIdentity: String): List<LocalUploadJob> {
        if (credentialsStore.accountIdentity.value != expectedAccountIdentity) return emptyList()
        return dbHelper.getAllJobs(expectedAccountIdentity)
    }

    /** Indexed single-row lookup for one local URI, avoiding full-table reads in detail views. */
    suspend fun getUploadJobForUri(expectedAccountIdentity: String, localUri: String): LocalUploadJob? {
        if (credentialsStore.accountIdentity.value != expectedAccountIdentity) return null
        return dbHelper.getJobByLocalUri(expectedAccountIdentity, localUri)
    }

    /**
     * Resolves the backup status of one device URI using both upload jobs and
     * recognized-media matches, matching the gallery badge's [MediaOriginIndex] rules.
     */
    suspend fun getDeviceBackupState(
        expectedAccountIdentity: String,
        localUri: String,
    ): com.iris.app.data.local.DeviceBackupState? {
        if (credentialsStore.accountIdentity.value != expectedAccountIdentity) return null
        val jobs = dbHelper.getJobsByLocalUri(expectedAccountIdentity, localUri)
        val recognized = dbHelper.getRecognizedMediaByLocalUri(expectedAccountIdentity, localUri)
        if (credentialsStore.accountIdentity.value != expectedAccountIdentity) return null
        return com.iris.app.data.local.DeviceBackupState.of(localUri, jobs, recognized)
    }

    /** Indexed lookup of a device URI matching [sha256] for the active account. */
    suspend fun findLocalUriBySha256(sha256: String): String? {
        val accountKey = credentialsStore.accountIdentity.value ?: return null
        return dbHelper.findLocalUriBySha256(accountKey, sha256)
    }

    /** The phone's media recognized apart from the backup; see [com.iris.app.data.sync.MediaRecognizer]. */
    suspend fun getRecognizedMedia(): List<com.iris.app.data.model.RecognizedMedia> {
        val accountKey = credentialsStore.accountIdentity.value ?: return emptyList()
        return dbHelper.getRecognizedMedia(accountKey)
    }

    /** Newest jobs only: the screen shows a window, never the whole queue. */
    suspend fun getRecentUploadJobs(limit: Int): List<LocalUploadJob> {
        val accountKey = credentialsStore.accountIdentity.value ?: return emptyList()
        return dbHelper.getRecentJobs(accountKey, limit)
    }

    suspend fun getFailedUploadJobs(limit: Int): List<LocalUploadJob> {
        val accountKey = credentialsStore.accountIdentity.value ?: return emptyList()
        return dbHelper.getFailedJobs(accountKey, limit)
    }

    suspend fun countRetryableUploads(): Int {
        val accountKey = credentialsStore.accountIdentity.value ?: return 0
        return dbHelper.countRetryableFailures(accountKey)
    }

    /** Offers the failed uploads again; returns how many went back to the queue. */
    suspend fun retryFailedUploads(): Int {
        val accountKey = credentialsStore.accountIdentity.value ?: return 0
        return dbHelper.requeueFailures(accountKey)
    }

    suspend fun getUploadQueueCounts(): Map<UploadJobState, Int> {
        val accountKey = credentialsStore.accountIdentity.value ?: return emptyMap()
        return dbHelper.countsByState(accountKey)
    }

    suspend fun getRemainingUploadBytes(): Long {
        val accountKey = credentialsStore.accountIdentity.value ?: return 0L
        return dbHelper.remainingUploadBytes(accountKey)
    }

    suspend fun getRecentSyncRuns(limit: Int): List<SyncRun> {
        val accountKey = credentialsStore.accountIdentity.value ?: return emptyList()
        return dbHelper.recentSyncRuns(accountKey, limit)
    }

    /** Measures this device's path to the server; see [ServerSpeedTest]. */
    suspend fun runServerSpeedTest(
        onResult: (ServerSpeedTest.Result) -> Unit
    ): Result<List<ServerSpeedTest.Result>> = runCatchingCancellable {
        val sessionIdentity = credentialsStore.sessionIdentity.value
            ?: error(appString(R.string.repo_login_before_speed))
        ServerSpeedTest().run(apiClient.apiServiceForSession(sessionIdentity), onResult)
    }

    suspend fun getUnassignedPendingUploadCount(): Int =
        if (credentialsStore.accountIdentity.value == null) 0 else dbHelper.countUnassignedPendingJobs()

    suspend fun triggerSync(policy: MediaScanPolicy = MediaScanPolicy()): Result<Int> = runCatchingCancellable {
        val syncStartedAtNanos = System.nanoTime()
        val firstUploadMetricRecorded = AtomicBoolean(false)
        val onFirstUploadJobClaimed = {
            if (firstUploadMetricRecorded.compareAndSet(false, true)) {
                performanceMonitor?.record(
                    Metric.SyncFirstUploadJobStart,
                    (System.nanoTime() - syncStartedAtNanos) / 1_000_000.0
                )
            }
        }
        val sessionIdentity = credentialsStore.sessionIdentity.value
            ?: error(appString(R.string.repo_login_before_sync))
        val accountKey = credentialsStore.accountIdentity.value
            ?: error(appString(R.string.repo_account_unknown))
        val syncSession = AccountSyncSession(sessionIdentity, accountKey)
        val isSessionCurrent = {
            syncSession.matches(
                credentialsStore.sessionIdentity.value,
                credentialsStore.accountIdentity.value
            )
        }
        val syncResult = SyncQueueCoordinator.scanAndDrain(
            scanAndEnqueue = { onNewJobEnqueued ->
                mediaScanner.scanAndEnqueueNewMedia(
                    accountKey = accountKey,
                    policy = policy,
                    isSessionCurrent = isSessionCurrent,
                    onNewJobEnqueued = onNewJobEnqueued,
                )
            },
            drainQueue = { workSignal ->
                uploadManager.processQueue(
                    accountKey = accountKey,
                    sessionIdentity = sessionIdentity,
                    workSignal = workSignal,
                    isSessionCurrent = isSessionCurrent,
                    onFirstUploadJobClaimed = onFirstUploadJobClaimed,
                )
            },
        )
        check(syncResult.queueCompleted) {
            appString(R.string.repo_upload_incomplete)
        }
        changeFeedSync.syncChanges(accountKey, sessionIdentity, isSessionCurrent)
        syncResult.scanResult
    }

    /**
     * Probes /healthz and checks that a saved session still belongs to the
     * installation answering (see [SessionServerCheck]). A session made on
     * another installation is ended here, for every caller at once.
     */
    suspend fun checkServerHealth(): Result<com.iris.app.data.model.HealthResponse> = runCatchingCancellable {
        apiClient.apiService.getHealth().also { health ->
            if (credentialsStore.sessionIdentity.value == null) return@also
            when (SessionServerCheck.verdict(health, credentialsStore.serverInstanceId())) {
                SessionServerCheck.Verdict.SAME -> Unit
                SessionServerCheck.Verdict.RECORD -> health.instanceId?.let(credentialsStore::rememberServerInstance)
                SessionServerCheck.Verdict.REPLACED -> credentialsStore.signOutBecauseServerReplaced()
            }
        }
    }

    suspend fun getServerInfo(): Result<ServerInfo> = runCatchingCancellable {
        apiClient.apiService.getInfo()
    }

    suspend fun getRecords(
        page: Int = 1,
        perPage: Int = 24,
        sortBy: String = "importacao",
        sortAsc: Int = 0,
        mediaType: String = "all",
        collectionIds: String = "",
        conceptIds: String = "",
        album: String = "",
        filters: Map<String, String> = emptyMap()
    ): Result<RecordsResponse> = runCatchingCancellable {
        val safePage = maxOf(1, page)
        val safePerPage = perPage.coerceIn(12, 500)
        val merged = mergeCollectionIds(collectionIds, filters)
        apiClient.apiService.getRecords(
            page = safePage,
            perPage = safePerPage,
            sortBy = sortBy,
            sortAsc = sortAsc,
            mediaType = mediaType,
            collectionIds = merged.first,
            conceptIds = conceptIds,
            album = album,
            filters = merged.second
        )
    }

    /** Years, places and origins the search filters offer, each with its size. */
    suspend fun getSearchFacets(): Result<com.iris.app.data.model.SearchFacets> =
        runCatchingCancellable { apiClient.apiService.getSearchFacets() }

    /** The albums the library makes by itself (Câmera, Vídeos, Favoritos...), with size and cover. */
    suspend fun getSmartAlbums(): Result<List<com.iris.app.data.model.SmartAlbum>> =
        runCatchingCancellable { apiClient.apiService.getSmartAlbums().albums }

    /** One page of a smart album, newest first. */
    suspend fun getSmartAlbumPage(key: String, page: Int = 1, perPage: Int = 60): Result<RecordsResponse> =
        getRecords(page = page, perPage = perPage, sortBy = "data", album = key)

    /** One page of the items Iris tagged with [subject], newest first. */
    suspend fun getSubjectPage(subject: String, page: Int = 1): Result<RecordsResponse> =
        getRecords(page = page, perPage = 60, sortBy = "data", filters = mapOf("subject" to subject)).mapCatching {
            // An older server ignores the filter and answers with the whole library.
            if (it.subject == null) throw ServerTooOldException()
            it
        }

    /** One page of what was taken from [from] to [to] (ISO days, both included), in the order it was taken. */
    suspend fun getDaysPage(from: String, to: String, page: Int = 1): Result<RecordsResponse> = getRecords(
        page = page, perPage = 60, sortBy = "data", sortAsc = 1, filters = mapOf("date_from" to from, "date_to" to to)
    )

    suspend fun getRecordDetail(idx: Int, dbId: Int? = null): Result<MediaRecord> = runCatchingCancellable {
        apiClient.apiService.getRecordDetail(idx, dbId)
    }

    /** Earlier years' media from [date], the phone's own day (the server's may differ). */
    suspend fun getOnThisDay(date: java.time.LocalDate): Result<com.iris.app.data.model.OnThisDayResponse> =
        runCatchingCancellable { apiClient.apiService.getOnThisDay(date.toString()) }

    suspend fun getTimeline(mediaType: String = "all"): Result<com.iris.app.data.model.TimelineResponse> =
        runCatchingCancellable { apiClient.apiService.getTimeline(mediaType) }

    suspend fun setFavorite(idx: Int, favorite: Boolean): Result<Unit> = runCatchingCancellable {
        apiClient.apiService.setFavorite(idx, favorite)
        Unit
    }

    suspend fun getDocumentKinds(): Result<com.iris.app.data.model.DocumentKinds> =
        runCatchingCancellable { apiClient.apiService.getDocumentKinds() }

    suspend fun getDocumentsPage(kind: String, page: Int = 1): Result<RecordsResponse> =
        runCatchingCancellable { apiClient.apiService.getDocuments(kind, page) }

    suspend fun getTrash(before: Int? = null): Result<com.iris.app.data.model.TrashPage> =
        runCatchingCancellable { apiClient.apiService.getTrash(before) }

    /** Puts trashed items back in the library; returns the ids that came back. */
    suspend fun restoreTrash(ids: List<Int>): Result<List<Int>> = runCatchingCancellable {
        apiClient.apiService.restoreTrash(com.iris.app.data.model.RestoreTrashRequest(ids)).restored
    }

    /** Moves items to the server's trash (restorable from the web for a while); returns how many moved. */
    suspend fun moveToTrash(dbIds: List<Int>): Result<Int> = runCatchingCancellable {
        val moved = apiClient.apiService.moveToTrash(dbIds.joinToString(",")).moved
        check(moved > 0) { "Nothing was moved to the trash" }
        moved
    }

    suspend fun setCollectionCover(collectionId: Int, dbId: Int): Result<Unit> = runCatchingCancellable {
        apiClient.apiService.setCollectionCover(collectionId, dbId)
        Unit
    }

    /** Adds items to one of the person's albums; how many were not in it yet. */
    suspend fun addToCollection(collectionId: Int, dbIds: List<Int>): Result<Int> = runCatchingCancellable {
        apiClient.apiService.addCollectionMembers(collectionId, dbIds.joinToString(",")).added
    }

    suspend fun removeFromCollection(collectionId: Int, dbIds: List<Int>): Result<Unit> = runCatchingCancellable {
        apiClient.apiService.removeCollectionMembers(collectionId, dbIds.joinToString(","))
        Unit
    }

    suspend fun renameRecord(idx: Int, name: String): Result<Unit> = runCatchingCancellable {
        apiClient.apiService.renameRecord(idx, name)
        Unit
    }

    suspend fun getRecordMetadata(idx: Int, dbId: Int? = null): Result<RecordMetadataResponse> = runCatchingCancellable {
        apiClient.apiService.getRecordMetadata(idx, dbId)
    }

    suspend fun searchText(
        query: String,
        topK: Int = 50,
        threshold: Float = 0.15f,
        balance: Float = 0.5f,
        textBonus: Float = 1.0f,
        lexicalWeight: Float = 0.25f,
        translate: Boolean = true,
        mediaType: String = "all",
        collectionIds: String = "",
        conceptIds: String = "",
        filters: Map<String, String> = emptyMap()
    ): Result<SearchResponse> = runCatchingCancellable {
        val merged = mergeCollectionIds(collectionIds, filters)
        apiClient.apiService.searchText(
            query = query,
            topK = topK,
            threshold = threshold,
            balance = balance,
            textBonus = textBonus,
            lexicalWeight = lexicalWeight,
            translate = translate,
            mediaType = mediaType,
            collectionIds = merged.first,
            conceptIds = conceptIds,
            filters = merged.second
        )
    }

    suspend fun searchWords(
        query: String,
        fields: String = "all",
        topK: Int = 50,
        mediaType: String = "all",
        collectionIds: String = "",
        conceptIds: String = "",
        filters: Map<String, String> = emptyMap()
    ): Result<SearchResponse> = runCatchingCancellable {
        val merged = mergeCollectionIds(collectionIds, filters)
        apiClient.apiService.searchWords(
            query = query,
            fields = fields,
            topK = topK,
            mediaType = mediaType,
            collectionIds = merged.first,
            conceptIds = conceptIds,
            filters = merged.second
        )
    }

    suspend fun searchMeaning(
        query: String,
        strict: Boolean = true,
        topK: Int = 50,
        mediaType: String = "all",
        collectionIds: String = "",
        conceptIds: String = "",
        filters: Map<String, String> = emptyMap()
    ): Result<SearchResponse> = runCatchingCancellable {
        val merged = mergeCollectionIds(collectionIds, filters)
        apiClient.apiService.searchMeaning(
            query = query,
            strict = strict,
            topK = topK,
            mediaType = mediaType,
            collectionIds = merged.first,
            conceptIds = conceptIds,
            filters = merged.second
        )
    }

    suspend fun searchFilename(
        query: String,
        topK: Int = 50,
        mediaType: String = "all",
        collectionIds: String = "",
        conceptIds: String = "",
        filters: Map<String, String> = emptyMap()
    ): Result<SearchResponse> = runCatchingCancellable {
        val merged = mergeCollectionIds(collectionIds, filters)
        apiClient.apiService.searchFilename(
            query = query,
            topK = topK,
            mediaType = mediaType,
            collectionIds = merged.first,
            conceptIds = conceptIds,
            filters = merged.second
        )
    }

    suspend fun searchImage(
        imageBytes: ByteArray,
        filename: String = "query.jpg",
        mimeType: String = "image/jpeg",
        topK: Int = 50,
        threshold: Float = 0.15f,
        balance: Float = 0.5f,
        textBonus: Float = 1.0f,
        lexicalWeight: Float = 0.25f,
        mediaType: String = "all",
    ): Result<SearchResponse> = runCatchingCancellable {
        val textPlain = "text/plain".toMediaType()
        val media = mimeType.toMediaTypeOrNull() ?: "image/jpeg".toMediaType()
        val part = MultipartBody.Part.createFormData("file", filename, imageBytes.toRequestBody(media))
        apiClient.apiService.searchImage(
            file = part,
            topK = topK.toString().toRequestBody(textPlain),
            threshold = threshold.toString().toRequestBody(textPlain),
            balance = balance.toString().toRequestBody(textPlain),
            textBonus = textBonus.toString().toRequestBody(textPlain),
            lexicalWeight = lexicalWeight.toString().toRequestBody(textPlain),
            mediaType = mediaType.toRequestBody(textPlain),
            light = "true".toRequestBody(textPlain),
        )
    }

    suspend fun searchFace(
        imageBytes: ByteArray,
        filename: String = "face.jpg",
        mimeType: String = "image/jpeg",
        topK: Int = 50,
    ): Result<SearchResponse> = runCatchingCancellable {
        val textPlain = "text/plain".toMediaType()
        val media = mimeType.toMediaTypeOrNull() ?: "image/jpeg".toMediaType()
        val part = MultipartBody.Part.createFormData("file", filename, imageBytes.toRequestBody(media))
        apiClient.apiService.searchFace(
            file = part,
            topK = topK.toString().toRequestBody(textPlain),
            light = "true".toRequestBody(textPlain),
        )
    }

    /** [quick] asks for a fast approximate answer, to show while the exact one is worked out. */
    suspend fun searchSimilar(
        idx: Int,
        topK: Int = 30,
        dbId: Int? = null,
        quick: Boolean = false,
    ): Result<SearchResponse> = runCatchingCancellable {
        apiClient.apiService.searchSimilar(
            idx = idx, topK = topK, dbId = dbId, stage = if (quick) "first" else "full",
        )
    }

    /**
     * Tells the server a search is about to be typed, so it starts loading the
     * model now. Only a head start: a failure costs nothing.
     */
    suspend fun warmSearch() {
        runCatchingCancellable { apiClient.apiService.warmSearch() }
    }

    suspend fun searchRandom(count: Int = 24): Result<SearchResponse> = runCatchingCancellable {
        apiClient.apiService.searchRandom(count = count)
    }

    suspend fun getPersons(): Result<List<Person>> = runCatchingCancellable {
        apiClient.apiService.getPersons().persons
    }

    suspend fun getPersonMedia(personId: Int): Result<PersonMediaResponse> = runCatchingCancellable {
        apiClient.apiService.getPersonMedia(personId)
    }

    /** Everyone, people seen in a single photo included: picking who is who needs them all. */
    suspend fun getAllPersons(): Result<List<Person>> = runCatchingCancellable {
        apiClient.apiService.getPersons(includeSingle = true).persons
    }

    /** Creates a person with [name] and returns their id. */
    suspend fun createPerson(name: String): Result<Int> = runCatchingCancellable {
        apiClient.apiService.createPerson(name.trim()).personId ?: error("no person id")
    }

    suspend fun renamePerson(personId: Int, name: String): Result<Unit> = runCatchingCancellable {
        apiClient.apiService.renamePerson(personId, name.trim())
        Unit
    }

    /** Moves everything of [sourceId] into [targetId]; [sourceId] stops existing. */
    suspend fun mergePersons(sourceId: Int, targetId: Int): Result<Unit> = runCatchingCancellable {
        apiClient.apiService.mergePersons(sourceId, targetId)
        Unit
    }

    suspend fun deletePerson(personId: Int): Result<Unit> = runCatchingCancellable {
        apiClient.apiService.deletePerson(personId)
        Unit
    }

    suspend fun getRecordFaces(idx: Int, dbId: Int? = null): Result<List<com.iris.app.data.model.DetectedFace>> = runCatchingCancellable {
        apiClient.apiService.getRecordFaces(idx, dbId).faces
    }

    suspend fun assignFace(faceId: Int, personId: Int): Result<Unit> = runCatchingCancellable {
        apiClient.apiService.assignFace(faceId, personId)
        Unit
    }

    suspend fun rejectFace(faceId: Int): Result<Unit> = runCatchingCancellable {
        apiClient.apiService.rejectFace(faceId)
        Unit
    }

    /** Returns how many media got the mark. */
    suspend fun addPersonMedia(personId: Int, dbIds: List<Int>): Result<Int> = runCatchingCancellable {
        apiClient.apiService.addPersonMedia(personId, com.iris.app.data.model.PersonMediaIdsRequest(dbIds)).count
    }

    /** Returns how many media left the person. */
    suspend fun removePersonMedia(personId: Int, dbIds: List<Int>): Result<Int> = runCatchingCancellable {
        apiClient.apiService.removePersonMedia(personId, com.iris.app.data.model.PersonMediaIdsRequest(dbIds)).count
    }

    /** Makes an album and answers its id. Fails with HTTP 409 when the name is taken. */
    suspend fun createCollection(name: String): Result<Int> = runCatchingCancellable {
        apiClient.apiService.createCollection(name.trim()).collectionId ?: error("album without id")
    }

    suspend fun renameCollection(collectionId: Int, name: String): Result<Unit> = runCatchingCancellable {
        apiClient.apiService.renameCollection(collectionId, name.trim())
        Unit
    }

    /** Removes the album only: its photos stay in the library. */
    suspend fun deleteCollection(collectionId: Int): Result<Unit> = runCatchingCancellable {
        apiClient.apiService.deleteCollection(collectionId)
        Unit
    }

    /** The items with a face like [faceId], closest first, as a list of a single page. */
    suspend fun getSameFacePage(faceId: Int): Result<RecordsResponse> = runCatchingCancellable {
        val found = apiClient.apiService.searchByFace(faceId).results
        RecordsResponse(page = 1, totalPages = 1, total = found.size, records = found)
    }

    suspend fun getDuplicates(threshold: Float): Result<List<com.iris.app.data.model.DuplicateGroup>> =
        runCatchingCancellable { apiClient.apiService.getDuplicates(threshold).groups }

    suspend fun getCollections(): Result<List<IrisCollection>> = runCatchingCancellable {
        apiClient.apiService.getCollections().collections
    }

    suspend fun getCollectionMembers(collectionId: Int): Result<List<MediaRecord>> = runCatchingCancellable {
        val response = apiClient.apiService.getCollectionMembers(collectionId)
        response.records.ifEmpty { response.members }
    }

    suspend fun getCollectionMembersPage(
        collectionId: Int,
        page: Int = 1,
        perPage: Int = 60
    ): Result<RecordsResponse> = getRecords(
        page = page,
        perPage = perPage,
        sortBy = "data",
        collectionIds = collectionId.toString()
    )

    suspend fun getConcepts(): Result<List<IrisConcept>> = runCatchingCancellable {
        apiClient.apiService.getConcepts().concepts
    }

    // ── Shared spaces ────────────────────────────────────────────────────
    // Failures carry the server's own sentence ("O grupo precisa de pelo
    // menos um gestor..."), which says more than an HTTP status code.

    suspend fun getSpaces(): Result<List<SpaceSummary>> = serverCall {
        apiClient.apiService.getSpaces().spaces
    }

    suspend fun createSpace(name: String): Result<SpaceSummary> = serverCall {
        apiClient.apiService.createSpace(CreateSpaceRequest(name.trim())).space
    }

    suspend fun getSpace(spaceId: Int): Result<SpaceSummary> = serverCall {
        apiClient.apiService.getSpace(spaceId).space
    }

    suspend fun getSpaceItems(spaceId: Int, before: Int? = null): Result<SpaceItemsResponse> =
        serverCall { apiClient.apiService.getSpaceItems(spaceId, before = before) }

    suspend fun addToSpace(spaceId: Int, recordDbId: Int): Result<AddSpaceItemResponse> =
        serverCall { apiClient.apiService.addSpaceItem(spaceId, AddSpaceItemRequest(recordDbId)) }

    suspend fun saveSpaceItem(spaceId: Int, itemId: Int): Result<SaveSpaceItemResponse> =
        serverCall { apiClient.apiService.saveSpaceItem(spaceId, itemId) }

    suspend fun removeSpaceItem(spaceId: Int, itemId: Int): Result<Unit> = serverCall {
        val response = apiClient.apiService.removeSpaceItem(spaceId, itemId)
        if (!response.isSuccessful) throw HttpException(response)
    }

    suspend fun searchSpace(spaceId: Int, query: String): Result<SpaceSearchResponse> =
        serverCall { apiClient.apiService.searchSpace(spaceId, query.trim()) }

    suspend fun getSpaceAlbums(spaceId: Int): Result<List<SpaceAlbum>> = serverCall {
        apiClient.apiService.getSpaceAlbums(spaceId).albums
    }

    suspend fun getSpaceAlbumItems(spaceId: Int, albumId: Int, before: Int? = null): Result<SpaceItemsResponse> =
        serverCall { apiClient.apiService.getSpaceAlbumItems(spaceId, albumId, before = before) }

    suspend fun getSpaceMembers(spaceId: Int): Result<List<SpaceMember>> = serverCall {
        apiClient.apiService.getSpaceMembers(spaceId).members
    }

    /** Leave a space: remove your own membership. */
    suspend fun leaveSpace(spaceId: Int): Result<Unit> = serverCall {
        // Already removed (by an admin, or from another device): the goal is
        // reached. first {} threw an English "no element" message instead.
        val me = ownMembership(apiClient.apiService.getSpaceMembers(spaceId).members) ?: return@serverCall
        val response = apiClient.apiService.removeSpaceMember(spaceId, me.userId)
        if (!response.isSuccessful) throw HttpException(response)
    }

    private suspend fun <R> serverCall(block: suspend () -> R): Result<R> = try {
        Result.success(block())
    } catch (e: CancellationException) {
        throw e
    } catch (e: HttpException) {
        Result.failure(IllegalStateException(serverDetail(e) ?: appString(R.string.transfer_server_replied, e.code()), e))
    } catch (e: Throwable) {
        Result.failure(e)
    }

    private fun serverDetail(e: HttpException): String? = try {
        val body = e.response()?.errorBody()?.string().orEmpty()
        IrisApiClient.RESPONSE_JSON.parseToJsonElement(body)
            .jsonObject["detail"]?.jsonPrimitive?.contentOrNull
    } catch (_: Exception) {
        null
    }
}

/** The server does not have what was asked for: it is an earlier version than the app needs for it. */
class ServerTooOldException : Exception("The server does not support this request")
