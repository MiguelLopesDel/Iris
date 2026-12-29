package com.iris.app.ui.screens.detail

import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.RecordMetadataResponse
import com.iris.app.data.model.SearchResponse
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.advanceUntilIdle
import kotlinx.coroutines.test.runTest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Test

@OptIn(ExperimentalCoroutinesApi::class)
class MediaDetailViewModelTest {

    private class FakeDetailSource(
        private val detailAnswer: (Int, Int?) -> Result<MediaRecord>,
    ) : MediaDetailSource {
        override val sessionIdentity = MutableStateFlow<String?>("https://iris.test|alice")
        val detailCalls = mutableListOf<Pair<Int, Int?>>()
        val metadataCalls = mutableListOf<Int>()
        val similarCalls = mutableListOf<Int>()

        override suspend fun getRecordDetail(idx: Int, dbId: Int?): Result<MediaRecord> {
            detailCalls += idx to dbId
            return detailAnswer(idx, dbId)
        }

        override suspend fun getRecordMetadata(idx: Int, dbId: Int?): Result<RecordMetadataResponse> {
            metadataCalls += idx
            return Result.success(RecordMetadataResponse())
        }

        override suspend fun searchSimilar(idx: Int, topK: Int, dbId: Int?, quick: Boolean): Result<SearchResponse> {
            if (!quick) similarCalls += idx
            return Result.success(SearchResponse())
        }

        override suspend fun setFavorite(idx: Int, favorite: Boolean): Result<Unit> = Result.success(Unit)
        override suspend fun moveToTrash(dbIds: List<Int>): Result<Int> = Result.success(dbIds.size)
        override suspend fun renameRecord(idx: Int, name: String): Result<Unit> = Result.success(Unit)
        override suspend fun findLocalUriBySha256(sha256: String): String? = null
    }

    @Test
    fun `opening with a stale index resolves by dbId and adopts the live index`() = runTest {
        val dispatcher = StandardTestDispatcher(testScheduler)
        val source = FakeDetailSource { _, _ ->
            // Position shifted from 5 to 7 after items arrived, but dbId 42 matches.
            Result.success(MediaRecord(index = 7, dbId = 42, arquivo = "IMG_0042.jpg"))
        }

        val vm = MediaDetailViewModel(
            recordIndex = 5,
            source = source,
            dbId = 42,
            mainDispatcher = dispatcher,
        )
        advanceUntilIdle()
        vm.loadSimilars()
        advanceUntilIdle()

        assertEquals(listOf(5 to 42), source.detailCalls)
        assertEquals(7, vm.uiState.value.recordIndex)
        assertEquals(42, vm.uiState.value.record?.dbId)
        assertEquals(listOf(7), source.metadataCalls)
        assertEquals(listOf(7), source.similarCalls)
        vm.dispose()
    }

    @Test
    fun `an older server returning another dbId at a stale index is refused`() = runTest {
        val dispatcher = StandardTestDispatcher(testScheduler)
        val source = FakeDetailSource { _, _ ->
            // Older server ignored ?db_id=42 and returned whatever now sits at index 5 (dbId 99).
            Result.success(MediaRecord(index = 5, dbId = 99, arquivo = "OTHER.jpg"))
        }

        val vm = MediaDetailViewModel(
            recordIndex = 5,
            source = source,
            dbId = 42,
            mainDispatcher = dispatcher,
        )
        advanceUntilIdle()

        assertNull(vm.uiState.value.record)
        assertNotNull(vm.uiState.value.error)
        assertEquals(emptyList<Int>(), source.metadataCalls)
        vm.dispose()
    }
}
