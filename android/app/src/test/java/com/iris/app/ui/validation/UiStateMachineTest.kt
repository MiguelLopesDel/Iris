package com.iris.app.ui.validation

import com.iris.app.data.model.CloudConnectionState
import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.Person
import com.iris.app.data.model.RecordsResponse
import com.iris.app.data.model.SearchFacets
import com.iris.app.data.model.SearchFilters
import com.iris.app.data.model.SearchResponse
import com.iris.app.data.model.ServerCapabilities
import com.iris.app.data.model.ServerInfo
import com.iris.app.data.model.UploadQueueSummary
import com.iris.app.data.repository.SearchDataSource
import com.iris.app.data.sync.MediaStoreScanner
import com.iris.app.ui.navigation.NavRoute
import com.iris.app.ui.screens.gallery.BackupState
import com.iris.app.ui.screens.gallery.GallerySelection
import com.iris.app.ui.screens.gallery.backupState
import com.iris.app.ui.screens.search.SearchMode
import com.iris.app.ui.screens.search.SearchViewModel
import com.iris.app.ui.screens.search.VisualSearchKind
import com.iris.app.ui.screens.sync.BackupProgress
import java.net.URLDecoder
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
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

/**
 * Deterministic model-based validation of Iris Android's core UI state machines:
 * - Search mode & capability fallback + query cancellation + account-switch isolation
 * - Gallery selection & backup status indicator state machine
 * - Navigation route encoding & round-trip contract
 * - Backup progress bar state machine
 */
@OptIn(ExperimentalCoroutinesApi::class)
class UiStateMachineTest {

    private val testDispatcher = StandardTestDispatcher()

    @Before
    fun setUp() {
        Dispatchers.setMain(testDispatcher)
    }

    @After
    fun tearDown() {
        Dispatchers.resetMain()
    }

    private class FakeSearchSource(
        var capabilities: ServerCapabilities = ServerCapabilities(
            semanticSearch = true,
            annotationSynonyms = true,
        ),
    ) : SearchDataSource {
        override val sessionIdentity = MutableStateFlow<String?>("https://iris.test|alice")
        var wordsResults: List<MediaRecord> = listOf(sampleRecord(1), sampleRecord(2))
        var textResults: List<MediaRecord> = listOf(sampleRecord(10), sampleRecord(11), sampleRecord(12))
        var meaningResults: List<MediaRecord> = listOf(sampleRecord(20))
        var failNextSearch: Boolean = false

        override suspend fun getServerInfo(): Result<ServerInfo> =
            Result.success(ServerInfo(capabilities = capabilities))

        override suspend fun getSearchFacets(): Result<SearchFacets> =
            Result.success(SearchFacets())

        override suspend fun getPersons(): Result<List<Person>> =
            Result.success(emptyList())

        override suspend fun getRecords(
            page: Int,
            perPage: Int,
            sortBy: String,
            mediaType: String,
            filters: Map<String, String>,
        ): Result<RecordsResponse> = Result.success(RecordsResponse(records = wordsResults, total = wordsResults.size))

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
        ): Result<SearchResponse> =
            if (failNextSearch) {
                failNextSearch = false
                Result.failure(RuntimeException("synthetic timeout"))
            } else {
                Result.success(SearchResponse(query = query, total = textResults.size, results = textResults))
            }

        override suspend fun searchWords(
            query: String,
            fields: String,
            topK: Int,
            mediaType: String,
            filters: Map<String, String>,
        ): Result<SearchResponse> =
            if (failNextSearch) {
                failNextSearch = false
                Result.failure(RuntimeException("synthetic network error"))
            } else {
                Result.success(SearchResponse(query = query, total = wordsResults.size, results = wordsResults))
            }

        override suspend fun searchMeaning(
            query: String,
            strict: Boolean,
            topK: Int,
            mediaType: String,
            filters: Map<String, String>,
        ): Result<SearchResponse> =
            Result.success(SearchResponse(query = query, total = meaningResults.size, results = meaningResults))

        override suspend fun searchFilename(
            query: String,
            topK: Int,
            mediaType: String,
            filters: Map<String, String>,
        ): Result<SearchResponse> =
            Result.success(SearchResponse(query = query, total = 1, results = listOf(sampleRecord(30))))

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
        ): Result<SearchResponse> =
            Result.success(SearchResponse(total = 1, results = listOf(sampleRecord(40))))

        override suspend fun searchFace(
            imageBytes: ByteArray,
            filename: String,
            mimeType: String,
            topK: Int,
        ): Result<SearchResponse> =
            Result.success(SearchResponse(total = 1, results = listOf(sampleRecord(41))))

        override suspend fun searchRandom(count: Int): Result<SearchResponse> =
            Result.success(SearchResponse(total = wordsResults.size, results = wordsResults))
    }

    @Test
    fun searchStateMachine_transitionsAndAccountIsolationHold() = runTest {
        val started = System.currentTimeMillis()
        val source = FakeSearchSource()
        val vm = SearchViewModel(source)
        advanceUntilIdle()

        val transitions = mutableListOf<String>()
        val invariants = mutableListOf<InvariantEntry>()

        // S0: Initial Idle state
        assertEquals(SearchMode.QUICK, vm.uiState.value.mode)
        assertFalse(vm.uiState.value.canSearch)
        assertFalse(vm.uiState.value.hasSearched)
        transitions += "S0: Idle(mode=QUICK, canSearch=false)"
        invariants += InvariantEntry("initial_idle", !vm.uiState.value.hasSearched, "mode=QUICK, empty results")

        // S1: Typing in QUICK -> returns few results + close-in-meaning + offers photo search
        vm.onQueryChange("sunset")
        advanceTimeBy(SearchMode.INSTANT_DEBOUNCE_MS + 50)
        advanceUntilIdle()
        assertEquals(2, vm.uiState.value.results.size)
        assertTrue(vm.uiState.value.offerPhotoSearch)
        assertEquals(1, vm.uiState.value.closeInMeaning.size)
        assertEquals(3, vm.uiState.value.allResults.size)
        transitions += "S1: QUICK('sunset') -> 2 results + 1 closeInMeaning + offerPhotoSearch=true"
        invariants += InvariantEntry(
            "quick_few_results_offers_complete",
            vm.uiState.value.offerPhotoSearch && vm.uiState.value.closeInMeaning.size == 1,
            "results=2, closeInMeaning=1, offerPhotoSearch=true",
        )

        // S2: Accepting photo search runs COMPLETE once without mutating user's sticky QUICK mode
        vm.searchAlsoByPhoto()
        advanceUntilIdle()
        assertEquals(SearchMode.QUICK, vm.uiState.value.mode)
        assertEquals(SearchMode.COMPLETE, vm.uiState.value.activeResultMode)
        assertEquals(3, vm.uiState.value.results.size)
        assertFalse(vm.uiState.value.offerPhotoSearch)
        transitions += "S2: searchAlsoByPhoto -> activeResultMode=COMPLETE, sticky mode=QUICK"
        invariants += InvariantEntry(
            "photo_offer_preserves_sticky_mode",
            vm.uiState.value.mode == SearchMode.QUICK && vm.uiState.value.activeResultMode == SearchMode.COMPLETE,
            "sticky=QUICK, activeResultMode=COMPLETE",
        )

        // S3: Visual search replaces text results with visualSearch tag
        vm.searchByImage(byteArrayOf(1, 2, 3), "probe.jpg", "image/jpeg")
        advanceUntilIdle()
        assertEquals(VisualSearchKind.IMAGE, vm.uiState.value.visualSearch?.kind)
        assertEquals(1, vm.uiState.value.results.size)
        transitions += "S3: searchByImage -> visualSearch=IMAGE, results=1"
        invariants += InvariantEntry(
            "visual_search_state",
            vm.uiState.value.visualSearch?.kind == VisualSearchKind.IMAGE,
            "visualSearch=IMAGE",
        )

        // S4: Clearing query returns cleanly to Idle
        vm.onQueryChange("")
        advanceUntilIdle()
        assertTrue(vm.uiState.value.results.isEmpty())
        assertNull(vm.uiState.value.activeResultMode)
        assertFalse(vm.uiState.value.isSearching)
        transitions += "S4: updateQuery('') -> Idle(results=0, isSearching=false)"
        invariants += InvariantEntry(
            "clear_resets_search",
            vm.uiState.value.results.isEmpty() && !vm.uiState.value.isSearching,
            "results=0, isSearching=false",
        )

        // S5: Capability degradation rules for every SearchMode
        val noModelNoSyn = ServerCapabilities(semanticSearch = false, annotationSynonyms = false)
        val noModelWithSyn = ServerCapabilities(semanticSearch = false, annotationSynonyms = true)
        val degradationOk =
            !SearchMode.COMPLETE.isAvailable(noModelNoSyn) &&
                !SearchMode.SCENE.isAvailable(noModelNoSyn) &&
                !SearchMode.DESCRIPTION.isAvailable(noModelNoSyn) &&
                SearchMode.DESCRIPTION.isAvailable(noModelWithSyn) &&
                SearchMode.QUICK.isAvailable(noModelNoSyn) &&
                SearchMode.WRITTEN.isAvailable(noModelNoSyn) &&
                SearchMode.FILENAME.isAvailable(noModelNoSyn)
        assertTrue(degradationOk)
        transitions += "S5: capability degradation verified across all 6 SearchModes"
        invariants += InvariantEntry(
            "capability_degradation_matrix",
            degradationOk,
            "QUICK/WRITTEN/FILENAME work offline; DESCRIPTION works with annotationSynonyms",
        )

        // S6: Account switch clears stale state from previous account
        vm.onQueryChange("sunset")
        advanceTimeBy(SearchMode.INSTANT_DEBOUNCE_MS + 50)
        advanceUntilIdle()
        assertEquals(2, vm.uiState.value.results.size)
        source.sessionIdentity.value = "https://iris.test|bob"
        advanceUntilIdle()
        assertTrue(vm.uiState.value.results.isEmpty())
        assertFalse(vm.uiState.value.hasSearched)
        transitions += "S6: sessionIdentity(alice -> bob) -> stale results cleared"
        invariants += InvariantEntry(
            "account_switch_clears_results",
            vm.uiState.value.results.isEmpty() && !vm.uiState.value.hasSearched,
            "switching alice->bob cleared results and hasSearched",
        )

        UiReportRecorder.record(
            CheckEntry(
                id = "android-jvm/state_machine/search",
                platform = "android-jvm",
                category = "state_machine",
                screen = "search",
                state = "state_machine_trace",
                viewport = "jvm (state-machine)",
                width = 0,
                height = 0,
                theme = "none",
                font_scale = 1.0f,
                passed = invariants.all { it.passed },
                duration_ms = System.currentTimeMillis() - started,
                invariants = invariants,
                transitions = transitions,
            )
        )
    }

    @Test
    fun gallerySelectionAndBackupStatusStateMachine_holdsAllInvariants() {
        val started = System.currentTimeMillis()
        val transitions = mutableListOf<String>()
        val invariants = mutableListOf<InvariantEntry>()

        // Selection state machine: empty -> add(1) -> add(2) -> toggle(1) -> toggle(2) -> empty
        var selected = emptySet<Any>()
        selected = GallerySelection.toggled(selected, "s:1")
        selected = GallerySelection.toggled(selected, "s:2")
        assertEquals(setOf("s:1", "s:2"), selected)
        selected = GallerySelection.toggled(selected, "s:1")
        assertEquals(setOf("s:2"), selected)
        selected = GallerySelection.toggled(selected, "s:2")
        assertTrue(selected.isEmpty())
        transitions += "selection: {} -> {s:1} -> {s:1,s:2} -> {s:2} -> {}"
        invariants += InvariantEntry("selection_toggle_involution", selected.isEmpty(), "toggling twice returns to empty")

        // BackupStatus state machine: precedence SIGNED_OUT > OFFLINE > ATTENTION > OK
        val sSignedOut = backupState(signedIn = false, serverOnline = false, CloudConnectionState.OFFLINE, "err")
        val sOffline = backupState(signedIn = true, serverOnline = false, CloudConnectionState.CONNECTED, "err")
        val sConnOffline = backupState(signedIn = true, serverOnline = true, CloudConnectionState.OFFLINE, null)
        val sAttention = backupState(signedIn = true, serverOnline = true, CloudConnectionState.CONNECTED, "quota full")
        val sOk = backupState(signedIn = true, serverOnline = true, CloudConnectionState.CONNECTED, null)

        assertEquals(BackupState.SIGNED_OUT, sSignedOut)
        assertEquals(BackupState.OFFLINE, sOffline)
        assertEquals(BackupState.OFFLINE, sConnOffline)
        assertEquals(BackupState.ATTENTION, sAttention)
        assertEquals(BackupState.OK, sOk)
        transitions += "backupState: SIGNED_OUT -> OFFLINE -> ATTENTION -> OK"
        invariants += InvariantEntry(
            "backup_status_precedence",
            sSignedOut == BackupState.SIGNED_OUT && sOffline == BackupState.OFFLINE &&
                sAttention == BackupState.ATTENTION && sOk == BackupState.OK,
            "precedence SIGNED_OUT > OFFLINE > ATTENTION > OK verified",
        )

        UiReportRecorder.record(
            CheckEntry(
                id = "android-jvm/state_machine/gallery_and_backup_status",
                platform = "android-jvm",
                category = "state_machine",
                screen = "gallery",
                state = "state_machine_trace",
                viewport = "jvm (state-machine)",
                width = 0,
                height = 0,
                theme = "none",
                font_scale = 1.0f,
                passed = invariants.all { it.passed },
                duration_ms = System.currentTimeMillis() - started,
                invariants = invariants,
                transitions = transitions,
            )
        )
    }

    @Test
    fun navigationRouteEncodingStateMachine_preservesSpecialCharacters() {
        val started = System.currentTimeMillis()
        val transitions = mutableListOf<String>()
        val invariants = mutableListOf<InvariantEntry>()

        val trickyName = "Ana + Bob (Férias 2026)"
        val personRoute = NavRoute.PersonMedia.createRoute(7, trickyName)
        val collectionRoute = NavRoute.CollectionMedia.createRoute(4, trickyName)
        val spaceRoute = NavRoute.Space.createRoute(9, trickyName)
        val docRoute = NavRoute.DocumentKind.createRoute("receipts", trickyName)
        val detailWithDb = NavRoute.Detail.createRoute(12, 99)
        val detailNoDb = NavRoute.Detail.createRoute(12, null)

        val noFormPlus = !personRoute.contains("+") && !collectionRoute.contains("+") && !spaceRoute.contains("+")
        val decodedPerson = URLDecoder.decode(personRoute.substringAfter("name="), "UTF-8")
        val decodedSpace = URLDecoder.decode(spaceRoute.substringAfter("name="), "UTF-8")

        assertTrue("Route query must encode spaces as %20 and '+' as %2B", noFormPlus)
        assertEquals(trickyName, decodedPerson)
        assertEquals(trickyName, decodedSpace)
        assertTrue(docRoute.startsWith("documents/receipts?name="))
        assertEquals("detail/12?dbId=99", detailWithDb)
        assertEquals("detail/12", detailNoDb)

        transitions += listOf(personRoute, collectionRoute, spaceRoute, docRoute, detailWithDb, detailNoDb)
        invariants += InvariantEntry(
            "route_encoding_roundtrip",
            noFormPlus && decodedPerson == trickyName && decodedSpace == trickyName,
            "spaces -> %20, '+' -> %2B, UTF-8 round-trip exact",
        )

        UiReportRecorder.record(
            CheckEntry(
                id = "android-jvm/state_machine/navigation_routes",
                platform = "android-jvm",
                category = "state_machine",
                screen = "navigation",
                state = "route_encoding_invariants",
                viewport = "jvm (state-machine)",
                width = 0,
                height = 0,
                theme = "none",
                font_scale = 1.0f,
                passed = invariants.all { it.passed },
                duration_ms = System.currentTimeMillis() - started,
                invariants = invariants,
                transitions = transitions,
            )
        )
    }

    @Test
    fun backupProgressStateMachine_transitionsRemainBounded() {
        val started = System.currentTimeMillis()
        val transitions = mutableListOf<String>()
        val invariants = mutableListOf<InvariantEntry>()

        // S0: Idle (no summary, no scan) -> null (bar hidden)
        val idle = BackupProgress.of(UploadQueueSummary(), scan = null, running = false)
        assertNull(idle)
        transitions += "S0: Idle -> null"

        // S1: Scanning before queue has items -> scan fraction
        val scanning = BackupProgress.of(
            UploadQueueSummary(),
            scan = MediaStoreScanner.ScanProgress(examined = 25, total = 100),
            running = true,
        )
        assertNotNull(scanning)
        assertEquals(0.25f, scanning!!, 0.001f)
        transitions += "S1: Scanning(25/100) -> 0.25"

        // S2: Uploading queued items -> saved / total wins over scan
        val uploading = BackupProgress.of(
            UploadQueueSummary(queued = 4, uploading = 1, uploaded = 5),
            scan = MediaStoreScanner.ScanProgress(examined = 100, total = 100),
            running = true,
        )
        assertNotNull(uploading)
        assertEquals(0.5f, uploading!!, 0.001f)
        transitions += "S2: Uploading(5/10 saved) -> 0.50"

        // S3: Completed (0 remaining, not running) -> null (bar hides)
        val completed = BackupProgress.of(
            UploadQueueSummary(uploaded = 10),
            scan = null,
            running = false,
        )
        assertNull(completed)
        transitions += "S3: Completed(10/10, running=false) -> null"

        invariants += InvariantEntry(
            "progress_bounded_and_hides_at_rest",
            idle == null && scanning in 0f..1f && uploading in 0f..1f && completed == null,
            "idle=null, scan=0.25, upload=0.50, done=null",
        )

        UiReportRecorder.record(
            CheckEntry(
                id = "android-jvm/state_machine/backup_progress",
                platform = "android-jvm",
                category = "state_machine",
                screen = "sync",
                state = "state_machine_trace",
                viewport = "jvm (state-machine)",
                width = 0,
                height = 0,
                theme = "none",
                font_scale = 1.0f,
                passed = invariants.all { it.passed },
                duration_ms = System.currentTimeMillis() - started,
                invariants = invariants,
                transitions = transitions,
            )
        )
    }

    private companion object {
        fun sampleRecord(id: Int): MediaRecord = MediaRecord(
            index = id - 1,
            dbId = id,
            arquivo = "IMG_%04d.jpg".format(id),
            fileMtime = 1_700_000_000.0 + id,
        )
    }
}
