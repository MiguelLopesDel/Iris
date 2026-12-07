package com.iris.app.ui.screens.detail

import androidx.lifecycle.ViewModel
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.viewModelScope
import com.iris.app.R
import com.iris.app.data.local.DeviceMediaDetails
import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.RecordMetadataResponse
import com.iris.app.data.repository.IrisRepository
import com.iris.app.data.LibraryChanges
import com.iris.app.ui.state.LatestJob
import com.iris.app.ui.text.appString
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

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
    private val repository: IrisRepository,
    /** Reads a device item from the media store; the default finds none (tests, no device). */
    private val readDeviceMedia: (String) -> DeviceMediaDetails? = { null },
) : ViewModel() {

    private val _uiState = MutableStateFlow(MediaDetailUiState(recordIndex = recordIndex))
    val uiState: StateFlow<MediaDetailUiState> = _uiState.asStateFlow()

    // Owned scope so a bounded pager pool can cancel evicted instances instead
    // of retaining every swiped photo's collector until the screen closes.
    private val workScope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)

    // Declared before init, which calls loadDetail(): a property initialised
    // after it would still be null there.
    private val detailJob = LatestJob()

    init {
        val initialSession = repository.credentialsStore.sessionIdentity.value
        if (initialSession != null) loadDetail()
        workScope.launch {
            var previousSession = initialSession
            repository.credentialsStore.sessionIdentity.collect { identity ->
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
        val requestedSession = repository.credentialsStore.sessionIdentity.value ?: run {
            clearPrivateState()
            return
        }
        // The latest load wins: the one started on opening could land after
        // the one a rename started and bring the old name back.
        detailJob.launch(workScope) {
            _uiState.update { it.copy(isLoading = true, error = null) }
            repository.getRecordDetail(recordIndex).onSuccess { rec ->
                if (repository.credentialsStore.sessionIdentity.value != requestedSession) return@onSuccess
                _uiState.update { it.copy(record = rec, isLoading = false, error = null) }
                loadMetadata(requestedSession)
            }.onFailure { ex ->
                if (repository.credentialsStore.sessionIdentity.value != requestedSession) return@onFailure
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

    /** Hearts or un-hearts the item at once, and takes it back if the server refuses. */
    fun toggleFavorite() {
        val record = _uiState.value.record ?: return
        val wanted = !record.favorite
        _uiState.update { it.copy(record = it.record?.copy(favorite = wanted)) }
        workScope.launch {
            repository.setFavorite(record.index, wanted).onFailure {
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
        val requestedSession = repository.credentialsStore.sessionIdentity.value ?: return
        workScope.launch {
            _uiState.update { it.copy(isTrashing = true, notice = null) }
            repository.moveToTrash(listOf(dbId))
                .onSuccess {
                    if (repository.credentialsStore.sessionIdentity.value != requestedSession) return@onSuccess
                    LibraryChanges.changed()
                    _uiState.update { it.copy(isTrashing = false, notice = appString(R.string.viewer_notice_trashed)) }
                    onMoved()
                }
                .onFailure {
                    if (repository.credentialsStore.sessionIdentity.value != requestedSession) return@onFailure
                    _uiState.update { it.copy(isTrashing = false, notice = appString(R.string.gallery_error_trash)) }
                }
        }
    }

    fun rename(newName: String) {
        val record = _uiState.value.record ?: return
        val requestedSession = repository.credentialsStore.sessionIdentity.value ?: return
        workScope.launch {
            _uiState.update { it.copy(isRenaming = true, notice = null) }
            repository.renameRecord(record.index, newName)
                .onSuccess {
                    if (repository.credentialsStore.sessionIdentity.value != requestedSession) return@onSuccess
                    // O nome vem do servidor (extensão preservada, colisão
                    // resolvida), então recarrega em vez de adivinhar.
                    loadDetail()
                    _uiState.update { it.copy(isRenaming = false, notice = appString(R.string.viewer_notice_renamed)) }
                }
                .onFailure { ex ->
                    if (repository.credentialsStore.sessionIdentity.value != requestedSession) return@onFailure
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
        val requestedSession = repository.credentialsStore.sessionIdentity.value ?: return
        workScope.launch {
            val copy = try {
                val hash = record.contentHash?.takeIf { it.isNotBlank() }
                val localUri = hash?.let { repository.findLocalUriBySha256(it) }
                localUri?.let { withContext(Dispatchers.IO) { readDeviceMedia(it) } }
            } catch (cancelled: kotlinx.coroutines.CancellationException) {
                throw cancelled
            } catch (_: Exception) {
                null
            }
            if (repository.credentialsStore.sessionIdentity.value != requestedSession) return@launch
            _uiState.update { it.copy(deviceChecked = true, deviceCopy = copy) }
        }
    }

    fun showNotice(message: String) {
        _uiState.update { it.copy(notice = message) }
    }

    fun clearNotice() {
        _uiState.update { it.copy(notice = null) }
    }

    private fun loadMetadata(requestedSession: String) {
        workScope.launch {
            _uiState.update { it.copy(isLoadingMetadata = true) }
            repository.getRecordMetadata(recordIndex).onSuccess { meta ->
                if (repository.credentialsStore.sessionIdentity.value != requestedSession) return@onSuccess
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
        if (state.record == null || state.isLoadingSimilars || state.similarRecords.isNotEmpty()) return
        val requestedSession = repository.credentialsStore.sessionIdentity.value ?: return
        workScope.launch {
            _uiState.update { it.copy(isLoadingSimilars = true) }
            repository.searchSimilar(recordIndex, topK = 15).onSuccess { resp ->
                if (repository.credentialsStore.sessionIdentity.value != requestedSession) return@onSuccess
                _uiState.update { it.copy(similarRecords = resp.results, isLoadingSimilars = false) }
            }.onFailure {
                _uiState.update { it.copy(isLoadingSimilars = false) }
            }
        }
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
    ) : ViewModelProvider.Factory {
        @Suppress("UNCHECKED_CAST")
        override fun <T : ViewModel> create(modelClass: Class<T>): T {
            return MediaDetailViewModel(recordIndex, repository, readDeviceMedia) as T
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

    private val pool = LinkedHashMap<Int, MediaDetailViewModel>(maxEntries + 2, 0.75f, true)

    fun get(recordIndex: Int): MediaDetailViewModel {
        pool[recordIndex]?.let { return it }
        val created = MediaDetailViewModel(recordIndex, repository, readDeviceMedia)
        pool[recordIndex] = created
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
