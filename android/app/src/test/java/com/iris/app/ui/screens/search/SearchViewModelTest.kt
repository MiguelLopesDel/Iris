package com.iris.app.ui.screens.search

import com.iris.app.data.LibraryChanges
import com.iris.app.data.model.IrisCollection
import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.Person
import com.iris.app.data.model.RecordsResponse
import com.iris.app.data.model.SearchFacets
import com.iris.app.data.model.SearchFilters
import com.iris.app.data.model.SearchResponse
import com.iris.app.data.model.ServerCapabilities
import com.iris.app.data.model.ServerInfo
import com.iris.app.data.repository.SearchDataSource
import com.iris.app.data.search.PhoneSearch
import com.iris.app.data.search.PhoneSearchResult
import com.iris.app.data.search.PhoneTextCoverage
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.advanceTimeBy
import kotlinx.coroutines.test.advanceUntilIdle
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.runTest
import kotlinx.coroutines.test.setMain
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

@OptIn(ExperimentalCoroutinesApi::class)
class SearchViewModelTest {

    private val testDispatcher = StandardTestDispatcher()

    @Before
    fun setUp() {
        Dispatchers.setMain(testDispatcher)
    }

    @After
    fun tearDown() {
        Dispatchers.resetMain()
    }

    private class FakeSearchDataSource(
        var capabilities: ServerCapabilities = ServerCapabilities(),
    ) : SearchDataSource {
        override val sessionIdentity = MutableStateFlow<String?>("https://iris.test|alice")

        data class WordCall(val query: String, val fields: String, val mediaType: String)
        data class MeaningCall(val query: String, val strict: Boolean)
        data class TextCall(
            val query: String,
            val balance: Float,
            val textBonus: Float,
            val lexicalWeight: Float,
        )
        data class VisualCall(val kind: VisualSearchKind, val filename: String, val mediaType: String)

        val wordCalls = mutableListOf<WordCall>()
        val meaningCalls = mutableListOf<MeaningCall>()
        val textCalls = mutableListOf<TextCall>()
        val filenameCalls = mutableListOf<String>()
        val visualCalls = mutableListOf<VisualCall>()

        val topKs = mutableListOf<Int>()
        var contentGate: CompletableDeferred<Unit>? = null
        var warmed = 0
        override suspend fun warmSearch() { warmed++ }

        var wordsAnswer: (String, String) -> Result<SearchResponse> = { q, _ ->
            Result.success(SearchResponse(query = q, total = 0, results = emptyList()))
        }
        var meaningAnswer: (String, Boolean) -> Result<SearchResponse> = { q, _ ->
            Result.success(SearchResponse(query = q, total = 0, results = emptyList()))
        }
        var textAnswer: (String) -> Result<SearchResponse> = { q ->
            Result.success(SearchResponse(query = q, total = 0, results = emptyList()))
        }
        var imageAnswer: () -> Result<SearchResponse> = {
            Result.success(SearchResponse(total = 1, results = listOf(record(99))))
        }
        var faceAnswer: () -> Result<SearchResponse> = {
            Result.success(SearchResponse(total = 1, results = listOf(record(88))))
        }

        override suspend fun getServerInfo(): Result<ServerInfo> =
            Result.success(ServerInfo(capabilities = capabilities))

        override suspend fun getSearchFacets(): Result<SearchFacets> =
            Result.success(SearchFacets())

        override suspend fun getPersons(): Result<List<Person>> =
            Result.success(emptyList())

        var albums = emptyList<IrisCollection>()
        override suspend fun getCollections(): Result<List<IrisCollection>> = Result.success(albums)

        val recordFilters = mutableListOf<Map<String, String>>()
        override suspend fun getRecords(
            page: Int,
            perPage: Int,
            sortBy: String,
            mediaType: String,
            filters: Map<String, String>,
        ): Result<RecordsResponse> {
            recordFilters += filters
            return Result.success(RecordsResponse())
        }

        override suspend fun searchWords(
            query: String,
            fields: String,
            topK: Int,
            mediaType: String,
            filters: Map<String, String>,
        ): Result<SearchResponse> {
            wordCalls += WordCall(query, fields, mediaType)
            topKs += topK
            return wordsAnswer(query, fields)
        }

        override suspend fun searchMeaning(
            query: String,
            strict: Boolean,
            topK: Int,
            mediaType: String,
            filters: Map<String, String>,
        ): Result<SearchResponse> {
            meaningCalls += MeaningCall(query, strict)
            return meaningAnswer(query, strict)
        }

        override suspend fun searchText(
            query: String,
            topK: Int,
            threshold: Float,
            balance: Float,
            textBonus: Float,
            lexicalWeight: Float,
            translate: Boolean,
            mediaType: String,
            filters: Map<String, String>,
        ): Result<SearchResponse> {
            textCalls += TextCall(query, balance, textBonus, lexicalWeight)
            contentGate?.await()
            return textAnswer(query)
        }

        override suspend fun searchFilename(
            query: String,
            topK: Int,
            mediaType: String,
            filters: Map<String, String>,
        ): Result<SearchResponse> {
            filenameCalls += query
            return Result.success(SearchResponse(query = query, total = 1, results = listOf(record(1))))
        }

        override suspend fun searchImage(
            imageBytes: ByteArray,
            filename: String,
            mimeType: String,
            topK: Int,
            threshold: Float,
            balance: Float,
            textBonus: Float,
            lexicalWeight: Float,
            mediaType: String,
        ): Result<SearchResponse> {
            visualCalls += VisualCall(VisualSearchKind.IMAGE, filename, mediaType)
            return imageAnswer()
        }

        override suspend fun searchFace(
            imageBytes: ByteArray,
            filename: String,
            mimeType: String,
            topK: Int,
        ): Result<SearchResponse> {
            visualCalls += VisualCall(VisualSearchKind.FACE, filename, "all")
            return faceAnswer()
        }

        override suspend fun searchRandom(count: Int): Result<SearchResponse> =
            Result.success(SearchResponse(total = 2, results = listOf(record(1), record(2))))
    }

    private class FakePhoneSearch(var answer: PhoneSearchResult?) : PhoneSearch {
        val queries = mutableListOf<String>()
        override suspend fun search(query: String, mediaType: String, nameOnly: Boolean, filters: SearchFilters): PhoneSearchResult? {
            queries += query
            return answer
        }
    }

    private fun onPhone() = PhoneSearchResult(
        listOf(MediaRecord(index = -7, deviceUri = "content://media/external/file/7")), 1, PhoneTextCoverage(2, 5)
    )

    @Test
    fun `a server that does not answer leaves the phone's own photos searchable`() = runTest {
        val source = FakeSearchDataSource().apply {
            wordsAnswer = { _, _ -> Result.failure(java.net.SocketTimeoutException("timeout")) }
        }
        val vm = SearchViewModel(source, phoneSearch = FakePhoneSearch(onPhone()))
        advanceUntilIdle()
        vm.onQueryChange("recibo")
        advanceUntilIdle()

        assertEquals(listOf(-7), vm.uiState.value.results.map { it.index })
        assertEquals(PhoneTextCoverage(2, 5), vm.uiState.value.phoneOnly)
        assertNull(vm.uiState.value.error)

        // The server is back: its results replace the phone's.
        source.wordsAnswer = { q, _ -> Result.success(SearchResponse(query = q, total = 1, results = listOf(record(3)))) }
        vm.performSearch()
        advanceUntilIdle()
        assertEquals(listOf(3), vm.uiState.value.results.map { it.index })
        assertNull(vm.uiState.value.phoneOnly)
    }

    @Test
    fun `without an account the phone is searched and the server is not asked`() = runTest {
        val source = FakeSearchDataSource().apply { sessionIdentity.value = null }
        val vm = SearchViewModel(source, phoneSearch = FakePhoneSearch(onPhone()))
        advanceUntilIdle()
        vm.onQueryChange("recibo")
        advanceUntilIdle()

        assertEquals(1, vm.uiState.value.total)
        assertTrue(source.wordCalls.isEmpty())
    }

    @Test
    fun `an error the server answered with is shown, not replaced by the phone's photos`() = runTest {
        val source = FakeSearchDataSource().apply {
            wordsAnswer = { _, _ -> Result.failure(IllegalStateException("broken index")) }
        }
        val phone = FakePhoneSearch(onPhone())
        val vm = SearchViewModel(source, phoneSearch = phone)
        advanceUntilIdle()
        vm.onQueryChange("recibo")
        advanceUntilIdle()

        assertEquals("broken index", vm.uiState.value.error)
        assertTrue(phone.queries.isEmpty())
    }

    @Test
    fun `the filter panel offers the user's albums, fresh on every opening, and narrows to one`() = runTest {
        val source = FakeSearchDataSource().apply { albums = listOf(IrisCollection(id = 4, name = "Praia", count = 3)) }
        val vm = SearchViewModel(source)
        advanceUntilIdle()

        vm.openFilterPanel()
        advanceUntilIdle()
        assertEquals(listOf("Praia"), vm.uiState.value.albums.map { it.name })

        // An album made since then shows on the next opening.
        source.albums = source.albums + IrisCollection(id = 9, name = "Viagem", count = 1)
        vm.closeFilterPanel()
        vm.openFilterPanel()
        advanceUntilIdle()
        assertEquals(listOf("Praia", "Viagem"), vm.uiState.value.albums.map { it.name })

        vm.applyFilters(SearchFilters(collectionId = 4, collectionName = "Praia"))
        advanceUntilIdle()
        assertEquals("4", source.recordFilters.last()["collection_ids"])
    }

    @Test
    fun `default quick mode uses fast word search and offers photo search on few results`() = runTest {
        val source = FakeSearchDataSource().apply {
            wordsAnswer = { q, _ ->
                Result.success(SearchResponse(query = q, total = 2, results = listOf(record(1), record(2))))
            }
            textAnswer = { q ->
                Result.success(SearchResponse(query = q, total = 5, results = (1..5).map(::record)))
            }
        }
        val vm = SearchViewModel(source)
        advanceUntilIdle()

        assertEquals(SearchMode.QUICK, vm.uiState.value.mode)

        vm.onQueryChange("praia")
        advanceTimeBy(SearchMode.INSTANT_DEBOUNCE_MS + 10)
        advanceUntilIdle()

        assertEquals(listOf(FakeSearchDataSource.WordCall("praia", "all", "all")), source.wordCalls)
        assertTrue(source.textCalls.isEmpty())
        assertTrue(vm.uiState.value.offerPhotoSearch)
        assertEquals(SearchMode.QUICK, vm.uiState.value.activeResultMode)
        assertEquals(2, vm.uiState.value.results.size)

        // One-tap "Search also by what the photo shows" runs Complete once.
        vm.searchAlsoByPhoto()
        advanceUntilIdle()

        assertEquals(1, source.textCalls.size)
        assertEquals(SearchMode.COMPLETE, vm.uiState.value.activeResultMode)
        assertFalse(vm.uiState.value.offerPhotoSearch)
        assertEquals(5, vm.uiState.value.results.size)
    }

    @Test
    fun `quick mode does not offer photo search when enough word results exist`() = runTest {
        val source = FakeSearchDataSource().apply {
            wordsAnswer = { q, _ ->
                val items = (1..SearchViewModel.FEW_WORD_RESULTS).map(::record)
                Result.success(SearchResponse(query = q, total = items.size, results = items))
            }
        }
        val vm = SearchViewModel(source)
        advanceUntilIdle()

        vm.onQueryChange("festa")
        advanceUntilIdle()

        assertFalse(vm.uiState.value.offerPhotoSearch)
    }

    @Test
    fun `quick mode appends deduplicated close-in-meaning matches when synonyms are enabled`() = runTest {
        val source = FakeSearchDataSource(
            capabilities = ServerCapabilities(semanticSearch = true, annotationSynonyms = true)
        ).apply {
            wordsAnswer = { q, _ ->
                Result.success(SearchResponse(query = q, total = 2, results = listOf(record(1), record(2))))
            }
            meaningAnswer = { q, strict ->
                assertTrue(strict)
                // Includes duplicate index 2 plus 30 new matches; must dedupe and cap at 24.
                val items = listOf(record(2)) + (10..39).map(::record)
                Result.success(SearchResponse(query = q, total = items.size, results = items))
            }
        }
        val vm = SearchViewModel(source)
        advanceUntilIdle()

        vm.onQueryChange("sorriso")
        advanceUntilIdle()

        assertEquals(listOf(1, 2), vm.uiState.value.results.map { it.index })
        assertEquals(SearchViewModel.MAX_CLOSE_IN_MEANING, vm.uiState.value.closeInMeaning.size)
        assertFalse(vm.uiState.value.closeInMeaning.any { it.index == 2 })
        assertEquals(2 + SearchViewModel.MAX_CLOSE_IN_MEANING, vm.uiState.value.allResults.size)

        vm.dropResults(setOf(1, 10))
        assertEquals(listOf(2), vm.uiState.value.results.map { it.index })
        assertFalse(vm.uiState.value.closeInMeaning.any { it.index == 10 })
    }

    @Test
    fun `close-in-meaning failure leaves quick word results intact`() = runTest {
        val source = FakeSearchDataSource(
            capabilities = ServerCapabilities(semanticSearch = true, annotationSynonyms = true)
        ).apply {
            wordsAnswer = { q, _ ->
                Result.success(SearchResponse(query = q, total = 1, results = listOf(record(7))))
            }
            meaningAnswer = { _, _ -> Result.failure(RuntimeException("synonyms busy")) }
        }
        val vm = SearchViewModel(source)
        advanceUntilIdle()

        vm.onQueryChange("gato")
        advanceUntilIdle()

        assertNull(vm.uiState.value.error)
        assertEquals(listOf(7), vm.uiState.value.results.map { it.index })
        assertTrue(vm.uiState.value.closeInMeaning.isEmpty())
    }

    @Test
    fun `written scene description and filename modes hit matching endpoints`() = runTest {
        val source = FakeSearchDataSource(
            capabilities = ServerCapabilities(semanticSearch = true, annotationSynonyms = false)
        )
        val vm = SearchViewModel(source)
        advanceUntilIdle()

        vm.onQueryChange("nota")
        advanceUntilIdle()

        vm.setMode(SearchMode.WRITTEN)
        advanceUntilIdle()
        assertEquals("written", source.wordCalls.last().fields)

        vm.setMode(SearchMode.SCENE)
        advanceUntilIdle()
        assertEquals(1.0f, source.textCalls.last().balance)
        assertEquals(0.0f, source.textCalls.last().textBonus)
        assertEquals(0.0f, source.textCalls.last().lexicalWeight)

        vm.setMode(SearchMode.DESCRIPTION)
        advanceUntilIdle()
        assertEquals(0.0f, source.textCalls.last().balance)
        assertEquals(0.0f, source.textCalls.last().textBonus)
        assertEquals(0.0f, source.textCalls.last().lexicalWeight)

        vm.setMode(SearchMode.FILENAME)
        advanceUntilIdle()
        assertEquals(listOf("nota"), source.filenameCalls)
    }

    @Test
    fun `description mode uses meaning endpoint when synonyms are enabled`() = runTest {
        val source = FakeSearchDataSource(
            capabilities = ServerCapabilities(semanticSearch = false, annotationSynonyms = true)
        )
        val vm = SearchViewModel(source)
        advanceUntilIdle()

        assertFalse(SearchMode.COMPLETE.isAvailable(vm.uiState.value.capabilities))
        assertFalse(SearchMode.SCENE.isAvailable(vm.uiState.value.capabilities))
        assertTrue(SearchMode.DESCRIPTION.isAvailable(vm.uiState.value.capabilities))

        // Disabled mode cannot be selected.
        vm.setMode(SearchMode.COMPLETE)
        assertEquals(SearchMode.QUICK, vm.uiState.value.mode)

        vm.setMode(SearchMode.DESCRIPTION)
        vm.onQueryChange("por do sol")
        advanceUntilIdle()

        assertEquals(listOf(FakeSearchDataSource.MeaningCall("por do sol", strict = false)), source.meaningCalls)
        assertTrue(source.textCalls.isEmpty())
    }

    @Test
    fun `visual image and face search set context and support media type change and clearing`() = runTest {
        val source = FakeSearchDataSource()
        val vm = SearchViewModel(source)
        advanceUntilIdle()

        vm.searchByImage(byteArrayOf(1, 2, 3), "IMG_0001.jpg", "image/jpeg")
        advanceUntilIdle()

        assertEquals(VisualSearchKind.IMAGE, vm.uiState.value.visualSearch?.kind)
        assertEquals("IMG_0001.jpg", vm.uiState.value.visualSearch?.label)
        assertEquals(listOf(99), vm.uiState.value.results.map { it.index })

        // Changing mediaType re-runs image search with the new filter.
        vm.setMediaType("image")
        advanceUntilIdle()
        assertEquals("image", source.visualCalls.last().mediaType)

        vm.searchByFace(byteArrayOf(4, 5, 6), "portrait.jpg", "image/jpeg")
        advanceUntilIdle()
        assertEquals(VisualSearchKind.FACE, vm.uiState.value.visualSearch?.kind)
        assertEquals(listOf(88), vm.uiState.value.results.map { it.index })

        vm.clearVisualSearch()
        assertNull(vm.uiState.value.visualSearch)
        assertTrue(vm.uiState.value.results.isEmpty())
        assertFalse(vm.uiState.value.hasSearched)
    }

    private fun byContent() = FakeSearchDataSource(ServerCapabilities(semanticSearch = true)).apply {
        wordsAnswer = { q, _ -> Result.success(SearchResponse(query = q, total = 1, results = listOf(record(1)))) }
        textAnswer = { q -> Result.success(SearchResponse(query = q, total = 1, results = listOf(record(5)))) }
    }

    @Test
    fun `while the server prepares the search by content, the matches by words are shown`() = runTest {
        val source = byContent().apply { contentGate = CompletableDeferred() }
        val vm = SearchViewModel(source)
        advanceUntilIdle()
        vm.setMode(SearchMode.COMPLETE)
        vm.onQueryChange("praia")
        advanceUntilIdle()

        assertTrue(vm.uiState.value.wordsMeanwhile)
        assertTrue(vm.uiState.value.isSearching)
        assertEquals(listOf(1), vm.uiState.value.results.map { it.index })

        source.contentGate!!.complete(Unit)
        advanceUntilIdle()
        assertFalse(vm.uiState.value.wordsMeanwhile)
        assertFalse(vm.uiState.value.isSearching)
        assertEquals(listOf(5), vm.uiState.value.results.map { it.index })
    }

    @Test
    fun `a search by content that fails keeps the matches by words and says so`() = runTest {
        val source = byContent().apply {
            contentGate = CompletableDeferred()
            textAnswer = { Result.failure(RuntimeException("timeout")) }
        }
        val vm = SearchViewModel(source)
        advanceUntilIdle()
        vm.setMode(SearchMode.COMPLETE)
        vm.onQueryChange("praia")
        advanceUntilIdle()
        source.contentGate!!.complete(Unit)
        advanceUntilIdle()

        assertTrue(vm.uiState.value.contentUnanswered)
        assertNull(vm.uiState.value.error)
        assertEquals(listOf(1), vm.uiState.value.results.map { it.index })
    }

    @Test
    fun `typing on keeps the previous results until the next answer`() = runTest {
        val vm = SearchViewModel(byContent())
        advanceUntilIdle()
        vm.onQueryChange("pra")
        advanceUntilIdle()
        vm.onQueryChange("praia")
        advanceTimeBy(SearchMode.INSTANT_DEBOUNCE_MS - 10)
        assertEquals(listOf(1), vm.uiState.value.results.map { it.index })
    }

    @Test
    fun `the search key does not start again the search already running`() = runTest {
        val source = byContent().apply { contentGate = CompletableDeferred() }
        val vm = SearchViewModel(source)
        advanceUntilIdle()
        vm.setMode(SearchMode.COMPLETE)
        vm.onQueryChange("praia")
        advanceUntilIdle()
        vm.performSearch()
        advanceUntilIdle()
        assertEquals(1, source.textCalls.size)
    }

    @Test
    fun `reaching the end asks for more and only adds to what is shown`() = runTest {
        val source = byContent()
        source.wordsAnswer = { q, _ ->
            val items = (1..minOf(120, source.topKs.last())).map(::record)
            Result.success(SearchResponse(query = q, total = items.size, results = items))
        }
        val vm = SearchViewModel(source)
        advanceUntilIdle()
        vm.onQueryChange("praia")
        advanceUntilIdle()
        assertEquals(50, vm.uiState.value.results.size)
        assertTrue(vm.uiState.value.canLoadMore)
        val answer = vm.uiState.value.answer

        vm.loadMore()
        advanceUntilIdle()
        assertEquals((1..120).toList(), vm.uiState.value.results.map { it.index })
        assertFalse(vm.uiState.value.canLoadMore)
        assertEquals(answer, vm.uiState.value.answer)
    }

    @Test
    fun `a photo moved to the trash leaves the results`() = runTest {
        val source = byContent().apply {
            wordsAnswer = { q, _ ->
                Result.success(SearchResponse(query = q, total = 2, results = listOf(record(1), record(2))))
            }
        }
        val vm = SearchViewModel(source)
        advanceUntilIdle()
        vm.onQueryChange("praia")
        advanceUntilIdle()
        LibraryChanges.movedToTrash(listOf(2))
        advanceUntilIdle()
        assertEquals(listOf(1), vm.uiState.value.results.map { it.index })
        assertEquals(1, vm.uiState.value.total)
    }

    @Test
    fun `the type chips narrow random items`() = runTest {
        val vm = SearchViewModel(FakeSearchDataSource())
        advanceUntilIdle()
        vm.searchRandom()
        advanceUntilIdle()
        assertEquals(2, vm.uiState.value.results.size)
        vm.setMediaType("video")
        assertTrue(vm.uiState.value.results.isEmpty())
        vm.setMediaType("all")
        assertEquals(2, vm.uiState.value.results.size)
    }

    @Test
    fun `tapping the field gives the server a head start, once in a while`() = runTest {
        val source = FakeSearchDataSource()
        val vm = SearchViewModel(source)
        advanceUntilIdle()
        vm.onSearchFocused(now = 100_000)
        vm.onSearchFocused(now = 110_000)
        advanceUntilIdle()
        assertEquals(1, source.warmed)
    }

    companion object {
        private fun record(index: Int) = MediaRecord(
            index = index,
            dbId = index,
            arquivo = "IMG_${index.toString().padStart(4, '0')}.jpg",
        )
    }
}
