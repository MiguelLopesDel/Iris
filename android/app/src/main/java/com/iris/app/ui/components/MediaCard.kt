package com.iris.app.ui.components

import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.combinedClickable
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.CheckCircle
import androidx.compose.material.icons.outlined.Circle
import androidx.compose.material.icons.filled.MusicNote
import androidx.compose.material.icons.filled.PlayArrow
import androidx.compose.material.icons.outlined.Cloud
import androidx.compose.material.icons.outlined.CloudDone
import androidx.compose.material.icons.outlined.CloudUpload
import androidx.compose.material.icons.outlined.CloudOff
import androidx.compose.material.icons.outlined.Sync
import androidx.compose.material.icons.outlined.BrokenImage
import androidx.compose.material.icons.outlined.HourglassEmpty
import androidx.compose.material.icons.outlined.SyncDisabled
import androidx.compose.material.icons.outlined.Pending
import androidx.compose.material.icons.outlined.PhoneAndroid
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import coil.compose.AsyncImage
import coil.imageLoader
import coil.memory.MemoryCache
import coil.request.ImageRequest
import com.iris.app.IrisApplication
import com.iris.app.R
import com.iris.app.data.model.MediaOrigin
import com.iris.app.data.model.MediaRecord
import com.iris.app.performance.Metric
import com.iris.app.performance.PerformanceMonitor

@OptIn(androidx.compose.foundation.ExperimentalFoundationApi::class)
@Composable
fun MediaCard(
    record: MediaRecord,
    performanceMonitor: PerformanceMonitor? = null,
    /** Where the item lives; null when the screen does not know, and then no badge is shown. */
    origin: MediaOrigin? = null,
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
    /** Starts selecting several items; null where a screen has no selection. */
    onLongClick: (() -> Unit)? = null,
    /** While selecting: whether this item is chosen. Null when not selecting. */
    selected: Boolean? = null,
) {
    val context = LocalContext.current
    val apiClient = (context.applicationContext as IrisApplication).apiClient

    val resolvedThumbUrl = remember(record.index, record.deviceUri, record.localCopyUri, record.thumbnailUrl, record.resolvedPath, record.caminho) {
        // A file on this phone is drawn from the phone: at once, and without the server.
        record.deviceUri ?: record.localCopyUri ?: if (!record.thumbnailUrl.isNullOrBlank()) {
            apiClient.resolveThumbnailUrl(record.thumbnailUrl)
        } else {
            apiClient.resolveMediaUrl(record.resolvedPath ?: record.caminho)
        }
    }
    val imageRequest = remember(resolvedThumbUrl) {
        ImageRequest.Builder(context)
            .data(resolvedThumbUrl)
            .memoryCacheKey(resolvedThumbUrl)
            .phoneThumbnail()
            .crossfade(false)
            .build()
    }
    val inMemoryCache = remember(resolvedThumbUrl) {
        context.imageLoader.memoryCache?.get(MemoryCache.Key(resolvedThumbUrl)) != null
    }
    val finishPreview = remember(resolvedThumbUrl, record.isVideo) {
        performanceMonitor?.begin(if (record.isVideo) Metric.PreviewVideo else Metric.PreviewImage)
    }
    var previewState by remember(resolvedThumbUrl) {
        mutableStateOf(if (inMemoryCache) PreviewState.Ready else PreviewState.Loading)
    }
    val placeholder = remember(record.thumbHash, previewState == PreviewState.Loading) {
        if (previewState == PreviewState.Loading) decodeThumbHash(record.thumbHash) else null
    }

    Box(
        modifier = modifier
            .fillMaxWidth()
            .aspectRatio(1f)
            .clip(RoundedCornerShape(12.dp))
            .background(MaterialTheme.colorScheme.surfaceVariant)
            .combinedClickable(onClick = onClick, onLongClick = onLongClick)
    ) {
        Box(modifier = Modifier.fillMaxSize()) {
            // AsyncImage resolves the request to the actual card dimensions.
            // This prevents a missing server thumbnail from decoding an original
            // camera image at full resolution during a fling.
            AsyncImage(
                model = imageRequest,
                contentDescription = record.cleanFilename,
                contentScale = ContentScale.Crop,
                modifier = Modifier.fillMaxSize(),
                onLoading = { previewState = PreviewState.Loading },
                onSuccess = {
                    finishPreview?.invoke()
                    previewState = PreviewState.Ready
                },
                onError = {
                    finishPreview?.invoke()
                    previewState = PreviewState.Error
                }
            )
            when (previewState) {
                PreviewState.Ready -> Unit
                PreviewState.Error -> PreviewError(isVideo = record.isVideo, isAudio = record.isAudio)
                PreviewState.Loading -> if (placeholder != null) {
                    // Upscaled from a 6x6 grid, so the default bilinear filter
                    // renders it as a soft colour field rather than blocks.
                    Image(
                        bitmap = placeholder,
                        contentDescription = null,
                        contentScale = ContentScale.Crop,
                        modifier = Modifier.fillMaxSize()
                    )
                } else {
                    PreviewPlaceholder(isVideo = record.isVideo, isAudio = record.isAudio)
                }
            }

            if (selected != null) {
                if (selected) {
                    Box(Modifier.fillMaxSize().background(Color.Black.copy(alpha = 0.25f)))
                }
                Icon(
                    imageVector = if (selected) Icons.Default.CheckCircle else Icons.Outlined.Circle,
                    contentDescription = stringResource(if (selected) R.string.viewer_selected else R.string.viewer_not_selected),
                    tint = if (selected) MaterialTheme.colorScheme.primary else Color.White,
                    modifier = Modifier
                        .padding(6.dp)
                        .align(Alignment.TopEnd)
                        .size(24.dp)
                        .background(if (selected) Color.White else Color.Black.copy(alpha = 0.3f), CircleShape)
                )
            }

            // Video or audio badge
            if (record.isVideo || record.isAudio) {
                Box(
                    modifier = Modifier
                        .padding(6.dp)
                        .align(Alignment.TopStart)
                        .size(24.dp)
                        .background(Color.Black.copy(alpha = 0.6f), CircleShape),
                    contentAlignment = Alignment.Center
                ) {
                    Icon(
                        imageVector = if (record.isAudio) Icons.Default.MusicNote else Icons.Default.PlayArrow,
                        contentDescription = stringResource(if (record.isAudio) R.string.gallery_type_audio else R.string.spaces_video),
                        tint = Color.White,
                        modifier = Modifier.size(16.dp)
                    )
                }
            }

            // While selecting, the corner holds the selection mark instead.
            if (selected == null && origin != null) {
                OriginBadge(
                    origin = origin,
                    modifier = Modifier
                        .padding(6.dp)
                        .align(Alignment.TopEnd)
                )
            }
        }
    }
}

/**
 * Says whether the item is also on the phone, still uploading, or server-only.
 *
 * Without this the grid gives no way to tell an item that exists in two places
 * from one that exists in exactly one, which is precisely what a user needs to
 * know before freeing space on the phone.
 *
 * Every state has a badge, including "in both places". Leaving that ordinary
 * case unbadged read as "this item has no state" rather than "it is synced".
 * Its badge is dimmer than the others, so the states that need attention
 * still stand out.
 */
@Composable
private fun OriginBadge(origin: MediaOrigin, modifier: Modifier = Modifier) {
    val (icon, description) = when (origin) {
        MediaOrigin.DEVICE_ONLY -> Icons.Outlined.PhoneAndroid to stringResource(R.string.origin_device_only)
        MediaOrigin.IRIS_ONLY -> Icons.Outlined.Cloud to stringResource(R.string.origin_iris_only)
        MediaOrigin.UPLOADING -> Icons.Outlined.CloudUpload to stringResource(R.string.origin_uploading)
        MediaOrigin.PROCESSING -> Icons.Outlined.Sync to stringResource(R.string.origin_processing)
        MediaOrigin.FAILED -> Icons.Outlined.CloudOff to stringResource(R.string.origin_failed)
        MediaOrigin.ON_DEVICE -> Icons.Outlined.CloudDone to stringResource(R.string.origin_on_device)
        MediaOrigin.CHECKING -> Icons.Outlined.Pending to stringResource(R.string.origin_checking)
        MediaOrigin.NOT_IN_BACKUP -> Icons.Outlined.SyncDisabled to stringResource(R.string.origin_not_in_backup)
    }
    // Dimmed: the ordinary synced state, and a choice the user made.
    val quiet = origin == MediaOrigin.ON_DEVICE || origin == MediaOrigin.NOT_IN_BACKUP

    // A tap says what the icon means: few people know these symbols.
    val context = LocalContext.current
    Box(
        modifier = modifier
            .size(24.dp)
            .background(Color.Black.copy(alpha = if (quiet) 0.35f else 0.6f), CircleShape)
            .clickable(onClickLabel = description) {
                android.widget.Toast.makeText(context, description, android.widget.Toast.LENGTH_SHORT).show()
            },
        contentAlignment = Alignment.Center
    ) {
        Icon(
            imageVector = icon,
            contentDescription = description,
            tint = if (origin == MediaOrigin.FAILED) {
                MaterialTheme.colorScheme.errorContainer
            } else {
                Color.White.copy(alpha = if (quiet) 0.7f else 1f)
            },
            modifier = Modifier.size(15.dp)
        )
    }
}

private enum class PreviewState { Loading, Ready, Error }

@Composable
private fun PreviewPlaceholder(isVideo: Boolean, isAudio: Boolean) {
    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(MaterialTheme.colorScheme.surfaceVariant),
        contentAlignment = Alignment.Center
    ) {
        Icon(
            imageVector = when {
                isAudio -> Icons.Default.MusicNote
                isVideo -> Icons.Default.PlayArrow
                else -> Icons.Outlined.HourglassEmpty
            },
            contentDescription = stringResource(R.string.viewer_preview_loading),
            tint = MaterialTheme.colorScheme.onSurfaceVariant.copy(alpha = 0.55f),
            modifier = Modifier.size(30.dp)
        )
    }
}

@Composable
private fun PreviewError(isVideo: Boolean, isAudio: Boolean) {
    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(MaterialTheme.colorScheme.surfaceVariant),
        contentAlignment = Alignment.Center
    ) {
        Icon(
            // An audio has no picture: its note, not a broken image.
            imageVector = when {
                isAudio -> Icons.Default.MusicNote
                isVideo -> Icons.Default.PlayArrow
                else -> Icons.Outlined.BrokenImage
            },
            contentDescription = stringResource(R.string.viewer_preview_unavailable),
            tint = MaterialTheme.colorScheme.onSurfaceVariant.copy(alpha = 0.65f),
            modifier = Modifier.size(32.dp)
        )
    }
}
