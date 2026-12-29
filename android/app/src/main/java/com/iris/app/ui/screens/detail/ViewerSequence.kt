package com.iris.app.ui.screens.detail

import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.lifecycle.viewModelScope
import com.iris.app.data.model.MediaRecord
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.launch

/** One item the viewer can show: a photo or video in Iris, or one only on this phone. */
internal sealed interface ViewerItem {
    /** Stable across the pager's lifetime, unique within a sequence. */
    val key: String

    /**
     * [localUri]: the phone's copy of the file, shown instead of downloading it ([MediaRecord.localCopyUri]).
     * [dbId]: stable database id so opening the viewer survives catalogue position shifts (#323).
     */
    data class Server(
        val index: Int,
        val localUri: String? = null,
        val dbId: Int? = null,
    ) : ViewerItem {
        override val key: String get() = if (dbId != null && dbId > 0) "server:id:$dbId" else "server:$index"
    }

    data class Device(val uri: String) : ViewerItem {
        override val key: String get() = "device:$uri"
    }

    companion object {
        /** The item a grid record opens: the phone's file when it has one, Iris's otherwise. */
        fun of(record: MediaRecord): ViewerItem =
            record.deviceUri?.let(::Device) ?: Server(
                index = record.index,
                localUri = record.localCopyUri,
                dbId = record.dbId?.takeIf { it > 0 },
            )
    }
}

/**
 * The items the viewer swipes through: those of the grid it was opened from,
 * in that grid's order (the gallery, with the phone's own photos among Iris's,
 * a search, an album, a person, similar photos).
 *
 * Held in memory between the grid and the viewer. After the process is
 * recreated it is gone, and the viewer shows the one item it was opened on.
 */
internal object ViewerSequence {
    /** The grid that goes on past what it had loaded; null when the list is all there is. */
    @Volatile
    private var source: ViewerSource? = null

    @Volatile
    private var items: List<ViewerItem> = emptyList()

    /** The grid's own list, not a copy of it. */
    @Volatile
    private var records: List<MediaRecord> = emptyList()

    fun set(items: List<ViewerItem>) {
        source = null
        this.items = items.distinctBy { it.key }
        records = emptyList()
    }

    fun setRecords(records: List<MediaRecord>, source: ViewerSource? = null) {
        set(records.map(ViewerItem::of))
        this.records = records
        this.source = source
    }

    /** Where the sequence containing [start] goes on; null for an item opened alone. */
    fun sourceFor(start: ViewerItem): ViewerSource? = source?.takeIf { items.any { it.key == start.key } }

    /**
     * [sequence] with what [records] holds after its last item. Only added to:
     * the pages already swiped keep their places, whatever the grid dropped or
     * received above them. Unchanged when its last item is not there.
     */
    fun extended(sequence: List<ViewerItem>, records: List<MediaRecord>): List<ViewerItem> {
        val last = sequence.lastOrNull()?.key ?: return sequence
        val items = records.map(ViewerItem::of)
        val from = items.indexOfLast { it.key == last }
        if (from < 0 || from == items.lastIndex) return sequence
        val known = sequence.mapTo(HashSet()) { it.key }
        return sequence + items.drop(from + 1).filter { known.add(it.key) }
    }

    /** The grid's record of an Iris item, for fetching it ahead; null when it is not known. */
    fun record(index: Int): MediaRecord? = records.firstOrNull { it.index == index }

    /** Looks up by stable [ViewerItem.Server.dbId] when known, falling back to positional [ViewerItem.Server.index]. */
    fun record(item: ViewerItem.Server): MediaRecord? =
        item.dbId?.let { id -> records.firstOrNull { it.dbId == id } }
            ?: records.firstOrNull { it.index == item.index }

    /**
     * The sequence to page through, always containing [start]. Items are
     * matched by [ViewerItem.key]: a route only knows the index, the grid also
     * knows the phone's copy.
     */
    fun around(start: ViewerItem): List<ViewerItem> =
        items.takeIf { list -> list.any { it.key == start.key } } ?: listOf(start)

    /**
     * The page of [sequence] to show: the item saved as [savedKey] when it is
     * still there, [start] otherwise. Always a page of [sequence], so a saved
     * position that outlived its sequence never indexes outside it.
     */
    fun pageOf(sequence: List<ViewerItem>, savedKey: String, start: ViewerItem): Int =
        sequence.indexOfFirst { it.key == savedKey }.takeIf { it >= 0 }
            ?: sequence.indexOfFirst { it.key == start.key }.coerceAtLeast(0)
}

/** A grid the viewer goes on through: the records it has loaded, and how to ask it for more. */
internal class ViewerSource(val records: Flow<List<MediaRecord>>, val loadMore: () -> Unit)

/** One viewer screen's own [ViewerSequence], for as long as the screen is in the back stack. */
internal class KeptSequence : androidx.lifecycle.ViewModel() {
    private var start: ViewerItem? = null
    private var following: kotlinx.coroutines.Job? = null
    private var source: ViewerSource? = null

    /** Grows as the grid behind the viewer loads more. */
    var sequence: List<ViewerItem> by mutableStateOf(emptyList())
        private set

    fun open(start: ViewerItem) {
        if (this.start == start) return
        this.start = start
        sequence = ViewerSequence.around(start)
        source = ViewerSequence.sourceFor(start)
        following?.cancel()
        following = source?.let { source ->
            viewModelScope.launch {
                source.records.collect { sequence = ViewerSequence.extended(sequence, it) }
            }
        }
    }

    /** The item at [page] came on screen: near the end, the grid is asked for its next page. */
    fun onShown(page: Int) {
        if (page >= sequence.size - LOAD_AHEAD) source?.loadMore?.invoke()
    }

    private companion object {
        const val LOAD_AHEAD = 10
    }
}
