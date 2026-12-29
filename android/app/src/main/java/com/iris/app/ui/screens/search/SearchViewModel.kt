package com.iris.app.ui.screens.search

import androidx.lifecycle.ViewModel
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.viewModelScope
import com.iris.app.R
import com.iris.app.data.LibraryChanges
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
import kotlinx.coroutines.cancelAndJoin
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
        const val INSTANT_DEBOUNCE_MS = 300L
        const val NEURAL_DEBOUNCE_MS = 600L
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
    /** A search is running. What the previous one found stays in [results] until it answers. */
    val isSearching: Boolean = false,
    /** Meanwhile, [results] are the items holding the words; the search by content is still running. */
    val wordsMeanwhile: Boolean = false,
    /** The search by content did not answer: [results] are the items holding the words. */
    val contentUnanswered: Boolean = false,
    /** There are more results than those in [results]. */
    val canLoadMore: Boolean = false,
    val isLoadingMore: Boolean = false,
    /** Counts the answers shown: a new one puts the grid back at its top, more of the same does not. */
    val answer: Int = 0,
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
                wordsMeanwhile = false,
                contentUnanswered = false,
                canLoadMore = false,
                isLoadingMore = false,
            )
            text.length < MIN_QUERY_LENGTH -> copy(
                query = newQuery,
                visualSearch = null,
                isSearching = false,
                wordsMeanwhile = false,
                isLoadingMore = false,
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

/** Everything a text or filter search depends on: two equal ones have the same answer. */
private data class Asked(
    val query: String,
    val mode: SearchMode,
    val mediaType: String,
    val filters: SearchFilters,
    val threshold: Float,
    val balance: Float,
    val textBonus: Float,
    val lexicalWeight: Float,
    val synonyms: Boolean,
)

private fun List<MediaRecord>.ofType(type: String): List<MediaRecord> =
    if (type == "all") this else filter { it.mediaType.equals(type, ignoreCase = true) }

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

    /** What the search now running was asked, to not start the same one again. */
    private var running: Asked? = null

    /** What [SearchUiState.results] answer, to ask for more of it; null when there is no more to ask. */
    private var shown: Asked? = null
    private var shownPage = 1
    private var shownTopK = FIRST_RESULTS

    /** The answer to a random or face search, which the server does not narrow by type. */
    private var unfiltered: List<MediaRecord>? = null
    private var lastWarm = 0L

    /** The last request found no server: the phone answers first, and the server is still asked. */
    private var serverAway = false

    init {
        viewModelScope.launch {
            searchPreferences.collect { saved ->
                preferences = saved
                _uiState.update { it.withPreferences(saved) }
            }
        }
        viewModelScope.launch {
            LibraryChanges.trashed.collect { gone -> dropTrashed(gone) }
        }
        refreshCapabilities()
        var previousSession = dataSource.sessionIdentity.value
        viewModelScope.launch {
            dataSource.sessionIdentity.collect { identity ->
                if (identity == previousSession) return@collect
                previousSession = identity
                searchJob.cancel()
                forgetSearch()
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

    /** The search field was tapped: the server gets a head start on loading the search model. */
    fun onSearchFocused(now: Long = System.currentTimeMillis()) {
        if (dataSource.sessionIdentity.value == null || now - lastWarm < WARM_EVERY_MS) return
        lastWarm = now
        viewModelScope.launch { dataSource.warmSearch() }
    }

    private fun forgetSearch() {
        running = null
        shown = null
        unfiltered = null
    }

    fun onQueryChange(newQuery: String) {
        searchJob.cancel()
        forgetSearch()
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
            unfiltered != null -> _uiState.update {
                val kept = unfiltered.orEmpty().ofType(type)
                it.copy(results = kept, total = kept.size, answer = it.answer + 1)
            }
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
                    canLoadMore = false,
                    wordsMeanwhile = false,
                    contentUnanswered = false,
                )
            }
        }
    }

    fun setBalance(balance: Float) {
        _uiState.update { it.copy(balance = balance) }
        viewModelScope.launch { saveBalance(balance) }
    }

    private fun dropTrashed(gone: Set<Int>) {
        unfiltered = unfiltered?.filterNot { it.dbId in gone }
        _uiState.update { state ->
            val kept = state.results.filterNot { it.dbId in gone }
            state.copy(
                results = kept,
                closeInMeaning = state.closeInMeaning.filterNot { it.dbId in gone },
                total = (state.total - (state.results.size - kept.size)).coerceAtLeast(0),
            )
        }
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
        forgetSearch()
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
                canLoadMore = false,
                wordsMeanwhile = false,
                contentUnanswered = false,
            )
        }
        if (!_uiState.value.filters.isEmpty) {
            performSearch()
        }
    }

    private fun runVisualSearch(payload: VisualSearchPayload) {
        val requestedSession = dataSource.sessionIdentity.value ?: return
        forgetSearch()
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
                val face = payload.kind == VisualSearchKind.FACE
                if (face) unfiltered = resp.results
                val found = if (face) resp.results.ofType(_uiState.value.mediaType) else resp.results
                _uiState.update {
                    it.copy(
                        results = found,
                        closeInMeaning = emptyList(),
                        answer = it.answer + 1,
                        wordsMeanwhile = false,
                        contentUnanswered = false,
                        canLoadMore = false,
                        isLoadingMore = false,
                        total = if (face) found.size else resp.total,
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
        forgetSearch()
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
                unfiltered = resp.results
                val found = resp.results.ofType(_uiState.value.mediaType)
                _uiState.update {
                    it.copy(
                        results = found,
                        closeInMeaning = emptyList(),
                        answer = it.answer + 1,
                        wordsMeanwhile = false,
                        contentUnanswered = false,
                        canLoadMore = false,
                        isLoadingMore = false,
                        total = found.size,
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
        val asked = Asked(
            query = q,
            mode = effectiveMode,
            mediaType = state.mediaType,
            filters = filters,
            threshold = state.threshold,
            balance = state.balance,
            textBonus = state.textBonus,
            lexicalWeight = state.lexicalWeight,
            synonyms = state.capabilities.annotationSynonyms,
        )
        // The keyboard's search key right after typing: the same search is already on its way.
        if (searchJob.isActive && running == asked) return
        val capabilities = state.capabilities

        searchJob.launch(viewModelScope) {
            running = asked
            shown = null
            unfiltered = null
            // What is on the screen stays there until this search answers.
            _uiState.update {
                it.copy(
                    isSearching = true,
                    error = null,
                    visualSearch = null,
                    wordsMeanwhile = false,
                    contentUnanswered = false,
                    canLoadMore = false,
                    isLoadingMore = false,
                )
            }

            val phoneShown = serverAway && searchPhone(q, state, requestedSession)

            // A search by content may first load the model, a minute or more on a
            // hard disk: the items holding the words are shown in the meantime.
            val meanwhile = if (q.isNotBlank() && effectiveMode.usesSearchModel && !phoneShown) {
                launch {
                    delay(WORDS_MEANWHILE_AFTER_MS)
                    dataSource.searchWords(
                        query = q, fields = "all", mediaType = asked.mediaType, filters = filters.toQuery(),
                    ).onSuccess { words ->
                        if (dataSource.sessionIdentity.value != requestedSession) return@onSuccess
                        _uiState.update {
                            it.copy(
                                results = words.results.distinctBy { item -> item.index },
                                closeInMeaning = emptyList(),
                                total = words.total,
                                untranslated = false,
                                offerPhotoSearch = false,
                                activeResultMode = SearchMode.QUICK,
                                phoneOnly = null,
                                wordsMeanwhile = true,
                                hasSearched = true,
                                answer = it.answer + 1,
                            )
                        }
                    }
                }
            } else {
                null
            }

            val result = ask(asked, page = 1, topK = FIRST_RESULTS)
            meanwhile?.cancelAndJoin()

            val response = result.getOrElse { ex ->
                if (dataSource.sessionIdentity.value != requestedSession) return@launch
                running = null
                serverAway = isServerUnreachable(ex) && !_uiState.value.wordsMeanwhile
                if (serverAway && (phoneShown || searchPhone(q, state, requestedSession))) return@launch
                _uiState.update {
                    if (it.wordsMeanwhile) {
                        it.copy(isSearching = false, wordsMeanwhile = false, contentUnanswered = true)
                    } else {
                        it.copy(
                            isSearching = false,
                            hasSearched = true,
                            phoneOnly = null,
                            results = emptyList(),
                            closeInMeaning = emptyList(),
                            total = 0,
                            error = formatSearchError(ex),
                        )
                    }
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
            shown = asked
            shownPage = 1
            shownTopK = FIRST_RESULTS

            _uiState.update {
                it.copy(
                    results = response.results.distinctBy { item -> item.index },
                    closeInMeaning = emptyList(),
                    total = response.total,
                    untranslated = response.untranslated,
                    offerPhotoSearch = shouldOfferPhoto,
                    activeResultMode = if (q.isBlank()) null else effectiveMode,
                    phoneOnly = null,
                    isSearching = false,
                    wordsMeanwhile = false,
                    canLoadMore = hasMore(asked, response, FIRST_RESULTS, loaded = response.results.size),
                    hasSearched = true,
                    error = null,
                    answer = it.answer + 1,
                )
            }

            // Below the photos found by words, ask for annotations close in meaning without
            // delaying the initial word results. Any failure leaves the word matches untouched.
            // Only once the typing stops: each of these runs a model on the server.
            if (q.isNotBlank() && effectiveMode == SearchMode.QUICK && capabilities.annotationSynonyms) {
                delay(MEANING_AFTER_MS)
                dataSource.searchMeaning(
                    query = q,
                    strict = true,
                    mediaType = asked.mediaType,
                    filters = filters.toQuery(),
                ).onSuccess { meaning ->
                    if (dataSource.sessionIdentity.value != requestedSession) return@onSuccess
                    _uiState.update { state ->
                        val listed = state.results.mapTo(HashSet(state.results.size)) { it.index }
                        val close = meaning.results
                            .filter { listed.add(it.index) }
                            .take(MAX_CLOSE_IN_MEANING)
                        if (close.isEmpty()) state else state.copy(closeInMeaning = close)
                    }
                }
            }
        }
    }

    /** One text or filter search. Lists by filters alone come in pages; the others by how many are wanted. */
    private suspend fun ask(asked: Asked, page: Int, topK: Int): Result<SearchResponse> {
        val q = asked.query
        val filterParams = asked.filters.toQuery()
        val mediaType = asked.mediaType
        suspend fun byContent(balance: Float, textBonus: Float, lexicalWeight: Float) = dataSource.searchText(
            query = q,
            topK = topK,
            threshold = asked.threshold,
            balance = balance,
            textBonus = textBonus,
            lexicalWeight = lexicalWeight,
            mediaType = mediaType,
            filters = filterParams,
        )
        if (q.isBlank()) {
            // No text: what the filters keep, newest first, like the gallery.
            return dataSource.getRecords(
                page = page,
                perPage = FILTERED_PAGE,
                sortBy = "data",
                mediaType = mediaType,
                filters = filterParams,
            ).map { SearchResponse(total = it.total, results = it.records) }
        }
        return when (asked.mode) {
            SearchMode.QUICK, SearchMode.WRITTEN -> dataSource.searchWords(
                query = q,
                fields = if (asked.mode == SearchMode.WRITTEN) "written" else "all",
                topK = topK,
                mediaType = mediaType,
                filters = filterParams,
            )
            SearchMode.COMPLETE -> byContent(asked.balance, asked.textBonus, asked.lexicalWeight)
            SearchMode.SCENE -> byContent(balance = 1.0f, textBonus = 0.0f, lexicalWeight = 0.0f)
            SearchMode.DESCRIPTION -> if (asked.synonyms) {
                dataSource.searchMeaning(
                    query = q, strict = false, topK = topK, mediaType = mediaType, filters = filterParams,
                )
            } else {
                byContent(balance = 0.0f, textBonus = 0.0f, lexicalWeight = 0.0f)
            }
            SearchMode.FILENAME -> dataSource.searchFilename(
                query = q, topK = topK, mediaType = mediaType, filters = filterParams,
            )
        }
    }

    private fun hasMore(asked: Asked, response: SearchResponse, topK: Int, loaded: Int): Boolean =
        if (asked.query.isBlank()) response.results.isNotEmpty() && loaded < response.total
        // The server counts what it returns: a full answer is all there is to tell there may be more.
        else response.results.size >= topK && topK < MOST_RESULTS

    /** The end of the grid came near: more of the same search, below what is shown. */
    fun loadMore() {
        val asked = shown ?: return
        val state = _uiState.value
        if (!state.canLoadMore || state.isLoadingMore || state.isSearching) return
        val requestedSession = dataSource.sessionIdentity.value ?: return
        val page = shownPage + 1
        val topK = (shownTopK + MORE_RESULTS).coerceAtMost(MOST_RESULTS)
        _uiState.update { it.copy(isLoadingMore = true) }
        // Takes the place of a search close in meaning still waiting, never of a new search.
        searchJob.launch(viewModelScope) {
            val answer = ask(asked, page, topK)
            if (dataSource.sessionIdentity.value != requestedSession || shown != asked) return@launch
            answer.onSuccess { response ->
                shownPage = page
                shownTopK = topK
                _uiState.update { current ->
                    // Only added to: what is on the screen keeps its place.
                    val known = current.results.mapTo(HashSet()) { it.index }
                    val all = current.results + response.results.filter { known.add(it.index) }
                    val listed = all.mapTo(HashSet()) { it.index }
                    current.copy(
                        results = all,
                        closeInMeaning = current.closeInMeaning.filterNot { it.index in listed },
                        total = if (asked.query.isBlank()) response.total else all.size,
                        canLoadMore = hasMore(asked, response, topK, loaded = all.size),
                        isLoadingMore = false,
                    )
                }
            }.onFailure {
                // What was found stays. The grid asks again while its end is in view: not at once.
                delay(RETRY_MORE_AFTER_MS)
                _uiState.update { it.copy(isLoadingMore = false) }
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
                wordsMeanwhile = false,
                contentUnanswered = false,
                canLoadMore = false,
                isLoadingMore = false,
                answer = it.answer + 1,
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
        /** Results a search shows at first, and how many more each time the end comes near. */
        const val FIRST_RESULTS = 50
        const val MORE_RESULTS = 100
        /** The most the server returns for one search. */
        const val MOST_RESULTS = 500
        /** A search by content not answered by then shows the items holding the words meanwhile. */
        const val WORDS_MEANWHILE_AFTER_MS = 700L
        /** How long the typing must have stopped before asking for matches close in meaning. */
        const val MEANING_AFTER_MS = 500L
        const val RETRY_MORE_AFTER_MS = 5_000L
        const val WARM_EVERY_MS = 60_000L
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
