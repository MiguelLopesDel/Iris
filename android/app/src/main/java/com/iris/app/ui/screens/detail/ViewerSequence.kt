package com.iris.app.ui.screens.detail

import com.iris.app.data.model.MediaRecord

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
    @Volatile
    private var items: List<ViewerItem> = emptyList()

    /** The grid's own list, not a copy of it. */
    @Volatile
    private var records: List<MediaRecord> = emptyList()

    fun set(items: List<ViewerItem>) {
        this.items = items.distinctBy { it.key }
        records = emptyList()
    }

    fun setRecords(records: List<MediaRecord>) {
        set(records.map(ViewerItem::of))
        this.records = records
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

/** One viewer screen's own [ViewerSequence], for as long as the screen is in the back stack. */
internal class KeptSequence : androidx.lifecycle.ViewModel() {
    private var start: ViewerItem? = null
    private var sequence: List<ViewerItem> = emptyList()

    fun of(start: ViewerItem): List<ViewerItem> {
        if (this.start != start) {
            this.start = start
            sequence = ViewerSequence.around(start)
        }
        return sequence
    }
}
