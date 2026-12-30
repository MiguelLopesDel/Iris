package com.iris.app.ui.screens.detail

import androidx.lifecycle.ViewModel
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.viewModelScope
import com.iris.app.R
import com.iris.app.data.local.DeviceMediaDetails
import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.RecordMetadataResponse
import com.iris.app.data.model.SearchResponse
import com.iris.app.data.repository.IrisRepository
import com.iris.app.data.LibraryChanges
import com.iris.app.ui.state.LatestJob
import com.iris.app.ui.text.appString
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

/** Narrow repository boundary for [MediaDetailViewModel], enabling pure JVM tests. */
interface MediaDetailSource {
    val sessionIdentity: StateFlow<String?>
    suspend fun getRecordDetail(idx: Int, dbId: Int? = null): Result<MediaRecord>
    suspend fun getRecordMetadata(idx: Int, dbId: Int? = null): Result<RecordMetadataResponse>
    suspend fun searchSimilar(
        idx: Int, topK: Int = 30, dbId: Int? = null, quick: Boolean = false,
    ): Result<SearchResponse>
    suspend fun setFavorite(idx: Int, favorite: Boolean): Result<Unit>
    suspend fun moveToTrash(dbIds: List<Int>): Result<Int>
    suspend fun renameRecord(idx: Int, name: String): Result<Unit>
    suspend fun findLocalUriBySha256(sha256: String): String?
}

class IrisMediaDetailSource(private val repository: IrisRepository) : MediaDetailSource {
    override val sessionIdentity: StateFlow<String?> get() = repository.credentialsStore.sessionIdentity
    override suspend fun getRecordDetail(idx: Int, dbId: Int?) = repository.getRecordDetail(idx, dbId)
    override suspend fun getRecordMetadata(idx: Int, dbId: Int?) = repository.getRecordMetadata(idx, dbId)
    override suspend fun searchSimilar(idx: Int, topK: Int, dbId: Int?, quick: Boolean) =
        repository.searchSimilar(idx, topK, dbId, quick)
    override suspend fun setFavorite(idx: Int, favorite: Boolean) = repository.setFavorite(idx, favorite)
    override suspend fun moveToTrash(dbIds: List<Int>) = repository.moveToTrash(dbIds)
    override suspend fun renameRecord(idx: Int, name: String) = repository.renameRecord(idx, name)
    override suspend fun findLocalUriBySha256(sha256: String) = repository.findLocalUriBySha256(sha256)
}

data class MediaDetailUiState(
    val recordIndex: Int,
    val record: MediaRecord? = null,
    val metadata: RecordMetadataResponse? = null,
    val similarRecords: List<MediaRecord> = emptyList(),
    val isLoading: Boolean = true,
    val isLoadingMetadata: Boolean = false,
    val isLoadingSimilars: Boolean = false,
    val error: String? = null,
    val isRenaming: Boolean = false,
    val isTrashing: Boolean = false,
    /** Whether the device copy was looked for (when the panel first opened). */
    val deviceChecked: Boolean = false,
    /** The copy on this device, when this device sent the item and still holds it. */
    val deviceCopy: DeviceMediaDetails? = null,
    /** Mensagem curta para a tela mostrar e descartar (rename, download). */
    val notice: String? = null
)

class MediaDetailViewModel(
    private val recordIndex: Int,
    private val source: MediaDetailSource,
    /** Reads a device item from the media store; the default finds none (tests, no device). */
    private val readDeviceMedia: (String) -> DeviceMediaDetails? = { null },
    /** Stable database id when known; prevents stale catalogue positions from opening another item (#323). */
    private val dbId: Int? = null,
    mainDispatcher: CoroutineDispatcher = Dispatchers.Main.immediate,
) : ViewModel() {

    constructor(
        recordIndex: Int,
        repository: IrisRepository,
        readDeviceMedia: (String) -> DeviceMediaDetails? = { null },
        dbId: Int? = null,
    ) : this(recordIndex, IrisMediaDetailSource(repository), readDeviceMedia, dbId)

    private val _uiState = MutableStateFlow(MediaDetailUiState(recordIndex = recordIndex))
    val uiState: StateFlow<MediaDetailUiState> = _uiState.asStateFlow()

    // Owned scope so a bounded pager pool can cancel evicted instances instead
    // of retaining every swiped photo's collector until the screen closes.
    private val workScope = CoroutineScope(SupervisorJob() + mainDispatcher)

    // Declared before init, which calls loadDetail(): a property initialised
    // after it would still be null there.
    private val detailJob = LatestJob()
    private val similarsJob = LatestJob()

    init {
        val initialSession = source.sessionIdentity.value
        if (initialSession != null) loadDetail()
        workScope.launch {
            var previousSession = initialSession
            source.sessionIdentity.collect { identity ->
                if (identity == previousSession) return@collect
                previousSession = identity
                _uiState.value = MediaDetailUiState(
                    recordIndex = recordIndex,
                    isLoading = false,
                    error = if (identity == null) "AUTH_REQUIRED" else null,
                )
            }
        }
    }

    internal fun dispose() {
        workScope.cancel()
    }

    override fun onCleared() {
        workScope.cancel()
        super.onCleared()
    }

    fun loadDetail() {
        val requestedSession = source.sessionIdentity.value ?: run {
            clearPrivateState()
            return
        }
        // The latest load wins: the one started on opening could land after
        // the one a rename started and bring the old name back.
        detailJob.launch(workScope) {
            _uiState.update { it.copy(isLoading = true, error = null) }
            source.getRecordDetail(recordIndex, dbId = dbId).onSuccess { rec ->
                if (source.sessionIdentity.value != requestedSession) return@onSuccess
                // Guard against older servers that ignore ?db_id= and answer with whatever now sits at recordIndex.
                if (dbId != null && rec.dbId != null && rec.dbId != dbId) {
                    _uiState.update {
                        it.copy(
                            record = null,
                            isLoading = false,
                            error = appString(R.string.viewer_error_load_media),
                        )
                    }
                    return@onSuccess
                }
                _uiState.update { it.copy(recordIndex = rec.index, record = rec, isLoading = false, error = null) }
                loadMetadata(requestedSession, rec.index)
            }.onFailure { ex ->
                if (source.sessionIdentity.value != requestedSession) return@onFailure
                val rawMessage = ex.localizedMessage.orEmpty()
                val userMessage = if (rawMessage.contains("Unexpected JSON token", ignoreCase = true)) {
                    appString(R.string.viewer_error_incompatible)
                } else {
                    rawMessage.ifBlank { appString(R.string.viewer_error_load_media) }
                }
                _uiState.update {
                    it.copy(isLoading = false, error = userMessage)
                }
            }
        }
    }

    /**
     * Where [record] is in the catalogue now. These actions name an item by
     * its position, which moves when others are added or removed: the one
     * kept since the item was opened could name its neighbour.
     */
    private suspend fun positionOf(record: MediaRecord): Result<Int> {
        val dbId = record.dbId ?: return Result.success(record.index)
        return source.getRecordDetail(record.index, dbId = dbId).map { it.index }
    }

    /** Hearts or un-hearts the item at once, and takes it back if the server refuses. */
    fun toggleFavorite() {
        val record = _uiState.value.record ?: return
        val wanted = !record.favorite
        _uiState.update { it.copy(record = it.record?.copy(favorite = wanted)) }
        workScope.launch {
            positionOf(record).mapCatching { source.setFavorite(it, wanted).getOrThrow() }.onFailure {
                _uiState.update {
                    it.copy(
                        record = it.record?.copy(favorite = !wanted),
                        notice = appString(R.string.viewer_error_favorite)
                    )
                }
            }
        }
    }

    /** Moves this item to the server's trash; [onMoved] runs once it is gone. */
    fun moveToTrash(onMoved: () -> Unit) {
        val dbId = _uiState.value.record?.dbId ?: return
        val requestedSession = source.sessionIdentity.value ?: return
        workScope.launch {
            _uiState.update { it.copy(isTrashing = true, notice = null) }
            source.moveToTrash(listOf(dbId))
                .onSuccess {
                    if (source.sessionIdentity.value != requestedSession) return@onSuccess
                    LibraryChanges.movedToTrash(listOf(dbId))
                    _uiState.update { it.copy(isTrashing = false, notice = appString(R.string.viewer_notice_trashed)) }
                    onMoved()
                }
                .onFailure {
                    if (source.sessionIdentity.value != requestedSession) return@onFailure
                    _uiState.update { it.copy(isTrashing = false, notice = appString(R.string.gallery_error_trash)) }
                }
        }
    }

    fun rename(newName: String) {
        val record = _uiState.value.record ?: return
        val requestedSession = source.sessionIdentity.value ?: return
        workScope.launch {
            _uiState.update { it.copy(isRenaming = true, notice = null) }
            positionOf(record).mapCatching { source.renameRecord(it, newName).getOrThrow() }
                .onSuccess {
                    if (source.sessionIdentity.value != requestedSession) return@onSuccess
                    // O nome vem do servidor (extensão preservada, colisão
                    // resolvida), então recarrega em vez de adivinhar.
                    loadDetail()
                    _uiState.update { it.copy(isRenaming = false, notice = appString(R.string.viewer_notice_renamed)) }
                }
                .onFailure { ex ->
                    if (source.sessionIdentity.value != requestedSession) return@onFailure
                    val motivo = when {
                        ex.localizedMessage?.contains("409") == true -> appString(R.string.viewer_error_name_taken)
                        ex.localizedMessage?.contains("400") == true -> appString(R.string.viewer_error_name_invalid)
                        else -> appString(R.string.viewer_error_rename)
                    }
                    _uiState.update { it.copy(isRenaming = false, notice = motivo) }
                }
        }
    }

    /**
     * Looks once, when the information panel opens, for this item's copy on
     * the device: the upload this device made of it (by content hash, as the
     * gallery's badges do), and that file in the media store if it is still
     * there. Reading the whole upload history for every photo swiped past
     * would be wasted work.
     */
    fun loadBackupState() {
        val record = _uiState.value.record ?: return
        if (_uiState.value.deviceChecked) return
        val requestedSession = source.sessionIdentity.value ?: return
        workScope.launch {
            val copy = try {
                val hash = record.contentHash?.takeIf { it.isNotBlank() }
                val localUri = hash?.let { source.findLocalUriBySha256(it) }
                localUri?.let { withContext(Dispatchers.IO) { readDeviceMedia(it) } }
            } catch (cancelled: kotlinx.coroutines.CancellationException) {
                throw cancelled
            } catch (_: Exception) {
                null
            }
            if (source.sessionIdentity.value != requestedSession) return@launch
            _uiState.update { it.copy(deviceChecked = true, deviceCopy = copy) }
        }
    }

    fun showNotice(message: String) {
        _uiState.update { it.copy(notice = message) }
    }

    fun clearNotice() {
        _uiState.update { it.copy(notice = null) }
    }

    private fun loadMetadata(requestedSession: String, liveIndex: Int) {
        workScope.launch {
            _uiState.update { it.copy(isLoadingMetadata = true) }
            source.getRecordMetadata(liveIndex, dbId = _uiState.value.record?.dbId).onSuccess { meta ->
                if (source.sessionIdentity.value != requestedSession) return@onSuccess
                _uiState.update { it.copy(metadata = meta, isLoadingMetadata = false) }
            }.onFailure {
                _uiState.update { it.copy(isLoadingMetadata = false) }
            }
        }
    }

    /**
     * Loads the similar items once, when the information panel first opens:
     * a similarity search per photo swiped past would be wasted work.
     */
    fun loadSimilars() {
        val state = _uiState.value
        val liveRecord = state.record ?: return
        if (state.isLoadingSimilars || state.similarRecords.isNotEmpty()) return
        val requestedSession = source.sessionIdentity.value ?: return
        similarsJob.launch(workScope) {
            _uiState.update { it.copy(isLoadingSimilars = true) }
            // A quick answer first: the exact one reads far more from the server's disk.
            source.searchSimilar(liveRecord.index, topK = 15, dbId = liveRecord.dbId, quick = true).onSuccess { resp ->
                if (source.sessionIdentity.value != requestedSession) return@onSuccess
                _uiState.update { it.copy(similarRecords = resp.results) }
            }
            source.searchSimilar(liveRecord.index, topK = 15, dbId = liveRecord.dbId).onSuccess { resp ->
                if (source.sessionIdentity.value != requestedSession) return@onSuccess
                _uiState.update { it.copy(similarRecords = resp.results, isLoadingSimilars = false) }
            }.onFailure {
                _uiState.update { it.copy(isLoadingSimilars = false) }
            }
        }
    }

    /** The panel closed or the person swiped on: the server stops looking for this one. */
    fun stopLoadingSimilars() {
        if (!_uiState.value.isLoadingSimilars) return
        similarsJob.cancel()
        _uiState.update { it.copy(isLoadingSimilars = false, similarRecords = emptyList()) }
    }

    private fun clearPrivateState() {
        _uiState.value = MediaDetailUiState(
            recordIndex = recordIndex,
            isLoading = false,
            error = "AUTH_REQUIRED",
        )
    }

    class Factory(
        private val recordIndex: Int,
        private val repository: IrisRepository,
        private val readDeviceMedia: (String) -> DeviceMediaDetails? = { null },
        private val dbId: Int? = null,
    ) : ViewModelProvider.Factory {
        @Suppress("UNCHECKED_CAST")
        override fun <T : ViewModel> create(modelClass: Class<T>): T {
            return MediaDetailViewModel(recordIndex, repository, readDeviceMedia, dbId) as T
        }
    }
}

/**
 * Bounded LRU pool of [MediaDetailViewModel]s scoped to a single viewer screen.
 *
 * Swiping through hundreds of photos in HorizontalPager otherwise registered
 * one keyed ViewModel per visited photo in ViewModelStore forever, retaining
 * metadata, similars and active sessionIdentity collectors.
 */
class ViewerDetailPoolViewModel(
    private val repository: IrisRepository,
    private val readDeviceMedia: (String) -> DeviceMediaDetails? = { null },
    private val maxEntries: Int = 12,
) : ViewModel() {

    private val pool = LinkedHashMap<String, MediaDetailViewModel>(maxEntries + 2, 0.75f, true)

    fun get(recordIndex: Int): MediaDetailViewModel = get(ViewerItem.Server(recordIndex))

    internal fun get(item: ViewerItem.Server): MediaDetailViewModel {
        pool[item.key]?.let { return it }
        val created = MediaDetailViewModel(item.index, repository, readDeviceMedia, dbId = item.dbId)
        pool[item.key] = created
        while (pool.size > maxEntries) {
            val eldest = pool.entries.iterator().next()
            pool.remove(eldest.key)
            eldest.value.dispose()
        }
        return created
    }

    override fun onCleared() {
        pool.values.forEach { it.dispose() }
        pool.clear()
        super.onCleared()
    }

    class Factory(
        private val repository: IrisRepository,
        private val maxEntries: Int = 12,
        private val readDeviceMedia: (String) -> DeviceMediaDetails? = { null },
    ) : ViewModelProvider.Factory {
        @Suppress("UNCHECKED_CAST")
        override fun <T : ViewModel> create(modelClass: Class<T>): T {
            return ViewerDetailPoolViewModel(repository, readDeviceMedia, maxEntries) as T
        }
    }
}
