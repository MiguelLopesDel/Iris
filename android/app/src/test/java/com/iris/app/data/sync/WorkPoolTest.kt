package com.iris.app.data.sync

import kotlinx.coroutines.delay
import kotlinx.coroutines.test.currentTime
import kotlinx.coroutines.test.runTest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class WorkPoolTest {
    @Test
    fun `every item is done once and results arrive in batches`() = runTest {
        val batches = mutableListOf<Pair<Int, List<Int>>>()
        runInPool((1..7).toList(), parallelism = 3, batchSize = 3, work = { it * 10 }) { done, results ->
            batches += done to results
        }
        assertEquals(listOf(3, 6, 7), batches.map { it.first })
        assertEquals((1..7).map { it * 10 }.toSet(), batches.flatMap { it.second }.toSet())
        assertEquals(7, batches.sumOf { it.second.size })
    }

    @Test
    fun `items that fail count as done but are not handed over`() = runTest {
        val batches = mutableListOf<Pair<Int, List<Int>>>()
        runInPool((1..4).toList(), parallelism = 2, batchSize = 10, work = { if (it % 2 == 0) null else it }) { done, results ->
            batches += done to results
        }
        assertEquals(listOf(4 to listOf(1, 3)), batches.map { it.first to it.second.sorted() })
    }

    @Test
    fun `one slow item does not hold the others`() = runTest {
        // One long video among quick photos: with fixed slices the batch took
        // as long as the slice holding it plus the rest of that slice.
        val durations = listOf(1000L) + List(9) { 100L }
        runInPool(durations, parallelism = 2, batchSize = 10, work = { delay(it); it }) { _, _ -> }
        // The second worker does all nine quick items (900) while the first does the long one.
        assertEquals(1000L, currentTime)
    }

    @Test
    fun `workers keep going while a batch is handled`() = runTest {
        var handledAt = -1L
        var lastFinishedAt = 0L
        runInPool(List(4) { 100L }, parallelism = 1, batchSize = 2, work = { delay(it); lastFinishedAt = currentTime; it }) { done, _ ->
            if (done == 2) {
                handledAt = currentTime
                delay(150) // the server answering
            }
        }
        assertEquals(200L, handledAt)
        // Items 3 and 4 were read during and right after the answer: 400, not 550.
        assertEquals(400L, lastFinishedAt)
        assertTrue(currentTime < 550L)
    }

    @Test
    fun `nothing to do calls nothing`() = runTest {
        var called = false
        runInPool(emptyList<Int>(), parallelism = 2, batchSize = 2, work = { it }) { _, _ -> called = true }
        assertEquals(false, called)
    }
}
