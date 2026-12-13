package com.iris.app.ui.screens.detail

import com.iris.app.data.model.MediaRecord

/** One item the viewer can show: a photo or video in Iris, or one only on this phone. */
internal sealed interface ViewerItem {
    /** Stable across the pager's lifetime, unique within a sequence. */
    val key: String

    /** [localUri]: the phone's copy of the file, shown instead of downloading it ([MediaRecord.localCopyUri]). */
    data class Server(val index: Int, val localUri: String? = null) : ViewerItem {
        override val key: String get() = "server:$index"
    }

    data class Device(val uri: String) : ViewerItem {
        override val key: String get() = "device:$uri"
    }

    companion object {
        /** The item a grid record opens: the phone's file when it has one, Iris's otherwise. */
        fun of(record: MediaRecord): ViewerItem =
            record.deviceUri?.let(::Device) ?: Server(record.index, record.localCopyUri)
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

    @Volatile
    private var previews: Map<Int, Preview> = emptyMap()

    /** What the viewer fetches of an Iris item before showing it: its file, or for a video its thumbnail. */
    data class Preview(val path: String?, val thumbnailUrl: String?, val isVideo: Boolean, val isAudio: Boolean)

    fun set(items: List<ViewerItem>) {
        this.items = items.distinctBy { it.key }
        previews = emptyMap()
    }

    fun setRecords(records: List<MediaRecord>) {
        set(records.map(ViewerItem::of))
        previews = records.asSequence()
            .filter { it.deviceUri == null && it.localCopyUri == null }
            .associate { it.index to Preview(it.resolvedPath ?: it.caminho, it.thumbnailUrl, it.isVideo, it.isAudio) }
    }

    /** The grid's record of an Iris item, for fetching it ahead; null when it is not known. */
    fun preview(index: Int): Preview? = previews[index]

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
