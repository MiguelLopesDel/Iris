package com.iris.app.ui.screens.gallery

import androidx.lifecycle.ViewModel
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.viewModelScope
import com.iris.app.R
import com.iris.app.data.LibraryChanges
import com.iris.app.data.model.MediaOriginIndex
import com.iris.app.data.sync.DeviceFolders
import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.OnThisDayYear
import com.iris.app.data.model.ServerInfo
import com.iris.app.data.model.CloudConnectionState
import com.iris.app.data.model.CloudSyncStatus
import com.iris.app.data.model.RecordsResponse
import com.iris.app.data.model.TimelineResponse
import com.iris.app.data.remote.security.ConnectionMessages
import com.iris.app.data.remote.security.ConnectionProblem
import com.iris.app.data.remote.security.ServerOrigin
import com.iris.app.data.repository.GalleryAccountSource
import com.iris.app.data.repository.GalleryDataSource
import com.iris.app.data.repository.IrisGalleryAccountSource
import com.iris.app.data.repository.IrisRepository
import com.iris.app.data.repository.ServerSettingsRepository
import com.iris.app.performance.Metric
import com.iris.app.performance.PerformanceMonitor
import com.iris.app.ui.state.isServerUnreachable
import com.iris.app.ui.state.isUnreadableResponse
import com.iris.app.ui.text.appString
import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.collectLatest
import kotlinx.coroutines.flow.drop
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

data class GalleryUiState(
    val records: List<MediaRecord> = emptyList(),
    /** Pre-bucketed date sections computed off the UI thread alongside [records]. */
    val sections: List<DateSection> = emptyList(),
    /** Lookup from [MediaRecord.gridKey] to index in [records], computed off the UI thread. */
    val recordPositions: Map<Any, Int> = emptyMap(),
    val isLoading: Boolean = false,
    val isRefreshing: Boolean = false,
    val error: String? = null,
    /** With error SERVER_OFFLINE: why the server did not answer, in plain words, when that is known. */
    val offlineReason: String? = null,
    val isServerOnline: Boolean? = null,
    val isDeviceLoggedIn: Boolean = false,
    val page: Int = 1,
    val totalPages: Int = 1,
    val totalRecords: Int = 0,
    val mediaType: String = "all",
    /** The library by kind, for the header ("17.258 fotos · 488 vídeos"); empty until the server says. */
    val typeCounts: Map<String, Int> = emptyMap(),
    val serverInfo: ServerInfo? = null,
    val isServerChecking: Boolean = false,
    val cloudSyncStatus: CloudSyncStatus = CloudSyncStatus(),
    val origins: MediaOriginIndex = MediaOriginIndex.EMPTY,
    /** The app ended its session because the server was reinstalled. */
    val serverReplaced: Boolean = false,
    /** The server answers but has no account yet (`setup_required`). */
    val serverNeedsSetup: Boolean = false,
    /** The account's folder selection; device media outside it is marked "not in backup". */
    val backupPolicy: com.iris.app.data.model.MediaScanPolicy? = null,
    val deviceMediaPermissionGranted: Boolean = false,
    val deviceTotalRecords: Int = 0,
    val deviceTotalPages: Int = 1,
    val devicePage: Int = 0,
    val serverTotalPages: Int = 1,
    /** "On this day": earlier years' media from today's date, newest year first. */
    val memories: List<OnThisDayYear> = emptyList(),
    /** The day [memories] are of: the screen may still show them after midnight. */
    val memoriesDay: java.time.LocalDate = java.time.LocalDate.now(),
    /** The server's months, for jumping to one; asked when that panel opens. */
    val timeline: GalleryTimeline = GalleryTimeline(),
    /** Set while the grid shows a place reached by jumping to a month ([GalleryWindow]). */
    val place: GalleryPlace? = null,
    /** Where the grid must be once it has drawn [records]. */
    val landing: GalleryLanding? = null,
    /** The month being opened, as the timeline names it ("2024-06"). */
    val jumpingTo: String? = null,
    /** Said once, then cleared. */
    val notice: String? = null,
) {
    /**
     * The server did not answer the health probe. Ends a pull-to-refresh too:
     * left set, its spinner kept turning and loadNextPage refused to run even
     * after the server came back.
     */
    fun serverUnreachable(reason: String?): GalleryUiState = copy(
        isServerChecking = false,
        isServerOnline = false,
        isRefreshing = false,
        serverInfo = null,
        error = "SERVER_OFFLINE",
        offlineReason = reason,
    )

    /**
     * A page request starts. A first page clears the previous error; a later
     * one keeps it until it succeeds. The grid re-asks for the next page
     * whenever the error changes, so clearing it here and setting it again on
     * failure made a request loop without pause while the server was failing.
     */
    fun loadingPage(page: Int, isRefresh: Boolean): GalleryUiState = copy(
        isLoading = !isRefresh,
        isRefreshing = isRefresh,
        error = if (page == 1) null else error,
    )
}

data class GalleryTimeline(
    val isLoading: Boolean = false,
    val failed: Boolean = false,
    /** Kept while asked again, and when that fails. */
    val answer: TimelineResponse? = null,
)

/** A stretch of the gallery away from its start; its ends are loaded as the grid nears them. */
data class GalleryPlace(
    val hasNewer: Boolean,
    val hasOlder: Boolean,
    val isLoadingNewer: Boolean = false,
    val isLoadingOlder: Boolean = false,
    /** Changes with every stretch loaded, so the grid asks again while it still needs more. */
    val version: Int = 0,
)

/** The item the grid must show. [exact]: at its top; otherwise only so as not to lose its place. */
data class GalleryLanding(
    /** The item's [gridKey]; null for the top of the gallery. */
    val key: Any?,
    val exact: Boolean,
    /** What was at the very top, an item or a day's heading, for a grid that has just been created again. */
    val top: Any? = null,
)

class GalleryViewModel(
    private val accountSource: GalleryAccountSource,
    val performanceMonitor: PerformanceMonitor,
    private val galleryDataSource: GalleryDataSource,
    private val settingsRepository: ServerSettingsRepository? = null,
    /** MediaStore changes ([com.iris.app.data.local.DeviceMediaChanges]); none in tests by default. */
    deviceMediaChanges: kotlinx.coroutines.flow.Flow<Unit> = kotlinx.coroutines.flow.emptyFlow(),
    private val mergeDispatcher: CoroutineDispatcher = Dispatchers.Default,
) : ViewModel() {

    constructor(
        repository: IrisRepository,
        performanceMonitor: PerformanceMonitor,
        galleryDataSource: GalleryDataSource,
        settingsRepository: ServerSettingsRepository? = null,
        deviceMediaChanges: kotlinx.coroutines.flow.Flow<Unit> = kotlinx.coroutines.flow.emptyFlow(),
    ) : this(
        IrisGalleryAccountSource(repository),
        performanceMonitor,
        galleryDataSource,
        settingsRepository,
        deviceMediaChanges,
    )

    /** What the user can check when the server did not answer; null when the failure says nothing useful. */
    private fun offlineReason(failure: Throwable?): String? = accountSource.offlineReason(failure)

    private val _uiState = MutableStateFlow(GalleryUiState())
    val uiState: StateFlow<GalleryUiState> = _uiState.asStateFlow()
    private val recordMerger = GalleryRecordMerger()
    private var firstContentFinish: (() -> Unit)? = null
    private var initialLoadJob: Job? = null
    private var memoriesJob: Job? = null
    private var firstPageLoadJob: Job? = null
    // The page after the loaded ones. A first page (new filter, refresh)
    // cancels it: landing afterwards, it would add the old filter's records.
    private var nextPageLoadJob: Job? = null
    private var devicePageLoadJob: Job? = null
    private var serverRecords: List<MediaRecord> = emptyList()
    private var deviceRecords: List<MediaRecord> = emptyList()
    /** The upload queue as last read; device pages take their hashes from it. */
    private var queueOrigins: MediaOriginIndex = MediaOriginIndex.EMPTY
    private var serverTotalRecords: Int = 0
    private var deviceTotalRecords: Int = 0
    /** Incremented on every change to serverRecords, deviceRecords or queueOrigins so stale merges never win. */
    private var mergeVersion: Long = 0L
    private var appliedMergeVersion: Long = 0L

    // After a jump to a month, the grid shows this instead of the pages above,
    // which stay at the first one for the way back.
    private var window: GalleryWindow? = null
    /** The item at the top of the grid; the window is read again around it. */
    private var windowAnchor: MediaRecord? = null
    private var windowTop: Any? = null
    private var windowVersion = 0
    /** The library changed while the window was being read. */
    private var windowStale = false
    /** Opens the window or reads it again; the two below only continue it. */
    private var windowJob: Job? = null
    private var newerJob: Job? = null
    private var olderJob: Job? = null
    private var timelineJob: Job? = null

    init {
        val initialSessionKey = currentSessionKey()
        if (initialSessionKey != null) {
            showMirroredCatalog()
        } else {
            // A device can be logged out after process death before the prior
            // logout finished clearing disk. Never hydrate that private mirror.
            viewModelScope.launch { runCatching { galleryDataSource.clear() } }
        }
        refreshDeviceMedia()
        refreshOrigins()
        checkServerAndLoad()
        viewModelScope.launch {
            // The app changed the library itself (a photo moved to the trash
            // from the viewer): reload, so the grid does not keep showing it.
            LibraryChanges.version.drop(1).collect { checkServerAndLoad() }
        }
        viewModelScope.launch {
            accountSource.serverReplaced.collect { replaced ->
                _uiState.update { it.copy(serverReplaced = replaced) }
            }
        }
        viewModelScope.launch {
            // New media appears as in the system gallery, without a manual refresh.
            com.iris.app.data.local.DeviceMediaChanges.reloadAtMostEvery(deviceMediaChanges, DEVICE_CHANGE_INTERVAL_MILLIS) {
                reloadLoadedDevicePages()
                refreshOrigins()
            }
        }
        settingsRepository?.let { settings ->
            viewModelScope.launch {
                accountSource.accountIdentity.collectLatest { accountKey ->
                    if (accountKey == null) {
                        _uiState.update { it.copy(backupPolicy = null) }
                        return@collectLatest
                    }
                    settings.syncSettingsForAccount(accountKey).collect { syncSettings ->
                        _uiState.update { it.copy(backupPolicy = DeviceFolders.policyOf(syncSettings)) }
                    }
                }
            }
            viewModelScope.launch {
                accountSource.accountIdentity.collectLatest { accountKey ->
                    var previousSuccessfulSyncAt: Long? = null
                    settings.cloudSyncStatusForAccount(accountKey).collect { status ->
                        val syncCompletedInBackground = previousSuccessfulSyncAt != null &&
                            status.lastSuccessfulSyncAtMillis != null &&
                            status.lastSuccessfulSyncAtMillis != previousSuccessfulSyncAt
                        previousSuccessfulSyncAt = status.lastSuccessfulSyncAtMillis
                        _uiState.update { current ->
                            current.copy(
                                cloudSyncStatus = status,
                                isServerOnline = when (status.connectionState) {
                                    CloudConnectionState.OFFLINE -> false
                                    CloudConnectionState.CONNECTED -> true
                                    else -> current.isServerOnline
                                },
                                error = if (status.connectionState == CloudConnectionState.CONNECTED &&
                                    current.error == "SERVER_OFFLINE"
                                ) null else current.error,
                            )
                        }
                        // Queue changes and server totals may have moved while
                        // this screen was open. Avoid re-fetching every loaded
                        // page when scrolled deep in the gallery: updating
                        // badges alone keeps scroll smooth and prevents jumps.
                        if (syncCompletedInBackground && !_uiState.value.isServerChecking) {
                            if (_uiState.value.page > 2 && window == null) refreshOrigins()
                            else refresh()
                        }
                    }
                }
            }
        }
        // A lost session must immediately hide private rows and clear their
        // rebuildable mirror; a new session starts with a fresh server read.
        viewModelScope.launch {
            var previousSessionKey = initialSessionKey
            accountSource.sessionIdentity.collect { sessionIdentity ->
                if (sessionIdentity == previousSessionKey) return@collect
                previousSessionKey = sessionIdentity
                if (sessionIdentity != null) {
                    showMirroredCatalog()
                    refresh()
                } else {
                    clearPrivateRecords()
            runCatching { galleryDataSource.clear() }
                    checkServerAndLoad()
                }
            }
        }
    }

    /**
     * Reads the durable upload queue so each cell can say where it lives.
     *
     * The queue is local and small, so this stays off the network entirely:
     * a cell can be marked before the server answers anything.
     */
    fun refreshOrigins() {
        val requestedSessionKey = currentSessionKey() ?: run {
            _uiState.update { it.copy(origins = MediaOriginIndex.EMPTY) }
            return
        }
        viewModelScope.launch {
            val (jobs, recognized) = try {
                accountSource.getUploadQueue() to accountSource.getRecognizedMedia()
            } catch (cancelled: kotlinx.coroutines.CancellationException) {
                throw cancelled
            } catch (_: Exception) {
                return@launch
            }
            if (currentSessionKey() != requestedSessionKey) return@launch
            val originIndex = withContext(mergeDispatcher) { MediaOriginIndex.from(jobs, recognized) }
            if (currentSessionKey() != requestedSessionKey) return@launch
            queueOrigins = originIndex
            mergeVersion++
            val merged = mergeLatestRecords()
            if (currentSessionKey() != requestedSessionKey) return@launch
            _uiState.update {
                it.withMergedIfCurrent(merged).copy(origins = originIndex)
            }
            // Its phone items take the new hashes too.
            window?.let { showWindow(it) }
        }
    }

    /**
     * Paints whatever the local mirror already holds, before any network call.
     *
     * A cold start otherwise shows placeholder tiles until a health check, a
     * library-info call and the first page have all completed in sequence — on
     * a home server over a VPN that is seconds of empty grid. The network
     * result replaces this as soon as it lands.
     */
    private fun showMirroredCatalog() {
        val sessionKey = currentSessionKey() ?: return
        viewModelScope.launch {
            if (currentSessionKey() != sessionKey) return@launch
            runCatching { galleryDataSource.activateSession(sessionKey) }
            if (currentSessionKey() != sessionKey) return@launch
            val cached = runCatching {
                galleryDataSource.cachedRecords(
                    offset = 0,
                    limit = MIRROR_FIRST_PAINT,
                    mediaType = _uiState.value.mediaType,
                )
            }.getOrNull().orEmpty()
            if (cached.isEmpty() || currentSessionKey() != sessionKey) return@launch
            val cachedTotal = runCatching { galleryDataSource.cachedCount(_uiState.value.mediaType) }
                .getOrDefault(0)
            val (mergedRecords, mergedSections, mergedPositions, estimatedTotal) = withContext(mergeDispatcher) {
                val list = recordMerger.merge(cached, applyQueueHashes(deviceRecords, queueOrigins))
                val sections = groupByDate(list, startsHere = true)
                val positions = indexPositions(list)
                val estimate = computeTotalRecordEstimate(cachedTotal, deviceRecords, deviceTotalRecords, queueOrigins, list.size)
                Tuple4(list, sections, positions, estimate)
            }
            if (currentSessionKey() != sessionKey) return@launch
            _uiState.update { current ->
                // Never paint over a network result that already arrived.
                if (currentSessionKey() != sessionKey || serverRecords.isNotEmpty() || window != null) current
                else {
                    serverRecords = cached
                    serverTotalRecords = cachedTotal
                    mergeVersion++
                    appliedMergeVersion = mergeVersion
                    current.copy(
                        records = mergedRecords,
                        sections = mergedSections,
                        recordPositions = mergedPositions,
                        totalRecords = estimatedTotal,
                        serverTotalPages = pagesFor(cachedTotal),
                        totalPages = maxOf(current.deviceTotalPages, pagesFor(cachedTotal))
                    )
                }
            }
        }
    }

    /** Reads a small MediaStore page independently from account/server state. */
    private fun withQueueHashes(records: List<MediaRecord>): List<MediaRecord> =
        applyQueueHashes(records, queueOrigins)

    /**
     * Applies verified queue hashes to device items. A file changed since it was
     * hashed keeps no hash so it stays visible as a local item instead of merging
     * into an outdated server copy.
     */
    private fun applyQueueHashes(records: List<MediaRecord>, origins: MediaOriginIndex): List<MediaRecord> =
        records.map { record ->
            record.copy(contentHash = origins.verifiedHashOf(record)?.ifBlank { null })
        }

    private data class Tuple4<A, B, C, D>(val a: A, val b: B, val c: C, val d: D)

    private data class MergedGallery(
        val version: Long,
        val records: List<MediaRecord>,
        val sections: List<DateSection>,
        val positions: Map<Any, Int>,
        val totalEstimate: Int,
    )

    /**
     * Merges the latest [serverRecords], [deviceRecords] and [queueOrigins] off
     * the main thread, including date bucketing and position indexing so fast
     * scrolling never blocks composition. If any input changes while merging,
     * the merge is redone so an older background merge can never overwrite a
     * newer list (#323).
     */
    private suspend fun mergeLatestRecords(): MergedGallery {
        while (true) {
            val version = mergeVersion
            val serverSnapshot = serverRecords
            val serverTotalSnapshot = serverTotalRecords
            val deviceSnapshot = deviceRecords
            val deviceTotalSnapshot = deviceTotalRecords
            val originsSnapshot = queueOrigins
            val result = withContext(mergeDispatcher) {
                val merged = recordMerger.merge(serverSnapshot, applyQueueHashes(deviceSnapshot, originsSnapshot))
                val sections = groupByDate(merged, startsHere = true)
                val positions = indexPositions(merged)
                val estimate = computeTotalRecordEstimate(
                    serverTotalSnapshot,
                    deviceSnapshot,
                    deviceTotalSnapshot,
                    originsSnapshot,
                    merged.size,
                )
                MergedGallery(version, merged, sections, positions, estimate)
            }
            if (mergeVersion == version) return result
        }
    }

    private fun GalleryUiState.withMergedIfCurrent(merged: MergedGallery): GalleryUiState {
        if (merged.version < appliedMergeVersion) return this
        appliedMergeVersion = merged.version
        if (window != null) return copy(totalRecords = merged.totalEstimate)
        // If items above the user's current scroll position were inserted, removed,
        // or deduplicated (e.g. a new screenshot or completed recognition merge),
        // keep the grid anchored to the visible item instead of shifting to another month.
        val anchor = windowAnchor
        val anchorLanding = if (anchor != null && records.isNotEmpty() && merged.records.isNotEmpty()) {
            val previousIndex = recordPositions[anchor.gridKey]
            val nextIndex = merged.positions[anchor.gridKey]
            val shifted = previousIndex != null && previousIndex > 0 && nextIndex != previousIndex
            if (shifted) {
                val kept = if (nextIndex != null) {
                    anchor
                } else {
                    merged.records.firstOrNull { it.galleryDate <= anchor.galleryDate }
                }
                kept?.let { GalleryLanding(it.gridKey, exact = false, top = windowTop) }
            } else {
                null
            }
        } else {
            null
        }
        return copy(
            records = merged.records,
            sections = merged.sections,
            recordPositions = merged.positions,
            totalRecords = merged.totalEstimate,
            landing = landing ?: anchorLanding,
        )
    }

    /**
     * Rereads every device page loaded so far and replaces them at once, so a
     * change seen while the user is scrolled down neither drops the pages
     * below nor leaves a deleted item behind.
     */
    /**
     * Runs to completion inside the change collector, which waits for it:
     * changes arriving meanwhile fold into one next reload. Launching it and
     * cancelling the previous one on every change meant that, with changes
     * every 700 ms and a reread slower than that, no reload ever finished and
     * the gallery kept showing old data while MediaStore stayed busy.
     */
    private suspend fun reloadLoadedDevicePages() {
        run {
            val mediaType = _uiState.value.mediaType
            val targetPages = _uiState.value.devicePage.coerceAtLeast(1)
            val result = runCatching {
                galleryDataSource.devicePage(1, targetPages * PAGE_SIZE, mediaType)
            }.getOrNull() ?: return@run
            if (!result.permissionGranted || _uiState.value.mediaType != mediaType) return@run
            deviceRecords = result.records.distinctBy { it.deviceUri }
            deviceTotalRecords = result.total
            mergeVersion++
            val merged = mergeLatestRecords()
            // Read for the filter current when it started. If the user switched
            // filters meanwhile (Todas -> Vídeos), these records belong to the
            // old one; setMediaType already loaded the new one, so drop them.
            if (_uiState.value.mediaType != mediaType) return@run
            val devicePages = ((result.total + PAGE_SIZE - 1) / PAGE_SIZE).coerceAtLeast(1)
            _uiState.update { current ->
                current.withMergedIfCurrent(merged).copy(
                    deviceTotalRecords = result.total,
                    deviceTotalPages = devicePages,
                    totalPages = maxOf(current.serverTotalPages, devicePages),
                )
            }
            reloadWindow(deviceOnly = true)
        }
    }

    /** The phone's media access was granted or changed. */
    fun onDeviceMediaPermission() {
        refreshDeviceMedia()
        reloadWindow()
    }

    fun refreshDeviceMedia(page: Int = 1, keepLoadedPages: Boolean = false) {
        devicePageLoadJob?.cancel()
        devicePageLoadJob = viewModelScope.launch {
            val mediaType = _uiState.value.mediaType
            val targetPages = if (page == 1 && keepLoadedPages) _uiState.value.devicePage.coerceAtLeast(1) else 1
            val requestSize = if (page == 1 && keepLoadedPages) targetPages * PAGE_SIZE else PAGE_SIZE
            val knownTotal = if (page > 1 && deviceTotalRecords > 0) deviceTotalRecords else null
            val devicePage = runCatching {
                galleryDataSource.devicePage(page, requestSize, mediaType, knownTotal)
            }.getOrNull() ?: return@launch
            if (_uiState.value.mediaType != mediaType) return@launch
            if (!devicePage.permissionGranted) {
                if (page == 1) {
                    deviceRecords = emptyList()
                    deviceTotalRecords = 0
                    mergeVersion++
                    val merged = mergeLatestRecords()
                    if (_uiState.value.mediaType != mediaType) return@launch
                    _uiState.update {
                        it.withMergedIfCurrent(merged).copy(
                            deviceMediaPermissionGranted = false,
                            deviceTotalRecords = 0,
                            deviceTotalPages = 1,
                            devicePage = 0,
                        )
                    }
                }
                return@launch
            }
            val nextDevice = if (page == 1) {
                devicePage.records.distinctBy { it.deviceUri }
            } else {
                (deviceRecords + devicePage.records).distinctBy { it.deviceUri }
            }
            deviceRecords = nextDevice
            deviceTotalRecords = devicePage.total
            mergeVersion++
            val merged = mergeLatestRecords()
            if (_uiState.value.mediaType != mediaType) return@launch
            _uiState.update { current ->
                val devicePages = pagesFor(devicePage.total)
                val nextDevicePage = if (page == 1 && keepLoadedPages) {
                    targetPages.coerceAtMost(devicePages)
                } else {
                    DevicePaging.devicePageAfter(current.devicePage, page)
                }
                current.withMergedIfCurrent(merged).copy(
                    deviceMediaPermissionGranted = true,
                    deviceTotalRecords = devicePage.total,
                    deviceTotalPages = devicePages,
                    devicePage = nextDevicePage,
                    page = if (page == 1 && keepLoadedPages && serverRecords.isEmpty()) {
                        nextDevicePage.coerceAtLeast(1)
                    } else {
                        DevicePaging.pageAfter(
                            current.page,
                            page,
                            serverPages = if (serverRecords.isEmpty()) 0 else current.serverTotalPages,
                        )
                    },
                    totalPages = maxOf(current.serverTotalPages, devicePages),
                )
            }
        }
    }

    /**
     * Re-reads only whether the server still waits for its first account, so
     * the signed-out text follows the server without reloading the gallery.
     */
    fun recheckServerSetup() {
        viewModelScope.launch {
            accountSource.checkServerHealth().onSuccess { health ->
                _uiState.update { it.copy(serverNeedsSetup = health.status == SETUP_REQUIRED) }
            }
        }
    }

    fun checkServerAndLoad() {
        val requestedSessionKey = currentSessionKey()
        val requestedAccountKey = accountSource.accountIdentity.value
        if (requestedSessionKey == null) clearPrivateRecords()
        if (_uiState.value.records.isEmpty()) {
            firstContentFinish = performanceMonitor.begin(Metric.GalleryFirstContent)
        }
        initialLoadJob?.cancel()
        initialLoadJob = viewModelScope.launch {
            _uiState.update { it.copy(isServerChecking = true) }

            // 1. Probe server with unauthenticated /healthz
            val healthResult = accountSource.checkServerHealth()
            if (currentSessionKey() != requestedSessionKey) {
                if (currentSessionKey() == null) {
                    requireLoginAndClearCatalog()
                } else {
                    checkServerAndLoad()
                }
                return@launch
            }
            if (healthResult.isFailure) {
                if (requestedAccountKey != null) {
                    settingsRepository?.markCloudUnavailable(requestedAccountKey)
                }
                val reason = offlineReason(healthResult.exceptionOrNull())
                _uiState.update {
                    it.serverUnreachable(reason).copy(isDeviceLoggedIn = requestedSessionKey != null)
                }
                return@launch
            }

            // Server is reachable!
            if (requestedAccountKey != null) {
                settingsRepository?.markCloudConnected(requestedAccountKey)
            }
            _uiState.update {
                it.copy(
                    isServerOnline = true,
                    serverNeedsSetup = healthResult.getOrNull()?.status == SETUP_REQUIRED,
                    isDeviceLoggedIn = requestedSessionKey != null,
                    // Health is the connection decision. Library information is
                    // optional decoration and must never keep the gallery in a
                    // permanent "connecting" state.
                    isServerChecking = false
                )
            }

            // 2. Check if logged in to access the private library
            if (requestedSessionKey == null) {
                requireLoginAndClearCatalog()
                return@launch
            }

            // 3. User is authenticated -> load library stats and records
            viewModelScope.launch {
                accountSource.getServerInfo().onSuccess { info ->
                    _uiState.update { it.copy(serverInfo = info) }
                }.onFailure {
                    _uiState.update { it.copy(serverInfo = null) }
                }
            }

            loadMemories(requestedSessionKey)
            loadPage(page = 1, isRefresh = _uiState.value.isRefreshing, keepLoadedPages = true)
            reloadWindow()
        }
    }

    private fun loadMemories(sessionKey: String) {
        memoriesJob?.cancel()
        memoriesJob = viewModelScope.launch {
            // Decoration: a failure keeps what was shown and never reaches the error state.
            val today = java.time.LocalDate.now()
            accountSource.getOnThisDay(today).onSuccess { response ->
                if (currentSessionKey() == sessionKey) {
                    _uiState.update { 
                        it.copy(
                            memories = response.years.filter { year -> year.records.isNotEmpty() },
                            memoriesDay = today,
                        )
                    }
                }
            }
        }
    }

    fun refresh() {
        // Uploads progress while the grid is open, so the badges are only
        // truthful if they are re-read whenever the user asks for fresh data.
        refreshOrigins()
        refreshDeviceMedia(page = 1, keepLoadedPages = true)
        _uiState.update { it.copy(isRefreshing = true) }
        checkServerAndLoad()
    }

    fun setMediaType(type: String) {
        if (_uiState.value.mediaType != type) {
            serverRecords = emptyList()
            deviceRecords = emptyList()
            serverTotalRecords = 0
            deviceTotalRecords = 0
            mergeVersion++
            closeWindow()
            forgetTimeline()
            _uiState.update { it.copy(mediaType = type, page = 1, devicePage = 0) }
            refreshDeviceMedia()
            loadPage(page = 1, isRefresh = false, keepLoadedPages = false)
        }
    }

    /** [keepAll]: nothing loaded is let go, however much there is (items are selected). */
    fun loadNextPage(keepAll: Boolean = false) {
        val current = _uiState.value
        if (current.jumpingTo != null) return
        if (window != null) return continueWindow(newer = false, keepAll)
        if (current.isLoading || current.isRefreshing || current.page >= current.totalPages) return
        loadPage(page = current.page + 1, isRefresh = false)
    }

    private fun loadPage(page: Int, isRefresh: Boolean, keepLoadedPages: Boolean = false) {
        val requestedMediaType = _uiState.value.mediaType
        val requestedSessionKey = currentSessionKey() ?: run {
            if (page == 1 || page <= _uiState.value.deviceTotalPages) {
                refreshDeviceMedia(page, keepLoadedPages = page == 1 && keepLoadedPages)
            }
            return
        }
        if (page == 1 || page <= _uiState.value.deviceTotalPages) {
            refreshDeviceMedia(page, keepLoadedPages = page == 1 && keepLoadedPages)
        }
        if (page > 1 && page > _uiState.value.serverTotalPages) return
        val targetPages = if (page == 1 && keepLoadedPages && serverRecords.isNotEmpty()) {
            _uiState.value.page.coerceAtLeast(1)
        } else {
            1
        }
        val finishPage = performanceMonitor.begin(
            if (page == 1) Metric.GalleryFirstPage else Metric.GalleryPage
        )
        if (page == 1) {
            firstPageLoadJob?.cancel()
            nextPageLoadJob?.cancel()
        }
        val job = viewModelScope.launch {
            _uiState.update { it.loadingPage(page, isRefresh) }

            // The server is known to be away: the mirror answers without waiting for it to time out.
            if (page > 1 && _uiState.value.isServerOnline == false &&
                showMirroredPage(page, requestedMediaType, requestedSessionKey)
            ) return@launch

            val firstResult = galleryDataSource.serverPage(
                page = page,
                // A home server has noticeable request latency. One useful batch
                // plus look-ahead avoids making the user wait at every short scroll.
                pageSize = PAGE_SIZE,
                // Newest-first by capture date, like Google Photos — the gallery
                // groups pages into date headers and that only stays coherent if
                // pages arrive in date order.
                mediaType = requestedMediaType
            )
            firstResult.onSuccess { firstResponse ->
                finishPage()
                if (currentSessionKey() != requestedSessionKey) {
                    if (currentSessionKey() == null) requireLoginAndClearCatalog()
                    return@onSuccess
                }
                if (_uiState.value.mediaType != requestedMediaType) return@onSuccess

                var lastResponse = firstResponse
                var accumulated = firstResponse.records
                if (page == 1 && targetPages > 1 && firstResponse.totalPages > 1) {
                    val lastWanted = targetPages.coerceAtMost(firstResponse.totalPages)
                    for (nextPage in 2..lastWanted) {
                        val pageResult = galleryDataSource.serverPage(
                            page = nextPage,
                            pageSize = PAGE_SIZE,
                            mediaType = requestedMediaType
                        )
                        val extra = pageResult.getOrElse {
                            _uiState.update { it.copy(isLoading = false, isRefreshing = false) }
                            return@onSuccess
                        }
                        if (currentSessionKey() != requestedSessionKey) {
                            if (currentSessionKey() == null) requireLoginAndClearCatalog()
                            return@onSuccess
                        }
                        if (_uiState.value.mediaType != requestedMediaType) return@onSuccess
                        accumulated = withContext(mergeDispatcher) {
                            recordMerger.joined(accumulated, extra.records)
                        }
                        lastResponse = extra
                    }
                }

                // One transaction per page, so ordinary scrolling warms the
                // mirror for the next cold start.
                launch {
                    if (currentSessionKey() == requestedSessionKey) {
                        runCatching {
                            galleryDataSource.remember(accumulated, requestedSessionKey) {
                                currentSessionKey() == requestedSessionKey
                            }
                        }
                    }
                }
                val nextServer = if (page == 1) {
                    accumulated
                } else {
                    withContext(mergeDispatcher) {
                        recordMerger.joined(serverRecords, accumulated)
                    }
                }
                if (currentSessionKey() != requestedSessionKey) {
                    if (currentSessionKey() == null) requireLoginAndClearCatalog()
                    return@onSuccess
                }
                if (_uiState.value.mediaType != requestedMediaType) return@onSuccess
                serverRecords = nextServer
                serverTotalRecords = lastResponse.total
                mergeVersion++
                val merged = mergeLatestRecords()
                if (currentSessionKey() != requestedSessionKey) {
                    if (currentSessionKey() == null) requireLoginAndClearCatalog()
                    return@onSuccess
                }
                if (_uiState.value.mediaType != requestedMediaType) return@onSuccess
                _uiState.update { current ->
                    val serverPages = lastResponse.totalPages.coerceAtLeast(1)
                    current.withMergedIfCurrent(merged).copy(
                        isLoading = false,
                        isRefreshing = false,
                        page = lastResponse.page.coerceAtLeast(1),
                        serverTotalPages = serverPages,
                        totalPages = maxOf(serverPages, current.deviceTotalPages),
                        typeCounts = firstResponse.typeCounts.ifEmpty { current.typeCounts },
                        error = null
                    )
                }
            }.onFailure { ex ->
                if (currentSessionKey() != requestedSessionKey) {
                    if (currentSessionKey() == null) requireLoginAndClearCatalog()
                    return@onFailure
                }
                val rawMsg = ex.localizedMessage ?: ex.message ?: ""
                val errorMsg = when {
                    rawMsg.contains("401") -> "AUTH_REQUIRED"
                    isUnreadableResponse(ex) ->
                        appString(R.string.error_unexpected_response)
                    isServerUnreachable(ex) -> "SERVER_OFFLINE"
                    else -> rawMsg.ifBlank { appString(R.string.gallery_error_load_library) }
                }
                if (errorMsg == "AUTH_REQUIRED" && currentSessionKey() == null) {
                    // The server ended the session: the token authenticator already
                    // cleared the credentials when it refused the refresh.
                    requireLoginAndClearCatalog()
                    return@onFailure
                }
                // A 401 with the session still stored: the refresh did not get through
                // this time (timeout, network). Signing out here lost a valid session.
                val shownError = if (errorMsg == "AUTH_REQUIRED") appString(R.string.gallery_error_load_library) else errorMsg
                _uiState.update {
                    it.copy(
                        isLoading = false,
                        isRefreshing = false,
                        error = shownError,
                        offlineReason = if (errorMsg == "SERVER_OFFLINE") offlineReason(ex) else null,
                    )
                }
                if (errorMsg == "SERVER_OFFLINE" && (page > 1 || serverRecords.isEmpty())) {
                    showMirroredPage(page, requestedMediaType, requestedSessionKey)
                }
            }
        }
        if (page == 1) firstPageLoadJob = job else nextPageLoadJob = job
    }

    /**
     * Shows [page] from the mirror while the server is away, so the library
     * already seen can still be browsed. False when the mirror ends before it.
     */
    private suspend fun showMirroredPage(page: Int, mediaType: String, sessionKey: String): Boolean {
        fun stillWanted() = currentSessionKey() == sessionKey && _uiState.value.mediaType == mediaType
        val cached = runCatching {
            galleryDataSource.cachedRecords((page - 1) * PAGE_SIZE, PAGE_SIZE, mediaType)
        }.getOrNull().orEmpty()
        val total = runCatching { galleryDataSource.cachedCount(mediaType) }.getOrDefault(0)
        if (cached.isEmpty() || !stillWanted()) return false
        val next = if (page == 1) cached else withContext(mergeDispatcher) { recordMerger.joined(serverRecords, cached) }
        if (!stillWanted()) return false
        serverRecords = next
        serverTotalRecords = total
        mergeVersion++
        val merged = mergeLatestRecords()
        if (!stillWanted()) return false
        _uiState.update { current ->
            current.withMergedIfCurrent(merged).copy(
                isLoading = false,
                isRefreshing = false,
                page = page,
                serverTotalPages = pagesFor(total),
                totalPages = maxOf(pagesFor(total), current.deviceTotalPages),
            )
        }
        return true
    }

    /** Clears both the in-memory view and its rebuildable private-library cache. */
    private suspend fun requireLoginAndClearCatalog() {
        clearPrivateRecords()
        _uiState.update {
            it.copy(
                isServerChecking = false,
                isDeviceLoggedIn = false,
                serverInfo = null,
                error = "AUTH_REQUIRED"
            )
        }
                    runCatching { galleryDataSource.clear() }
    }

    private fun clearPrivateRecords() {
        serverRecords = emptyList()
        serverTotalRecords = 0
        queueOrigins = MediaOriginIndex.EMPTY
        mergeVersion++
        appliedMergeVersion = mergeVersion
        closeWindow()
        forgetTimeline()
        memoriesJob?.cancel()
        val deviceOnly = applyQueueHashes(deviceRecords, MediaOriginIndex.EMPTY)
        _uiState.update {
            it.copy(
                records = deviceOnly,
                sections = groupByDate(deviceOnly, startsHere = true),
                recordPositions = indexPositions(deviceOnly),
                memories = emptyList(),
                origins = MediaOriginIndex.EMPTY,
                isLoading = false,
                isRefreshing = false,
                isDeviceLoggedIn = false,
                error = null,
                page = it.devicePage.coerceAtLeast(1),
                totalPages = it.deviceTotalPages,
                totalRecords = deviceTotalRecords,
                serverTotalPages = 1,
                serverInfo = null
            )
        }
    }

    /** Asks the months again; those already known stay on screen meanwhile. */
    fun loadTimeline() {
        val requestedSessionKey = currentSessionKey() ?: return
        timelineJob?.cancel()
        _uiState.update { it.copy(timeline = it.timeline.copy(isLoading = true, failed = false)) }
        timelineJob = viewModelScope.launch {
            val result = galleryDataSource.serverTimeline(_uiState.value.mediaType)
            if (currentSessionKey() != requestedSessionKey) return@launch
            _uiState.update {
                it.copy(
                    timeline = result.fold(
                        onSuccess = { answer -> GalleryTimeline(answer = answer) },
                        onFailure = { _ -> it.timeline.copy(isLoading = false, failed = true) },
                    )
                )
            }
        }
    }

    /**
     * Shows the gallery from [month] on, reading only what is around it; the
     * grid then continues upwards and downwards from there.
     */
    fun jumpToMonth(month: String) {
        val known = _uiState.value.timeline.answer ?: return
        currentSessionKey() ?: return
        nextPageLoadJob?.cancel()
        cancelWindowJobs()
        _uiState.update { it.copy(jumpingTo = month, isLoading = it.isLoading && firstPageLoadJob?.isActive == true) }
        windowJob = launchWindow(onFailure = { it.copy(notice = appString(R.string.gallery_jump_failed)) }) { loader ->
            val jump = loader.jump(month, known)
            if (jump == null) {
                _uiState.update { it.copy(jumpingTo = null, notice = appString(R.string.gallery_jump_failed)) }
                return@launchWindow
            }
            keepFirstPageOnly()
            windowAnchor = null
            showWindow(jump.window) { records -> records.firstOrNull { it.galleryDate <= jump.landing } }
        }
    }

    /** The way back from a jump: the newest items, as the gallery opens. */
    fun backToNewest() {
        if (window == null && _uiState.value.jumpingTo == null) return
        closeWindow()
        keepFirstPageOnly()
        mergeVersion++
        appliedMergeVersion = mergeVersion
        val merged = recordMerger.merge(serverRecords, applyQueueHashes(deviceRecords, queueOrigins))
        _uiState.update {
            it.copy(
                records = merged,
                sections = groupByDate(merged, startsHere = true),
                recordPositions = indexPositions(merged),
                landing = GalleryLanding(key = null, exact = true),
            )
        }
    }

    /** The items above the window, as [loadNextPage] for those below. */
    fun loadNewerItems(keepAll: Boolean = false) {
        if (window != null && _uiState.value.jumpingTo == null) continueWindow(newer = true, keepAll)
    }

    /**
     * The grid reports its first item, where a window that must be read again
     * stays; [top] is the key above it when a day's heading is at the top.
     */
    fun onTopItem(record: MediaRecord, top: Any) {
        windowAnchor = record
        windowTop = top
    }

    fun landed(landing: GalleryLanding) {
        _uiState.update { if (it.landing === landing) it.copy(landing = null) else it }
    }

    fun clearNotice() = _uiState.update { it.copy(notice = null) }

    private fun continueWindow(newer: Boolean, keepAll: Boolean) {
        val running = if (newer) newerJob else olderJob
        val current = window ?: return
        if (running?.isActive == true || windowJob?.isActive == true || current.sideToContinue(newer) == null) return
        fun GalleryPlace.loading(on: Boolean) = if (newer) copy(isLoadingNewer = on) else copy(isLoadingOlder = on)
        _uiState.update { it.copy(place = it.place?.loading(true)) }
        val job = launchWindow(onFailure = { it.copy(place = it.place?.loading(false)) }) { loader ->
            val piece = loader.next(current, newer)
            val latest = window ?: return@launchWindow
            val continued = piece?.let { latest.plus(it, keepAll) }
            _uiState.update { it.copy(place = it.place?.loading(false)) }
            // Null: the library changed, so what is loaded no longer lines up with it.
            if (continued != null) showWindow(continued) else reloadWindow()
        }
        if (newer) newerJob = job else olderJob = job
    }

    /** Reads the window again around the item on screen, after the library changed. */
    private fun reloadWindow(deviceOnly: Boolean = false) {
        val current = window ?: return
        // A jump, or a full read for the phone's part, is not cut short: it is followed by another.
        if (windowJob?.isActive == true && (deviceOnly || _uiState.value.jumpingTo != null)) {
            windowStale = true
            return
        }
        cancelWindowJobs()
        windowJob = launchWindow(onFailure = { it }) { loader ->
            val anchor = windowAnchor ?: _uiState.value.records.firstOrNull()
            val next = if (deviceOnly || anchor == null) loader.withDevice(current) else loader.around(current, anchor)
            showWindow(next)
        }
    }

    /** Called by a read that has just ended, when the library changed meanwhile. */
    private fun reloadIfStale() {
        if (!windowStale) return
        windowStale = false
        reloadWindow()
    }

    private fun launchWindow(
        onFailure: (GalleryUiState) -> GalleryUiState,
        work: suspend (GalleryWindowLoader) -> Unit,
    ): Job {
        val requestedSessionKey = currentSessionKey()
        val mediaType = _uiState.value.mediaType
        return viewModelScope.launch {
            try {
                work(GalleryWindowLoader(WindowSource(mediaType)))
                reloadIfStale()
            } catch (cancelled: kotlinx.coroutines.CancellationException) {
                throw cancelled
            } catch (_: Exception) {
                if (currentSessionKey() != requestedSessionKey) {
                    if (currentSessionKey() == null) requireLoginAndClearCatalog()
                    return@launch
                }
                _uiState.update { onFailure(it).copy(jumpingTo = null) }
                // A jump cut short by this one may have left its window not shown yet.
                if (_uiState.value.place == null) window?.let { showWindow(it) }
            }
        }
    }

    /**
     * Makes [next] the window and shows it: at the item [landOn] picks, or
     * where the grid is now.
     */
    private suspend fun showWindow(next: GalleryWindow, landOn: ((List<MediaRecord>) -> MediaRecord?)? = null) {
        window = next.copy(device = withQueueHashes(next.device))
        var shown: GalleryWindow
        var records: List<MediaRecord>
        var sections: List<DateSection>
        var positions: Map<Any, Int>
        do {
            shown = window ?: return
            val merging = shown
            val computed = withContext(mergeDispatcher) {
                val list = merging.records(recordMerger)
                Triple(list, groupByDate(list, startsHere = !merging.hasNewer), indexPositions(list))
            }
            records = computed.first
            sections = computed.second
            positions = computed.third
        } while (window !== shown)
        val target = landOn?.invoke(records)
        if (target != null) windowAnchor = target
        val anchor = windowAnchor
        val kept = anchor?.let { top ->
            records.firstOrNull { it.gridKey == top.gridKey } ?: records.firstOrNull { it.galleryDate <= top.galleryDate }
        }
        windowVersion++
        _uiState.update { current ->
            // A jump not drawn yet wins over keeping the place it has not reached.
            val pending = current.landing?.takeIf { pending -> pending.exact && records.any { it.gridKey == pending.key } }
            current.copy(
                records = records,
                sections = sections,
                recordPositions = positions,
                place = (current.place ?: GalleryPlace(hasNewer = false, hasOlder = false)).copy(
                    hasNewer = shown.hasNewer,
                    hasOlder = shown.hasOlder,
                    version = windowVersion,
                ),
                jumpingTo = if (landOn != null) null else current.jumpingTo,
                landing = when {
                    target != null -> GalleryLanding(target.gridKey, exact = true)
                    pending != null -> pending
                    else -> kept?.let { GalleryLanding(it.gridKey, exact = false, top = windowTop) }
                },
            )
        }
    }

    private fun cancelWindowJobs() {
        windowJob?.cancel()
        newerJob?.cancel()
        olderJob?.cancel()
        _uiState.update { it.copy(place = it.place?.copy(isLoadingNewer = false, isLoadingOlder = false)) }
    }

    /** Back to the pages from the newest on; the caller sets the records to show. */
    private fun closeWindow() {
        cancelWindowJobs()
        window = null
        windowAnchor = null
        windowStale = false
        _uiState.update { it.copy(place = null, landing = null, jumpingTo = null) }
    }

    /** The months belong to a filter and an account. */
    private fun forgetTimeline() {
        timelineJob?.cancel()
        _uiState.update { it.copy(timeline = GalleryTimeline()) }
    }

    /** Away from the start, only what the way back shows stays in memory. */
    private fun keepFirstPageOnly() {
        nextPageLoadJob?.cancel()
        serverRecords = serverRecords.take(PAGE_SIZE)
        deviceRecords = deviceRecords.take(PAGE_SIZE)
        mergeVersion++
        _uiState.update { it.copy(page = 1, devicePage = minOf(it.devicePage, 1)) }
    }

    /** What the grid shows: the window while there is one, [pages] otherwise. */
    private fun GalleryUiState.recordsOr(pages: List<MediaRecord>) = if (window != null) records else pages

    private inner class WindowSource(private val mediaType: String) : GalleryWindowSource {
        override suspend fun timeline(): TimelineResponse = galleryDataSource.serverTimeline(mediaType).getOrThrow()
        override suspend fun serverPage(page: Int, perPage: Int): RecordsResponse =
            galleryDataSource.serverPage(page, perPage, mediaType).getOrThrow()
        override suspend fun deviceSlice(offset: Int, limit: Int) = galleryDataSource.deviceSlice(offset, limit, mediaType)
        override suspend fun deviceNewerThan(seconds: Double) = galleryDataSource.deviceNewerThan(seconds, mediaType)
    }

    /** A response or mirror read belongs only to the session that started it. */
    private fun currentSessionKey(): String? {
        return accountSource.sessionIdentity.value
            ?.takeIf { accountSource.hasValidCredentials() }
    }

    private fun computeTotalRecordEstimate(
        serverTotal: Int,
        deviceSnapshot: List<MediaRecord>,
        deviceTotal: Int,
        origins: MediaOriginIndex,
        mergedSize: Int,
    ): Int {
        val knownCopies = deviceSnapshot
            .mapNotNull { origins.verifiedHashOf(it)?.ifBlank { null } ?: it.contentHash }
            .distinct()
            .count(origins::hasServerCopy)
        return (serverTotal + deviceTotal - knownCopies).coerceAtLeast(mergedSize)
    }

    private fun pagesFor(total: Int): Int = ((total + PAGE_SIZE - 1) / PAGE_SIZE).coerceAtLeast(1)

    /** Called only after Compose has received a frame with real gallery content. */
    fun onFirstContentDrawn() {
        firstContentFinish?.invoke()
        firstContentFinish = null
    }

    internal companion object {
        const val SETUP_REQUIRED = "setup_required"
        /** Enough to fill the first screens while the network catches up. */
        const val MIRROR_FIRST_PAINT = 72
        /** Larger pages cut merge, Room, and grid-recomposition churn during continuous fast scroll. */
        const val PAGE_SIZE = 72
        /** A camera shot is several MediaStore notifications; fold them into one reload. */
        const val DEVICE_CHANGE_INTERVAL_MILLIS = 700L
    }

    class Factory(
        private val repository: IrisRepository,
        private val performanceMonitor: PerformanceMonitor,
        private val galleryDataSource: GalleryDataSource,
        private val settingsRepository: ServerSettingsRepository? = null,
        private val deviceMediaChanges: kotlinx.coroutines.flow.Flow<Unit> = kotlinx.coroutines.flow.emptyFlow(),
    ) : ViewModelProvider.Factory {
        @Suppress("UNCHECKED_CAST")
        override fun <T : ViewModel> create(modelClass: Class<T>): T {
            return GalleryViewModel(repository, performanceMonitor, galleryDataSource, settingsRepository, deviceMediaChanges) as T
        }
    }
}
