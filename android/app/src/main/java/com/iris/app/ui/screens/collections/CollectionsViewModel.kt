package com.iris.app.ui.screens.collections

import com.iris.app.ui.components.albumError
import com.iris.app.ui.state.userMessage
import androidx.lifecycle.ViewModel
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.viewModelScope
import com.iris.app.R
import com.iris.app.data.LibraryChanges
import com.iris.app.data.model.IrisCollection
import com.iris.app.data.model.IrisConcept
import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.RecordsResponse
import com.iris.app.data.model.SmartAlbum
import com.iris.app.data.repository.IrisRepository
import com.iris.app.performance.Metric
import com.iris.app.performance.PerformanceMonitor
import com.iris.app.ui.state.LatestJob
import com.iris.app.ui.text.appPlural
import com.iris.app.ui.text.appString
import kotlinx.coroutines.async
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch

data class CollectionsUiState(
    val collections: List<IrisCollection> = emptyList(),
    /** Fixado: the albums the library makes by itself, in the server's order. */
    val smartAlbums: List<SmartAlbum> = emptyList(),
    val concepts: List<IrisConcept> = emptyList(),
    val selectedTab: Int = 0, // 0 = Coleções, 1 = Conceitos
    val isLoading: Boolean = false,
    val isRefreshing: Boolean = false,
    val error: String? = null,
    /** Something to tell once: an album that could not be made. */
    val message: String? = null
)

/**
 * [members] with the next [page] after them. Pages are cut by position, so an
 * item that arrived since the last one pushes its last items into this one:
 * they are not repeated (a grid cannot hold two items with the same key).
 */
internal fun withPage(members: List<MediaRecord>, page: List<MediaRecord>): List<MediaRecord> {
    val ids = members.mapNotNullTo(HashSet()) { it.dbId }
    val positions = members.mapTo(HashSet()) { it.index }
    return members + page.filter { (it.dbId == null || ids.add(it.dbId)) && positions.add(it.index) }
}

data class CollectionMediaUiState(
    val collectionId: Int,
    val collectionName: String,
    val members: List<MediaRecord> = emptyList(),
    val isLoading: Boolean = false,
    val isLoadingMore: Boolean = false,
    val page: Int = 1,
    val totalPages: Int = 1,
    val totalRecords: Int = 0,
    val error: String? = null,
    /** A one-time note for the user ("Capa do álbum alterada"); cleared once shown. */
    val message: String? = null
) {
    /**
     * Only with nothing to show: a later page that fails must not hide the
     * pages already on screen behind an error that, retried, starts over.
     */
    val showsErrorScreen: Boolean get() = error != null && members.isEmpty()
}

class CollectionsViewModel(
    private val repository: IrisRepository
) : ViewModel() {

    private val _uiState = MutableStateFlow(CollectionsUiState())
    val uiState: StateFlow<CollectionsUiState> = _uiState.asStateFlow()

    init {
        val initialSession = repository.credentialsStore.sessionIdentity.value
        if (initialSession != null) loadData()
        viewModelScope.launch {
            var previousSession = initialSession
            repository.credentialsStore.sessionIdentity.collect { identity ->
                if (identity == previousSession) return@collect
                previousSession = identity
                if (identity == null) {
                    _uiState.value = CollectionsUiState(error = appString(R.string.error_auth_required_backup))
                } else {
                    _uiState.value = CollectionsUiState()
                    loadData()
                }
            }
        }
    }

    private var shownBefore = false

    /**
     * The tab came on screen. The first time the data is already loading; on
     * a return it reloads quietly, so a cover chosen inside an album shows.
     */
    fun onShown() {
        if (shownBefore) loadData() else shownBefore = true
    }

    /** Makes an album; [onCreated] opens it. */
    fun createAlbum(name: String, onCreated: (Int) -> Unit) {
        viewModelScope.launch {
            repository.createCollection(name)
                .onSuccess(onCreated)
                .onFailure { cause -> _uiState.update { it.copy(message = albumError(cause)) } }
        }
    }

    fun messageShown() {
        _uiState.update { it.copy(message = null) }
    }

    fun setTab(tab: Int) {
        _uiState.update { it.copy(selectedTab = tab) }
    }

    fun loadData(isRefresh: Boolean = false) {
        val requestedSession = repository.credentialsStore.sessionIdentity.value ?: return
        viewModelScope.launch {
            _uiState.update { it.copy(isLoading = !isRefresh, isRefreshing = isRefresh, error = null) }

            val smartRequest = async { repository.getSmartAlbums() }
            val collectionsResult = repository.getCollections()
            // An older server has no smart albums: the user's own albums still show.
            val smartAlbums = smartRequest.await().getOrNull()
            if (repository.credentialsStore.sessionIdentity.value != requestedSession) return@launch
            val collections = collectionsResult.getOrDefault(emptyList())

            if (collectionsResult.isSuccess) {
                _uiState.update {
                    it.copy(
                        collections = collections,
                        smartAlbums = smartAlbums ?: it.smartAlbums,
                        isLoading = false,
                        isRefreshing = false,
                        error = null
                    )
                }
            } else {
                _uiState.update {
                    it.copy(
                        isLoading = false,
                        isRefreshing = false,
                        error = appString(R.string.collections_error_load_server)
                    )
                }
            }
        }
    }

    class Factory(private val repository: IrisRepository) : ViewModelProvider.Factory {
        @Suppress("UNCHECKED_CAST")
        override fun <T : ViewModel> create(modelClass: Class<T>): T {
            return CollectionsViewModel(repository) as T
        }
    }
}

class CollectionMediaViewModel(
    private val collectionId: Int,
    private val collectionName: String,
    private val repository: IrisRepository,
    val performanceMonitor: PerformanceMonitor,
    /** Shows one kind of document instead of an album. */
    private val documentKind: String? = null,
    /** Shows a smart album ("camera", "videos"...) instead of an album. */
    private val smartAlbum: String? = null,
    /** Shows any other list (a subject, a day) instead of an album: its pages, by number. */
    private val listing: (suspend (page: Int) -> Result<RecordsResponse>)? = null
) : ViewModel() {
    // One page request at a time: reloading cancels a next page still on its
    // way, which would otherwise be appended to the fresh first page.
    private val pageJob = LatestJob()

    private val _uiState = MutableStateFlow(
        CollectionMediaUiState(collectionId = collectionId, collectionName = collectionName)
    )
    val uiState: StateFlow<CollectionMediaUiState> = _uiState.asStateFlow()
    private var firstContentFinish: (() -> Unit)? = null

    init {
        val initialSession = repository.credentialsStore.sessionIdentity.value
        if (initialSession != null) loadMembers()
        viewModelScope.launch {
            var previousSession = initialSession
            repository.credentialsStore.sessionIdentity.collect { identity ->
                if (identity == previousSession) return@collect
                previousSession = identity
                if (identity == null) clearPrivateState()
                else {
                    _uiState.value = CollectionMediaUiState(collectionId, collectionName)
                    loadMembers()
                }
            }
        }
    }

    init {
        viewModelScope.launch {
            LibraryChanges.trashed.collect { gone ->
                _uiState.update { state ->
                    val kept = state.members.filterNot { it.dbId in gone }
                    state.copy(
                        members = kept,
                        totalRecords = (state.totalRecords - (state.members.size - kept.size)).coerceAtLeast(0),
                    )
                }
            }
        }
    }

    fun loadMembers() {
        loadPage(page = 1)
    }

    fun loadNextPage() {
        val current = _uiState.value
        if (current.isLoading || current.isLoadingMore || current.page >= current.totalPages) return
        loadPage(page = current.page + 1)
    }

    private fun loadPage(page: Int) {
        val requestedSession = repository.credentialsStore.sessionIdentity.value ?: run {
            clearPrivateState()
            return
        }
        val finishMembers = performanceMonitor.begin(Metric.CollectionMembers)
        if (page == 1 && _uiState.value.members.isEmpty()) {
            firstContentFinish = performanceMonitor.begin(Metric.CollectionFirstContent)
        }
        pageJob.launch(viewModelScope) {
            _uiState.update {
                it.copy(
                    isLoading = page == 1,
                    isLoadingMore = page > 1,
                    error = null
                )
            }
            val request = if (listing != null) {
                listing.invoke(page)
            } else if (documentKind != null) {
                repository.getDocumentsPage(documentKind, page)
            } else if (smartAlbum != null) {
                repository.getSmartAlbumPage(smartAlbum, page)
            } else {
                repository.getCollectionMembersPage(collectionId, page)
            }
            request.onSuccess { response ->
                finishMembers()
                if (repository.credentialsStore.sessionIdentity.value != requestedSession) return@onSuccess
                _uiState.update {
                    it.copy(
                        members = if (page == 1) response.records else withPage(it.members, response.records),
                        isLoading = false,
                        isLoadingMore = false,
                        page = response.page,
                        totalPages = response.totalPages,
                        totalRecords = response.total,
                        error = null
                    )
                }
            }.onFailure { ex ->
                if (repository.credentialsStore.sessionIdentity.value != requestedSession) return@onFailure
                _uiState.update {
                    it.copy(
                        isLoading = false,
                        isLoadingMore = false,
                        error = userMessage(ex, appString(R.string.collection_error_load_members))
                    )
                }
            }
        }
    }

    private fun clearPrivateState() {
        _uiState.value = CollectionMediaUiState(
            collectionId = collectionId,
            collectionName = "",
            error = appString(R.string.error_auth_required_backup),
        )
    }

    /** Only a person's own album has a cover to choose: not a smart album or a kind of document. */
    val canChooseCover: Boolean get() = collectionId > 0 && documentKind == null && smartAlbum == null && listing == null

    fun renameAlbum(name: String) {
        if (!canChooseCover) return
        viewModelScope.launch {
            repository.renameCollection(collectionId, name)
                .onSuccess { _uiState.update { it.copy(collectionName = name) } }
                .onFailure { cause -> _uiState.update { it.copy(message = albumError(cause)) } }
        }
    }

    /** Removes the album, not its photos; [onDeleted] leaves the screen. */
    fun deleteAlbum(onDeleted: () -> Unit) {
        if (!canChooseCover) return
        viewModelScope.launch {
            repository.deleteCollection(collectionId)
                .onSuccess { onDeleted() }
                .onFailure { cause -> _uiState.update { it.copy(message = albumError(cause)) } }
        }
    }

    /** "Usar como capa": the album shows [record] as its cover from now on. */
    fun useAsCover(record: MediaRecord) {
        val dbId = record.dbId ?: return
        if (!canChooseCover) return
        viewModelScope.launch {
            val result = repository.setCollectionCover(collectionId, dbId)
            _uiState.update {
                it.copy(
                    message = appString(
                        if (result.isSuccess) R.string.album_cover_changed else R.string.album_cover_failed
                    )
                )
            }
        }
    }

    /** "Tirar do álbum": the items leave this album and stay in the library. */
    fun removeFromAlbum(records: List<MediaRecord>) {
        val dbIds = records.mapNotNull { it.dbId }
        if (!canChooseCover || dbIds.isEmpty()) return
        viewModelScope.launch {
            val result = repository.removeFromCollection(collectionId, dbIds)
            _uiState.update { state ->
                if (result.isSuccess) {
                    state.copy(
                        members = state.members.filterNot { it.dbId in dbIds },
                        totalRecords = (state.totalRecords - dbIds.size).coerceAtLeast(0),
                        message = appPlural(R.plurals.selection_removed_from_album, dbIds.size, dbIds.size),
                    )
                } else {
                    state.copy(message = appString(R.string.selection_error_remove_album))
                }
            }
        }
    }

    fun messageShown() {
        _uiState.update { it.copy(message = null) }
    }

    fun onFirstContentDrawn() {
        firstContentFinish?.invoke()
        firstContentFinish = null
    }

    class Factory(
        private val collectionId: Int,
        private val collectionName: String,
        private val repository: IrisRepository,
        private val performanceMonitor: PerformanceMonitor,
        private val documentKind: String? = null,
        private val smartAlbum: String? = null,
        private val listing: (suspend (page: Int) -> Result<RecordsResponse>)? = null
    ) : ViewModelProvider.Factory {
        @Suppress("UNCHECKED_CAST")
        override fun <T : ViewModel> create(modelClass: Class<T>): T {
            return CollectionMediaViewModel(
                collectionId, collectionName, repository, performanceMonitor, documentKind, smartAlbum, listing
            ) as T
        }
    }
}
