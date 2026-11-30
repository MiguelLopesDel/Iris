package com.iris.app.data.sync

import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.launch

/**
 * Runs [work] over [items] with [parallelism] workers taking the next item as
 * soon as they finish one, and hands the results to [onBatch] every
 * [batchSize] items while the workers go on.
 *
 * Splitting the items into fixed slices made each batch wait for its slowest
 * slice: one long video held every other file of the batch, and nothing was
 * read while the batch's answer was awaited. Results come in completion order;
 * a null result (an item that could not be done) counts as done but is not
 * handed over. [onBatch] gets how many items are done so far.
 */
internal suspend fun <T, R : Any> runInPool(
    items: List<T>,
    parallelism: Int,
    batchSize: Int,
    work: suspend (T) -> R?,
    onBatch: suspend (done: Int, results: List<R>) -> Unit,
) {
    require(parallelism > 0 && batchSize > 0)
    if (items.isEmpty()) return
    coroutineScope {
        val queue = Channel<T>(Channel.UNLIMITED)
        items.forEach { queue.trySend(it) }
        queue.close()
        // Bounded: workers wait rather than run far ahead of a slow onBatch.
        val finished = Channel<R?>(batchSize)
        val workers = List(parallelism.coerceAtMost(items.size)) {
            launch { for (item in queue) finished.send(work(item)) }
        }
        launch {
            workers.forEach { it.join() }
            finished.close()
        }
        var done = 0
        val batch = mutableListOf<R>()
        var sinceFlush = 0
        for (result in finished) {
            done++
            sinceFlush++
            result?.let(batch::add)
            if (sinceFlush == batchSize || done == items.size) {
                onBatch(done, batch.toList())
                batch.clear()
                sinceFlush = 0
            }
        }
    }
}
