package com.iris.app.ui.screens.search

import androidx.lifecycle.ViewModel
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.viewModelScope
import com.iris.app.R
import com.iris.app.data.model.IrisCollection
import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.Person
import com.iris.app.data.model.SearchFacets
import com.iris.app.data.model.SearchFilters
import com.iris.app.data.model.SearchResponse
import com.iris.app.data.model.ServerCapabilities
import com.iris.app.data.repository.IrisRepository
import com.iris.app.data.repository.RepositorySearchDataSource
import com.iris.app.data.repository.SearchDataSource
import com.iris.app.data.repository.SearchPreferences
import com.iris.app.data.repository.ServerSettingsRepository
import com.iris.app.data.search.PhoneSearch
import com.iris.app.data.search.PhoneTextCoverage
import com.iris.app.ui.state.LatestJob
import com.iris.app.ui.state.isServerUnreachable
import com.iris.app.ui.state.isUnreadableResponse
import com.iris.app.ui.text.appString
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.flowOf
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import retrofit2.HttpException

/**
 * What a typed search looks at, aligned with the web client's search modes.
 * [QUICK], the default, runs instant SQLite word matching and needs no search
 * model; [COMPLETE] blends visual, description and text signals; the others
 * narrow to a single signal.
 */
enum class SearchMode(val usesSearchModel: Boolean) {
    QUICK(usesSearchModel = false),
    COMPLETE(usesSearchModel = true),
    SCENE(usesSearchModel = true),
    DESCRIPTION(usesSearchModel = true),
    WRITTEN(usesSearchModel = false),
    FILENAME(usesSearchModel = false);

    fun isAvailable(capabilities: ServerCapabilities): Boolean {
        if (capabilities.semanticSearch) return true
        if (this == DESCRIPTION && capabilities.annotationSynonyms) return true
        return !usesSearchModel
    }

    val debounceMs: Long
        get() = if (usesSearchModel) NEURAL_DEBOUNCE_MS else INSTANT_DEBOUNCE_MS

    companion object {
        const val INSTANT_DEBOUNCE_MS = 180L
        const val NEURAL_DEBOUNCE_MS = 420L
    }
}

enum class VisualSearchKind {
    IMAGE,
    FACE,
}

data class VisualSearchQuery(
    val kind: VisualSearchKind,
    val label: String,
)

data class SearchUiState(
    val query: String = "",
    val mode: SearchMode = SearchMode.QUICK,
    /** Which mode produced [results]; differs from [mode] after tapping "Search also by photo". */
    val activeResultMode: SearchMode? = null,
    val capabilities: ServerCapabilities = ServerCapabilities(),
    val mediaType: String = "all",
    val balance: Float = SearchPreferences.DEFAULT.balance,
    val threshold: Float = SearchPreferences.DEFAULT.threshold,
    val textBonus: Float = SearchPreferences.DEFAULT.textBonus,
    val lexicalWeight: Float = 0.25f,
    val results: List<MediaRecord> = emptyList(),
    /** Optional close-in-meaning matches shown below [results] in [SearchMode.QUICK]. */
    val closeInMeaning: List<MediaRecord> = emptyList(),
    val total: Int = 0,
    val untranslated: Boolean = false,
    /** True when [SearchMode.QUICK] found few matches and semantic search is available. */
    val offerPhotoSearch: Boolean = false,
    /** Set when results come from a photo/face upload rather than text. */
    val visualSearch: VisualSearchQuery? = null,
    val isSearching: Boolean = false,
    val error: String? = null,
    val hasSearched: Boolean = false,
    /** Set when the server did not take part: [results] are this phone's own photos and videos. */
    val phoneOnly: PhoneTextCoverage? = null,
    /** Period, place, origin, person and album; they narrow the search, or list the library without text. */
    val filters: SearchFilters = SearchFilters(),
    val showFilterPanel: Boolean = false,
    /** What the panel offers; null until it is first opened. */
    val facets: SearchFacets? = null,
    val persons: List<Person> = emptyList(),
    /** The user's albums, refreshed on every opening (making one does not announce it). */
    val albums: List<IrisCollection> = emptyList()
) {
    /** A search runs with text or, without it, with at least one filter. */
    val canSearch: Boolean get() = query.trim().length >= MIN_QUERY_LENGTH || !filters.isEmpty

    /** Primary results followed by close-in-meaning matches for viewer swipe context. */
    val allResults: List<MediaRecord>
        get() = if (closeInMeaning.isEmpty()) results else results + closeInMeaning

    /**
     * The state right after the query is edited. A search still running for
     * the old text is cancelled, so it must stop showing as running: nothing
     * else would end it until the next search.
     */
    fun withQuery(newQuery: String): SearchUiState {
        val text = newQuery.trim()
        return when {
            text.isEmpty() -> copy(
                query = newQuery,
                activeResultMode = null,
                phoneOnly = null,
                results = emptyList(),
                closeInMeaning = emptyList(),
                total = 0,
                untranslated = false,
                offerPhotoSearch = false,
                visualSearch = null,
                hasSearched = false,
                error = null,
                isSearching = false,
            )
            text.length < MIN_QUERY_LENGTH -> copy(
                query = newQuery,
                visualSearch = null,
                isSearching = false,
            )
            else -> copy(
                query = newQuery,
                visualSearch = null,
            )
        }
    }

    /** The saved search settings, which the search sends from then on. */
    fun withPreferences(preferences: SearchPreferences): SearchUiState = copy(
        balance = preferences.balance,
        threshold = preferences.threshold,
        textBonus = preferences.textBonus,
    )

    companion object {
        const val MIN_QUERY_LENGTH = 2
    }
}

private data class VisualSearchPayload(
    val kind: VisualSearchKind,
    val bytes: ByteArray,
    val filename: String,
    val mimeType: String,
)

class SearchViewModel(
    private val dataSource: SearchDataSource,
    // The saved settings, and where a balance the user picks is kept. They
    // were stored but never read: each visit started from the defaults.
    searchPreferences: Flow<SearchPreferences> = flowOf(SearchPreferences.DEFAULT),
    private val saveBalance: suspend (Float) -> Unit = {},
    /** Searches this phone's photos when there is no server to ask. */
    private val phoneSearch: PhoneSearch? = null,
) : ViewModel() {

    constructor(
        repository: IrisRepository,
        searchPreferences: Flow<SearchPreferences> = flowOf(SearchPreferences.DEFAULT),
        saveBalance: suspend (Float) -> Unit = {},
        phoneSearch: PhoneSearch? = null,
    ) : this(RepositorySearchDataSource(repository), searchPreferences, saveBalance, phoneSearch)

    private val _uiState = MutableStateFlow(SearchUiState())
    val uiState: StateFlow<SearchUiState> = _uiState.asStateFlow()

    // Text, visual and random searches share it: whichever started last is the one shown.
    private val searchJob = LatestJob()
    private var preferences = SearchPreferences.DEFAULT
    private var lastVisualPayload: VisualSearchPayload? = null

    /** The last request found no server: the phone answers first, and the server is still asked. */
    private var serverAway = false

    init {
        viewModelScope.launch {
            searchPreferences.collect { saved ->
                preferences = saved
                _uiState.update { it.withPreferences(saved) }
            }
        }
        refreshCapabilities()
        var previousSession = dataSource.sessionIdentity.value
        viewModelScope.launch {
            dataSource.sessionIdentity.collect { identity ->
                if (identity == previousSession) return@collect
                previousSession = identity
                searchJob.cancel()
                lastVisualPayload = null
                _uiState.value = SearchUiState().withPreferences(preferences)
                if (identity != null) {
                    refreshCapabilities()
                }
            }
        }
    }

    private fun refreshCapabilities() {
        val requestedSession = dataSource.sessionIdentity.value
        viewModelScope.launch {
            dataSource.getServerInfo().onSuccess { info ->
                if (dataSource.sessionIdentity.value != requestedSession) return@onSuccess
                val caps = info.capabilities ?: return@onSuccess
                _uiState.update { state ->
                    val nextMode = if (state.mode.isAvailable(caps)) state.mode else SearchMode.QUICK
                    state.copy(capabilities = caps, mode = nextMode)
                }
            }
        }
    }

    fun onQueryChange(newQuery: String) {
        searchJob.cancel()
        lastVisualPayload = null
        _uiState.update { it.withQuery(newQuery) }
        // Clearing the text with filters on lists what the filters keep.
        if (newQuery.isBlank() && !_uiState.value.filters.isEmpty) {
            performSearch()
            return
        }
        if (newQuery.trim().length >= SearchUiState.MIN_QUERY_LENGTH) {
            val debounceMs = _uiState.value.mode.debounceMs
            searchJob.launch(viewModelScope) {
                delay(debounceMs)
                performSearch()
            }
        }
    }

    fun setMode(mode: SearchMode) {
        if (!mode.isAvailable(_uiState.value.capabilities)) return
        _uiState.update { it.copy(mode = mode) }
        if (_uiState.value.query.isNotBlank()) {
            performSearch()
        }
    }

    fun setMediaType(type: String) {
        _uiState.update { it.copy(mediaType = type) }
        val visual = lastVisualPayload
        when {
            visual != null && visual.kind == VisualSearchKind.IMAGE -> runVisualSearch(visual)
            _uiState.value.canSearch -> performSearch()
        }
    }

    fun openFilterPanel() {
        _uiState.update { it.copy(showFilterPanel = true) }
        viewModelScope.launch {
            dataSource.getCollections().onSuccess { albums -> _uiState.update { it.copy(albums = albums) } }
        }
        if (_uiState.value.facets != null) return
        viewModelScope.launch {
            val facets = dataSource.getSearchFacets().getOrNull()
            val persons = dataSource.getPersons().getOrDefault(emptyList()).filter { it.name.isNotBlank() }
            _uiState.update { it.copy(facets = facets ?: SearchFacets(), persons = persons) }
        }
    }

    fun closeFilterPanel() {
        _uiState.update { it.copy(showFilterPanel = false) }
    }

    /** The panel's "Ver resultados", or removing one filter's chip. */
    fun applyFilters(filters: SearchFilters) {
        _uiState.update { it.copy(filters = filters, showFilterPanel = false) }
        if (_uiState.value.canSearch) {
            lastVisualPayload = null
            _uiState.update { it.copy(visualSearch = null) }
            performSearch()
        } else if (lastVisualPayload == null) {
            searchJob.cancel()
            _uiState.update {
                it.copy(
                    results = emptyList(),
                    closeInMeaning = emptyList(),
                    total = 0,
                    untranslated = false,
                    offerPhotoSearch = false,
                    activeResultMode = null,
                    hasSearched = false,
                    isSearching = false,
                )
            }
        }
    }

    fun setBalance(balance: Float) {
        _uiState.update { it.copy(balance = balance) }
        viewModelScope.launch { saveBalance(balance) }
    }

    /** Drops results that left the library (moved to the trash from a selection). */
    fun dropResults(indexes: Set<Int>) {
        _uiState.update { state ->
            state.copy(
                results = state.results.filterNot { it.index in indexes },
                closeInMeaning = state.closeInMeaning.filterNot { it.index in indexes },
            )
        }
    }

    /** Runs the current text query once in [SearchMode.COMPLETE] from a quick-search offer. */
    fun searchAlsoByPhoto() {
        val state = _uiState.value
        if (state.query.isBlank() || !state.capabilities.semanticSearch) return
        performSearch(modeOverride = SearchMode.COMPLETE)
    }

    fun searchByImage(bytes: ByteArray, filename: String = "query.jpg", mimeType: String = "image/jpeg") {
        if (!_uiState.value.capabilities.imageSearch) return
        val payload = VisualSearchPayload(VisualSearchKind.IMAGE, bytes, filename, mimeType)
        lastVisualPayload = payload
        runVisualSearch(payload)
    }

    fun searchByFace(bytes: ByteArray, filename: String = "face.jpg", mimeType: String = "image/jpeg") {
        if (!_uiState.value.capabilities.faceSearch) return
        val payload = VisualSearchPayload(VisualSearchKind.FACE, bytes, filename, mimeType)
        lastVisualPayload = payload
        runVisualSearch(payload)
    }

    fun clearVisualSearch() {
        searchJob.cancel()
        lastVisualPayload = null
        _uiState.update {
            it.copy(
                visualSearch = null,
                activeResultMode = null,
                phoneOnly = null,
                results = emptyList(),
                closeInMeaning = emptyList(),
                total = 0,
                untranslated = false,
                offerPhotoSearch = false,
                hasSearched = false,
                error = null,
                isSearching = false,
            )
        }
        if (!_uiState.value.filters.isEmpty) {
            performSearch()
        }
    }

    private fun runVisualSearch(payload: VisualSearchPayload) {
        val requestedSession = dataSource.sessionIdentity.value ?: return
        searchJob.launch(viewModelScope) {
            val state = _uiState.value
            _uiState.update {
                it.copy(
                    query = "",
                    visualSearch = VisualSearchQuery(payload.kind, payload.filename),
                    phoneOnly = null,
                    activeResultMode = null,
                    closeInMeaning = emptyList(),
                    offerPhotoSearch = false,
                    untranslated = false,
                    isSearching = true,
                    error = null,
                )
            }
            val result = when (payload.kind) {
                VisualSearchKind.IMAGE -> dataSource.searchImage(
                    imageBytes = payload.bytes,
                    filename = payload.filename,
                    mimeType = payload.mimeType,
                    threshold = state.threshold,
                    balance = state.balance,
                    textBonus = state.textBonus,
                    lexicalWeight = state.lexicalWeight,
                    mediaType = state.mediaType,
                )
                VisualSearchKind.FACE -> dataSource.searchFace(
                    imageBytes = payload.bytes,
                    filename = payload.filename,
                    mimeType = payload.mimeType,
                )
            }
            result.onSuccess { resp ->
                if (dataSource.sessionIdentity.value != requestedSession) return@onSuccess
                _uiState.update {
                    it.copy(
                        results = resp.results,
                        closeInMeaning = emptyList(),
                        total = resp.total,
                        untranslated = false,
                        offerPhotoSearch = false,
                        isSearching = false,
                        hasSearched = true,
                        error = null,
                    )
                }
            }.onFailure { ex ->
                if (dataSource.sessionIdentity.value != requestedSession) return@onFailure
                _uiState.update {
                    it.copy(
                        results = emptyList(),
                        closeInMeaning = emptyList(),
                        total = 0,
                        isSearching = false,
                        hasSearched = true,
                        error = formatSearchError(ex, visualKind = payload.kind),
                    )
                }
            }
        }
    }

    fun searchRandom() {
        val requestedSession = dataSource.sessionIdentity.value ?: run {
            _uiState.update { it.copy(hasSearched = true, error = appString(R.string.search_error_needs_server)) }
            return
        }
        lastVisualPayload = null
        searchJob.launch(viewModelScope) {
            _uiState.update {
                it.copy(
                    isSearching = true,
                    error = null,
                    query = "",
                    visualSearch = null,
                    phoneOnly = null,
                    activeResultMode = null,
                    closeInMeaning = emptyList(),
                    offerPhotoSearch = false,
                    untranslated = false,
                )
            }
            dataSource.searchRandom(count = 30).onSuccess { resp ->
                if (dataSource.sessionIdentity.value != requestedSession) return@onSuccess
                _uiState.update {
                    it.copy(
                        results = resp.results,
                        closeInMeaning = emptyList(),
                        total = resp.total,
                        isSearching = false,
                        hasSearched = true,
                        error = null
                    )
                }
            }.onFailure { ex ->
                if (dataSource.sessionIdentity.value != requestedSession) return@onFailure
                _uiState.update {
                    it.copy(
                        isSearching = false,
                        hasSearched = true,
                        error = if (isServerUnreachable(ex)) appString(R.string.search_error_needs_server)
                        else ex.localizedMessage ?: appString(R.string.search_error_random)
                    )
                }
            }
        }
    }

    fun performSearch(modeOverride: SearchMode? = null) {
        val state = _uiState.value
        val q = state.query.trim()
        val filters = state.filters
        if (q.isBlank() && filters.isEmpty) {
            lastVisualPayload?.let(::runVisualSearch)
            return
        }
        val requestedSession = dataSource.sessionIdentity.value
        if (requestedSession == null) {
            searchJob.launch(viewModelScope) {
                _uiState.update { it.copy(isSearching = true, error = null) }
                if (!searchPhone(q, state, session = null)) {
                    _uiState.update {
                        it.copy(isSearching = false, hasSearched = true, error = appString(R.string.error_auth_required_backup))
                    }
                }
            }
            return
        }
        val effectiveMode = (modeOverride ?: state.mode).let { candidate ->
            if (candidate.isAvailable(state.capabilities)) candidate else SearchMode.QUICK
        }
        val filterParams = filters.toQuery()
        val mediaType = state.mediaType
        val capabilities = state.capabilities

        searchJob.launch(viewModelScope) {
            _uiState.update {
                it.copy(
                    isSearching = true,
                    error = null,
                    visualSearch = null,
                    closeInMeaning = emptyList(),
                    offerPhotoSearch = false,
                    untranslated = false,
                )
            }

            val phoneShown = serverAway && searchPhone(q, state, requestedSession)

            val result = when {
                // No text: what the filters keep, newest first, like the gallery.
                q.isBlank() -> dataSource.getRecords(
                    page = 1,
                    perPage = FILTERED_PAGE,
                    sortBy = "data",
                    mediaType = mediaType,
                    filters = filterParams,
                ).map { SearchResponse(total = it.total, results = it.records) }

                effectiveMode == SearchMode.QUICK -> dataSource.searchWords(
                    query = q,
                    fields = "all",
                    mediaType = mediaType,
                    filters = filterParams,
                )

                effectiveMode == SearchMode.WRITTEN -> dataSource.searchWords(
                    query = q,
                    fields = "written",
                    mediaType = mediaType,
                    filters = filterParams,
                )

                effectiveMode == SearchMode.COMPLETE -> dataSource.searchText(
                    query = q,
                    threshold = state.threshold,
                    balance = state.balance,
                    textBonus = state.textBonus,
                    lexicalWeight = state.lexicalWeight,
                    mediaType = mediaType,
                    filters = filterParams,
                )

                effectiveMode == SearchMode.SCENE -> dataSource.searchText(
                    query = q,
                    threshold = state.threshold,
                    balance = 1.0f,
                    textBonus = 0.0f,
                    lexicalWeight = 0.0f,
                    mediaType = mediaType,
                    filters = filterParams,
                )

                effectiveMode == SearchMode.DESCRIPTION -> if (capabilities.annotationSynonyms) {
                    dataSource.searchMeaning(
                        query = q,
                        strict = false,
                        mediaType = mediaType,
                        filters = filterParams,
                    )
                } else {
                    dataSource.searchText(
                        query = q,
                        threshold = state.threshold,
                        balance = 0.0f,
                        textBonus = 0.0f,
                        lexicalWeight = 0.0f,
                        mediaType = mediaType,
                        filters = filterParams,
                    )
                }

                else -> dataSource.searchFilename(
                    query = q,
                    mediaType = mediaType,
                    filters = filterParams,
                )
            }

            val response = result.getOrElse { ex ->
                if (dataSource.sessionIdentity.value != requestedSession) return@launch
                serverAway = isServerUnreachable(ex)
                if (serverAway && (phoneShown || searchPhone(q, state, requestedSession))) return@launch
                _uiState.update {
                    it.copy(
                        isSearching = false,
                        hasSearched = true,
                        phoneOnly = null,
                        error = formatSearchError(ex),
                    )
                }
                return@launch
            }

            if (dataSource.sessionIdentity.value != requestedSession) return@launch
            // Opened without the server, the app still does not know what it can do.
            if (serverAway) refreshCapabilities()
            serverAway = false
            val shouldOfferPhoto = q.isNotBlank() &&
                effectiveMode == SearchMode.QUICK &&
                capabilities.semanticSearch &&
                response.total < FEW_WORD_RESULTS

            _uiState.update {
                it.copy(
                    results = response.results,
                    closeInMeaning = emptyList(),
                    total = response.total,
                    untranslated = response.untranslated,
                    offerPhotoSearch = shouldOfferPhoto,
                    activeResultMode = if (q.isBlank()) null else effectiveMode,
                    phoneOnly = null,
                    isSearching = false,
                    hasSearched = true,
                    error = null,
                )
            }

            // Below the photos found by words, ask for annotations close in meaning without
            // delaying the initial word results. Any failure leaves the word matches untouched.
            if (q.isNotBlank() && effectiveMode == SearchMode.QUICK && capabilities.annotationSynonyms) {
                dataSource.searchMeaning(
                    query = q,
                    strict = true,
                    mediaType = mediaType,
                    filters = filterParams,
                ).onSuccess { meaning ->
                    if (dataSource.sessionIdentity.value != requestedSession) return@onSuccess
                    val shown = response.results.mapTo(HashSet(response.results.size)) { it.index }
                    val close = meaning.results
                        .filter { it.index !in shown }
                        .take(MAX_CLOSE_IN_MEANING)
                    if (close.isNotEmpty()) {
                        _uiState.update { it.copy(closeInMeaning = close) }
                    }
                }
            }
        }
    }

    /**
     * Shows what this phone finds by itself. False when it cannot answer: no
     * access to the photos, or a filter only the server knows (a person, an
     * album, a place, an origin), which must not be ignored in silence.
     */
    private suspend fun searchPhone(query: String, asked: SearchUiState, session: String?): Boolean {
        val phone = phoneSearch ?: return false
        val filters = asked.filters
        val serverFilter = filters.location != null || filters.source != null ||
            filters.personId != null || filters.collectionId != null
        if (serverFilter) return false
        val found = try {
            phone.search(query, asked.mediaType, nameOnly = asked.mode == SearchMode.FILENAME, filters = filters)
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            null
        } ?: return false
        if (dataSource.sessionIdentity.value != session) return false
        _uiState.update {
            it.copy(
                results = found.records,
                closeInMeaning = emptyList(),
                total = found.total,
                untranslated = false,
                offerPhotoSearch = false,
                activeResultMode = null,
                visualSearch = null,
                phoneOnly = found.coverage,
                isSearching = false,
                hasSearched = true,
                error = null,
            )
        }
        return true
    }

    private fun formatSearchError(ex: Throwable, visualKind: VisualSearchKind? = null): String {
        val httpCode = (ex as? HttpException)?.code()
        val rawMsg = ex.localizedMessage ?: ex.message ?: ""
        return when {
            httpCode == 401 || rawMsg.contains("401") -> appString(R.string.error_auth_required_backup)
            httpCode == 422 && visualKind == VisualSearchKind.FACE -> appString(R.string.search_error_no_face)
            httpCode == 409 -> appString(R.string.search_error_unavailable)
            isUnreadableResponse(ex) -> appString(R.string.error_unexpected_response)
            isServerUnreachable(ex) -> appString(R.string.search_error_needs_server)
            else -> rawMsg.ifBlank { appString(R.string.search_error) }
        }
    }

    companion object {
        /** Items a search without text shows: the newest the filters keep. */
        const val FILTERED_PAGE = 200
        /** Fewer word-search results than this, and a one-tap photo search is offered. */
        const val FEW_WORD_RESULTS = 12
        /** At most this many close-in-meaning matches are shown below quick word results. */
        const val MAX_CLOSE_IN_MEANING = 24
    }

    class Factory(
        private val repository: IrisRepository,
        private val settings: ServerSettingsRepository,
        private val phoneSearch: PhoneSearch? = null,
    ) : ViewModelProvider.Factory {
        @Suppress("UNCHECKED_CAST")
        override fun <T : ViewModel> create(modelClass: Class<T>): T {
            return SearchViewModel(repository, settings.searchPreferences, settings::updateSearchBalance, phoneSearch) as T
        }
    }
}
