package com.iris.app.ui.screens.detail

import androidx.compose.foundation.pager.PagerState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.snapshotFlow
import androidx.compose.ui.platform.LocalContext
import com.iris.app.IrisApplication
import com.iris.app.data.model.MediaRecord
import com.iris.app.data.net.isActiveNetworkMetered
import com.iris.app.ui.components.rememberImagePrefetcher
import kotlin.math.abs
import kotlinx.coroutines.flow.collectLatest
import kotlinx.coroutines.flow.first

/** What the viewer fetches ahead, and of which pages. */
internal object ViewerPrefetch {
    /** A larger original waits for its page: it would push much else out of the image cache. */
    const val MAX_ORIGINAL_BYTES = 32L * 1024 * 1024

    enum class Kind { NOTHING, THUMBNAIL, ORIGINAL }

    /**
     * Which pages of the viewer to fetch ahead, beyond those the pager already
     * builds ([composed] on each side of the current page).
     *
     * Going forward, only the next one ahead ([reach] pages from the current);
     * going back, only the one behind; just opened, one on each side. A swipe that
     * reverses the direction changes the guess, and the previous one is cancelled.
     */
    fun targets(current: Int, previous: Int?, size: Int, composed: Int = 1, reach: Int = 2): List<Int> {
        if (size <= 0 || reach <= composed) return emptyList()
        val ahead = (composed + 1..reach).map { current + it }
        val behind = (composed + 1..reach).map { current - it }
        val pages = when {
            previous == null || previous == current -> ahead.zip(behind).flatMap { (a, b) -> listOf(a, b) }
            current > previous -> ahead
            else -> behind
        }
        return pages.filter { it in 0 until size }
    }

    /**
     * What to fetch of [record]: what its page draws first. A photo's is the
     * original, megabytes that may never be looked at, so not where data is
     * paid for. The phone's own files are never fetched.
     */
    fun kindOf(record: MediaRecord?, metered: Boolean): Kind = when {
        record == null || record.deviceUri != null || record.localCopyUri != null || record.isAudio -> Kind.NOTHING
        record.isVideo -> if (record.thumbnailUrl.isNullOrBlank()) Kind.NOTHING else Kind.THUMBNAIL
        metered || (record.fileSize ?: 0L) > MAX_ORIGINAL_BYTES -> Kind.NOTHING
        else -> Kind.ORIGINAL
    }
}

/**
 * Fetches the page after those the pager builds, in the direction of travel,
 * into the disk cache, so a second swipe does not wait: its details into the
 * viewer's pool, then its file (a video's thumbnail). It starts once the pages
 * on screen are loaded (ImageTraffic) and is cancelled when the direction
 * changes or the viewer closes.
 */
@Composable
internal fun PrefetchNextPage(
    pagerState: PagerState,
    sequence: List<ViewerItem>,
    viewModelFor: (ViewerItem.Server) -> MediaDetailViewModel,
) {
    val context = LocalContext.current
    val apiClient = (context.applicationContext as IrisApplication).apiClient
    val prefetcher = rememberImagePrefetcher(atOnce = 1)

    suspend fun addressOf(item: ViewerItem): String? {
        val server = item as? ViewerItem.Server ?: return null
        val record = ViewerSequence.record(server) ?: return null
        return when (ViewerPrefetch.kindOf(record, isActiveNetworkMetered(context))) {
            ViewerPrefetch.Kind.NOTHING -> null
            ViewerPrefetch.Kind.THUMBNAIL -> apiClient.resolveThumbnailUrl(record.thumbnailUrl)
            // A grid's list does not say where the file is; the item itself does.
            ViewerPrefetch.Kind.ORIGINAL -> viewModelFor(server).uiState
                .first { it.record != null || !it.isLoading }
                .record?.let { apiClient.resolveMediaUrl(it.resolvedPath ?: it.caminho) }
        }
    }

    LaunchedEffect(pagerState, sequence) {
        val addresses = HashMap<Int, String>()
        var previous: Int? = null
        snapshotFlow { pagerState.settledPage }.collectLatest { page ->
            val targets = ViewerPrefetch.targets(page, previous, sequence.size)
            previous = page
            // A page the pager has just built waits for the fetch made for it: let that finish.
            addresses.keys.retainAll { it in targets || abs(it - page) <= 1 }
            fun update() = prefetcher.update(targets.mapNotNull(addresses::get), keep = addresses.values)
            update()
            for (target in targets) {
                if (target in addresses) continue
                addresses[target] = addressOf(sequence[target]) ?: continue
                update()
            }
        }
    }
}
