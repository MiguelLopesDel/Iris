package com.iris.app.ui.screens.gallery

import androidx.lifecycle.ViewModel
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.ViewModelStore
import com.iris.app.data.local.DeviceGalleryPage
import com.iris.app.data.model.HealthResponse
import com.iris.app.data.model.LocalUploadJob
import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.OnThisDayResponse
import com.iris.app.data.model.RecognizedMedia
import com.iris.app.data.model.RecordsResponse
import com.iris.app.data.model.ServerInfo
import com.iris.app.data.model.TimelineResponse
import com.iris.app.data.repository.GalleryAccountSource
import com.iris.app.data.repository.GalleryDataSource
import com.iris.app.performance.PerformanceMonitor
import java.time.LocalDate
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.advanceUntilIdle
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.runTest
import kotlinx.coroutines.test.setMain
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

@OptIn(ExperimentalCoroutinesApi::class)
class GalleryViewModelTest {

    private val mainDispatcher = StandardTestDispatcher()
    private val stores = mutableListOf<ViewModelStore>()

    @Before
    fun setUp() {
        Dispatchers.setMain(mainDispatcher)
    }

    @After
    fun tearDown() {
        stores.forEach { it.clear() }
        stores.clear()
        Dispatchers.resetMain()
    }

    private fun createViewModel(
        account: FakeAccountSource,
        data: FakeGalleryDataSource,
        mergeDispatcher: kotlinx.coroutines.CoroutineDispatcher = mainDispatcher,
    ): GalleryViewModel {
        val store = ViewModelStore().also { stores += it }
        val factory = object : ViewModelProvider.Factory {
            @Suppress("UNCHECKED_CAST")
            override fun <T : ViewModel> create(modelClass: Class<T>): T = GalleryViewModel(
                accountSource = account,
                performanceMonitor = PerformanceMonitor(),
                galleryDataSource = data,
                mergeDispatcher = mergeDispatcher,
            ) as T
        }
        return ViewModelProvider(store, factory)[GalleryViewModel::class.java]
    }

    private fun serverRecord(id: Int, mtime: Double = 1_700_000_000.0 - id): MediaRecord = MediaRecord(
        index = id - 1,
        dbId = id,
        arquivo = "IMG_%04d.jpg".format(id),
        fileMtime = mtime,
        contentHash = "%064x".format(id),
    )

    private fun deviceRecord(id: Int, mtime: Double = 1_700_000_500.0 - id): MediaRecord = MediaRecord(
        index = -id,
        arquivo = "PHONE_%04d.jpg".format(id),
        fileMtime = mtime,
        deviceUri = "content://media/external/images/media/$id",
        fileSize = 1024L + id,
    )

    private class FakeAccountSource(
        session: String? = "https://iris.test|alice",
    ) : GalleryAccountSource {
        override val sessionIdentity = MutableStateFlow(session)
        override val accountIdentity = MutableStateFlow(session)
        override val serverReplaced = MutableStateFlow(false)
        var uploadQueueGate: CompletableDeferred<Unit>? = null
        var uploadQueue: List<LocalUploadJob> = emptyList()
        var recognized: List<RecognizedMedia> = emptyList()

        override fun hasValidCredentials(): Boolean = sessionIdentity.value != null
        override fun offlineReason(failure: Throwable?): String? = null
        var healthFailure: Throwable? = null
        override suspend fun checkServerHealth(): Result<HealthResponse> =
            healthFailure?.let { Result.failure(it) } ?: Result.success(HealthResponse(status = "ok"))
        override suspend fun getServerInfo(): Result<ServerInfo> = Result.success(ServerInfo())
        override suspend fun getOnThisDay(date: LocalDate): Result<OnThisDayResponse> =
            Result.success(OnThisDayResponse(date = date.toString()))

        override suspend fun getUploadQueue(): List<LocalUploadJob> {
            uploadQueueGate?.await()
            return uploadQueue
        }

        override suspend fun getRecognizedMedia(): List<RecognizedMedia> = recognized
    }

    private class FakeGalleryDataSource : GalleryDataSource {
        var serverItems: List<MediaRecord> = emptyList()
        var deviceItems: List<MediaRecord> = emptyList()
        var deviceGate: CompletableDeferred<Unit>? = null
        var serverPageGate: CompletableDeferred<Unit>? = null
        val requestedServerPages = mutableListOf<Pair<Int, String>>()
        var mirrored: List<MediaRecord> = emptyList()
        var failure: Throwable? = null

        override suspend fun devicePage(page: Int, pageSize: Int, mediaType: String): DeviceGalleryPage {
            deviceGate?.await()
            val start = ((page - 1) * pageSize).coerceAtLeast(0)
            val slice = if (start < deviceItems.size) {
                deviceItems.subList(start, minOf(start + pageSize, deviceItems.size))
            } else {
                emptyList()
            }
            val totalPages = ((deviceItems.size + pageSize - 1) / pageSize).coerceAtLeast(1)
            return DeviceGalleryPage(
                records = slice,
                total = deviceItems.size,
                totalPages = totalPages,
                permissionGranted = true,
            )
        }

        override suspend fun deviceSlice(offset: Int, limit: Int, mediaType: String): List<MediaRecord> = emptyList()
        override suspend fun deviceNewerThan(seconds: Double, mediaType: String): Int = 0

        override suspend fun serverPage(page: Int, pageSize: Int, mediaType: String): Result<RecordsResponse> {
            requestedServerPages += page to mediaType
            serverPageGate?.await()
            failure?.let { return Result.failure(it) }
            val filtered = if (mediaType == "all") serverItems else serverItems.filter { it.mediaType == mediaType }
            val start = ((page - 1) * pageSize).coerceAtLeast(0)
            val slice = if (start < filtered.size) {
                filtered.subList(start, minOf(start + pageSize, filtered.size))
            } else {
                emptyList()
            }
            val totalPages = ((filtered.size + pageSize - 1) / pageSize).coerceAtLeast(1)
            return Result.success(
                RecordsResponse(
                    page = page,
                    perPage = pageSize,
                    total = filtered.size,
                    totalPages = totalPages,
                    records = slice,
                )
            )
        }

        override suspend fun serverTimeline(mediaType: String): Result<TimelineResponse> =
            Result.success(TimelineResponse())

        override suspend fun cachedRecords(offset: Int, limit: Int, mediaType: String): List<MediaRecord> =
            mirrored.filter { mediaType == "all" || it.mediaType == mediaType }.drop(offset).take(limit)
        override suspend fun cachedCount(mediaType: String): Int =
            mirrored.count { mediaType == "all" || it.mediaType == mediaType }
        override suspend fun activateSession(sessionKey: String) {}
        override suspend fun remember(records: List<MediaRecord>, sessionKey: String, isSessionCurrent: () -> Boolean) {}
        override suspend fun clear() {}
    }

    @Test
    fun `without the server the library already seen can be scrolled to its end`() = runTest(mainDispatcher) {
        val pageSize = GalleryViewModel.PAGE_SIZE
        val account = FakeAccountSource().apply { healthFailure = java.net.SocketTimeoutException("timeout") }
        val data = FakeGalleryDataSource().apply {
            mirrored = (1..(pageSize * 2 + 5)).map { serverRecord(it) }
            failure = java.net.SocketTimeoutException("timeout")
        }
        val vm = createViewModel(account, data)
        advanceUntilIdle()
        assertEquals(pageSize, vm.uiState.value.records.size)

        vm.loadNextPage()
        advanceUntilIdle()
        vm.loadNextPage()
        advanceUntilIdle()

        assertEquals(pageSize * 2 + 5, vm.uiState.value.records.size)
        assertEquals("SERVER_OFFLINE", vm.uiState.value.error)
        // The mirror answered: nothing waited for the server to time out.
        assertTrue(data.requestedServerPages.isEmpty())
    }

    @Test
    fun `a server that stops answering is offline, whatever the failure says`() = runTest(mainDispatcher) {
        val data = FakeGalleryDataSource().apply {
            failure = java.net.UnknownHostException("Unable to resolve host")
            mirrored = (1..3).map { serverRecord(it) }
        }
        val vm = createViewModel(FakeAccountSource(), data)
        advanceUntilIdle()

        assertEquals("SERVER_OFFLINE", vm.uiState.value.error)
        assertEquals(3, vm.uiState.value.records.size)
    }

    @Test
    fun `a held-back origin or device merge never overwrites a newer server page`() = runTest(mainDispatcher) {
        val account = FakeAccountSource()
        val data = FakeGalleryDataSource().apply {
            serverItems = (1..12).map { serverRecord(it) }
            deviceItems = (1..2).map { deviceRecord(it) }
        }
        // Hold both upload-queue origins and device-page responses while the server page arrives.
        val originsGate = CompletableDeferred<Unit>()
        val deviceGate = CompletableDeferred<Unit>()
        account.uploadQueueGate = originsGate
        data.deviceGate = deviceGate

        val vm = createViewModel(account, data)
        advanceUntilIdle()

        // The 12 server items have already landed while origins and device pages are still in flight.
        assertEquals(12, vm.uiState.value.records.size)

        // Now release the held-back device page and origin refresh; neither may drop the 12 server items.
        deviceGate.complete(Unit)
        originsGate.complete(Unit)
        advanceUntilIdle()

        assertEquals(14, vm.uiState.value.records.size)
        assertTrue(vm.uiState.value.records.count { it.deviceUri == null } == 12)
        assertTrue(vm.uiState.value.records.count { it.deviceUri != null } == 2)
    }

    @Test
    fun `a paused background merge re-merges when a newer server page lands before it finishes`() = runTest(mainDispatcher) {
        val mergeDispatcher = StandardTestDispatcher(testScheduler)
        val account = FakeAccountSource()
        val data = FakeGalleryDataSource().apply {
            serverItems = (1..12).map { serverRecord(it) }
            deviceItems = (1..2).map { deviceRecord(it) }
        }
        val serverGate = CompletableDeferred<Unit>()
        data.serverPageGate = serverGate

        val vm = createViewModel(account, data, mergeDispatcher = mergeDispatcher)
        // Let device page & origins start merging with 0 server records.
        mainDispatcher.scheduler.runCurrent()

        // Now let the 12-item server page arrive before the earlier merge finishes on mergeDispatcher.
        serverGate.complete(Unit)
        advanceUntilIdle()

        assertEquals(14, vm.uiState.value.records.size)
        assertEquals(12, vm.uiState.value.records.count { it.deviceUri == null })
    }

    @Test
    fun `refreshing while scrolled down keeps all loaded pages instead of shrinking to page 1`() = runTest(mainDispatcher) {
        val pageSize = GalleryViewModel.PAGE_SIZE
        val account = FakeAccountSource()
        val data = FakeGalleryDataSource().apply {
            serverItems = (1..(pageSize * 3)).map { serverRecord(it) }
            deviceItems = emptyList()
        }

        val vm = createViewModel(account, data)
        advanceUntilIdle()
        assertEquals(pageSize, vm.uiState.value.records.size)
        assertEquals(1, vm.uiState.value.page)
        assertEquals(pageSize, vm.uiState.value.sections.sumOf { it.records.size })
        assertEquals(pageSize, vm.uiState.value.recordPositions.size)

        // Scroll down to page 2 and page 3 (3 pages loaded).
        vm.loadNextPage()
        advanceUntilIdle()
        vm.loadNextPage()
        advanceUntilIdle()
        assertEquals(pageSize * 3, vm.uiState.value.records.size)
        assertEquals(3, vm.uiState.value.page)

        // Refresh while scrolled down: must reload pages 1..3 atomically and keep all items.
        data.requestedServerPages.clear()
        vm.refresh()
        advanceUntilIdle()

        assertEquals(listOf(1 to "all", 2 to "all", 3 to "all"), data.requestedServerPages)
        assertEquals(pageSize * 3, vm.uiState.value.records.size)
        assertEquals(3, vm.uiState.value.page)
        assertEquals(pageSize * 3, vm.uiState.value.sections.sumOf { it.records.size })
    }

    @Test
    fun `switching media type resets loaded pages back to page 1`() = runTest(mainDispatcher) {
        val pageSize = GalleryViewModel.PAGE_SIZE
        val account = FakeAccountSource()
        val data = FakeGalleryDataSource().apply {
            serverItems = (1..(pageSize * 3)).map { serverRecord(it).copy(mediaType = if (it % 2 == 0) "video" else "image") }
        }

        val vm = createViewModel(account, data)
        advanceUntilIdle()
        vm.loadNextPage()
        advanceUntilIdle()
        assertEquals(2, vm.uiState.value.page)

        data.requestedServerPages.clear()
        vm.setMediaType("video")
        advanceUntilIdle()

        assertEquals(listOf(1 to "video"), data.requestedServerPages)
        assertEquals(1, vm.uiState.value.page)
        assertEquals(pageSize, vm.uiState.value.records.size)
        assertTrue(vm.uiState.value.records.all { it.mediaType == "video" })
        assertEquals(pageSize, vm.uiState.value.recordPositions.size)
    }

    @Test
    fun `inserting newer items above a scrolled position anchors the grid to the visible item`() = runTest(mainDispatcher) {
        val pageSize = GalleryViewModel.PAGE_SIZE
        val account = FakeAccountSource()
        val data = FakeGalleryDataSource().apply {
            serverItems = (1..(pageSize * 2)).map { serverRecord(it) }
            deviceItems = emptyList()
        }

        val vm = createViewModel(account, data)
        advanceUntilIdle()
        val anchor = vm.uiState.value.records[20]
        vm.onTopItem(anchor, anchor.gridKey)

        // Appending an older page below must NOT disturb scrolling with a landing.
        vm.loadNextPage()
        advanceUntilIdle()
        assertEquals(null, vm.uiState.value.landing)

        // Now two brand-new items arrive above the anchor (e.g. a screenshot or new upload).
        val newer = listOf(
            serverRecord(9001).copy(fileMtime = 2_000_000_000.0),
            serverRecord(9002).copy(fileMtime = 1_999_999_999.0),
        )
        data.serverItems = newer + data.serverItems
        vm.refresh()
        advanceUntilIdle()

        val landing = vm.uiState.value.landing
        assertEquals(anchor.gridKey, landing?.key)
        assertEquals(false, landing?.exact)
        assertEquals(anchor.gridKey, landing?.top)
    }
}
