package com.iris.app.ui.screens.spaces

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.background
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.pager.HorizontalPager
import androidx.compose.foundation.pager.rememberPagerState
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.Delete
import androidx.compose.material.icons.filled.Download
import androidx.compose.material.icons.filled.LibraryAdd
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.iris.app.IrisApplication
import com.iris.app.R
import com.iris.app.data.model.SpaceItem
import com.iris.app.ui.components.rememberMediaDownload
import com.iris.app.ui.screens.detail.MediaContent
import com.iris.app.ui.screens.detail.VideoStage
import com.iris.app.ui.screens.detail.ViewerGestures
import com.iris.app.ui.screens.detail.ZoomableMedia
import com.iris.app.ui.theme.IrisTextSoft
import kotlinx.coroutines.launch

/** How many items before the last one ask for the next page. */
private const val NEAR_END = 4

/** What a page of the group's viewer draws: the poster of a video, a photo's own file over its thumbnail. */
internal fun spaceMediaContent(item: SpaceItem, resolve: (String?) -> String): MediaContent {
    val thumbnail = item.thumbnailUrl?.takeIf(String::isNotBlank)?.let(resolve)
    return MediaContent(
        key = "space-item-${item.id}",
        image = when {
            item.isAudio -> null
            item.isVideo -> thumbnail
            else -> resolve(item.originalUrl)
        },
        preview = thumbnail.takeUnless { item.isAudio },
        isVideo = item.isVideo,
        isAudio = item.isAudio,
        description = item.name,
    )
}

/**
 * The group's items full screen, with the gestures of the library's own
 * viewer: swipe between them, zoom, play a video, drag down to close; and what
 * the role allows.
 */
@Composable
internal fun SpaceItemViewer(
    items: List<SpaceItem>,
    start: SpaceItem,
    onClose: () -> Unit,
    onNearEnd: () -> Unit,
    onSave: (SpaceItem) -> Unit,
    onRemove: (SpaceItem) -> Unit,
    onNotice: (String) -> Unit,
) {
    val apiClient = (LocalContext.current.applicationContext as IrisApplication).apiClient
    val download = rememberMediaDownload(onNotice)
    val scope = rememberCoroutineScope()
    var toRemove by remember { mutableStateOf<SpaceItem?>(null) }
    var chromeVisible by remember { mutableStateOf(true) }
    var zoomed by remember { mutableStateOf(false) }
    val pagerState = rememberPagerState(
        initialPage = items.indexOfFirst { it.id == start.id }.coerceAtLeast(0),
    ) { items.size }
    BackHandler(onBack = onClose)

    // The last item was removed: nothing left to show.
    LaunchedEffect(items.isEmpty()) { if (items.isEmpty()) onClose() }
    LaunchedEffect(pagerState.currentPage, items.size) {
        zoomed = false
        if (pagerState.currentPage >= items.size - NEAR_END) onNearEnd()
    }
    val current = items.getOrNull(pagerState.currentPage.coerceAtMost(items.size - 1))

    // Takes every touch, so none reaches the grid behind.
    Box(Modifier.fillMaxSize().background(Color.Black).pointerInput(Unit) { detectTapGestures { } }) {
        HorizontalPager(
            state = pagerState,
            userScrollEnabled = !zoomed,
            key = { items.getOrNull(it)?.id ?: -it },
            beyondViewportPageCount = 1,
            modifier = Modifier.fillMaxSize(),
        ) { page ->
            val item = items.getOrNull(page) ?: return@HorizontalPager
            val isCurrent = page == pagerState.currentPage
            ZoomableMedia(
                content = remember(item) { spaceMediaContent(item, apiClient::resolveThumbnailUrl) },
                isCurrent = isCurrent,
                onTap = { chromeVisible = !chromeVisible },
                onZoomChanged = { if (isCurrent) zoomed = it },
                onSwipe = { if (it == ViewerGestures.Swipe.CLOSE) onClose() },
                onTurnPage = { step ->
                    val target = (pagerState.currentPage + step).coerceIn(0, (items.size - 1).coerceAtLeast(0))
                    scope.launch { pagerState.animateScrollToPage(target) }
                },
                video = {
                    VideoStage(
                        mediaUrl = apiClient.resolveThumbnailUrl(item.originalUrl),
                        okHttpClient = apiClient.authenticatedOkHttpClient,
                        audio = item.isAudio,
                        onControlsShown = { if (isCurrent) chromeVisible = it },
                    )
                },
            )
        }
        if (chromeVisible && current != null) {
            Row(
                Modifier.fillMaxWidth().background(Color.Black.copy(alpha = 0.55f)).statusBarsPadding().padding(4.dp),
                verticalAlignment = Alignment.CenterVertically,
            ) {
                IconButton(onClick = onClose) {
                    Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = stringResource(R.string.common_back), tint = Color.White)
                }
                Column {
                    Text(current.name, color = Color.White, fontSize = 15.sp)
                    current.addedByUsername?.let {
                        Text(stringResource(R.string.spaces_added_by, it), color = IrisTextSoft, fontSize = 12.sp)
                    }
                }
            }
            Row(
                Modifier.align(Alignment.BottomCenter).fillMaxWidth()
                    .background(Color.Black.copy(alpha = 0.55f)).navigationBarsPadding().padding(vertical = 10.dp),
                horizontalArrangement = Arrangement.SpaceEvenly,
            ) {
                ViewerAction(Icons.Default.LibraryAdd, stringResource(R.string.spaces_action_save)) { onSave(current) }
                ViewerAction(Icons.Default.Download, stringResource(R.string.spaces_action_download)) {
                    download(apiClient.resolveThumbnailUrl(current.originalUrl), current.name)
                }
                if (current.canRemove) {
                    ViewerAction(Icons.Default.Delete, stringResource(R.string.common_remove)) { toRemove = current }
                }
            }
        }
    }

    toRemove?.let { item ->
        AlertDialog(
            onDismissRequest = { toRemove = null },
            title = { Text(stringResource(R.string.spaces_remove_title)) },
            text = { Text(stringResource(R.string.spaces_remove_message)) },
            confirmButton = {
                TextButton(onClick = { toRemove = null; onRemove(item) }) { Text(stringResource(R.string.common_remove)) }
            },
            dismissButton = { TextButton(onClick = { toRemove = null }) { Text(stringResource(R.string.common_cancel)) } },
        )
    }
}
