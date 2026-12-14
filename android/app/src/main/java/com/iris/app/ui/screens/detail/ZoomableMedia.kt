package com.iris.app.ui.screens.detail

import androidx.compose.animation.core.animate
import androidx.compose.animation.core.tween
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.gestures.awaitEachGesture
import androidx.compose.foundation.gestures.awaitFirstDown
import androidx.compose.foundation.gestures.calculatePan
import androidx.compose.foundation.gestures.calculateZoom
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.MusicNote
import androidx.compose.material.icons.filled.PlayArrow
import androidx.compose.material3.Icon
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clipToBounds
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.ImageBitmap
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.hapticfeedback.HapticFeedbackType
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.layout.onSizeChanged
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalHapticFeedback
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.toSize
import coil.compose.AsyncImage
import coil.imageLoader
import coil.memory.MemoryCache
import coil.request.ImageRequest
import com.iris.app.R
import com.iris.app.data.model.MediaRecord
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch

/** What a page shows: a photo, or a video's still (an audio's icon) with a play button until it plays. */
internal data class MediaContent(
    val key: String,
    /** What Coil loads: an URL for Iris's items, a content URI for the phone's. */
    val image: Any?,
    /**
     * What the grid drew for this item, shown until [image] is there: a smaller
     * file for Iris's photos, [image] itself where the grid draws the same one.
     */
    val preview: String? = null,
    /** Shown until there is a preview; a few pixels, stretched. */
    val placeholder: ImageBitmap? = null,
    val isVideo: Boolean = false,
    /** Played like a video, with a music icon where a video has its still. */
    val isAudio: Boolean = false,
    val description: String = "",
) {
    val isPlayable: Boolean get() = isVideo || isAudio

    companion object {
        /**
         * Whether a viewer page may fetch the original file. On metered networks,
         * off-screen neighbour pages composed by the pager keep their thumbnail
         * until the user swipes to them.
         */
        fun shouldLoadOriginal(isCurrent: Boolean, metered: Boolean): Boolean =
            isCurrent || !metered

        /**
         * What a page shows of an item of Iris. [details] are the item as the
         * server answers when it is opened, with the address of its file;
         * until they come, [listed], the grid's own record, is enough for the
         * preview. When [loadOriginal] is false, a photo keeps only its
         * thumbnail until the page becomes current. Null when neither says
         * what to draw.
         */
        fun of(
            key: String,
            details: MediaRecord?,
            listed: MediaRecord?,
            thumbnailUrl: (String?) -> String,
            mediaUrl: (String?) -> String,
            loadOriginal: Boolean = true,
        ): MediaContent? {
            val record = details ?: listed?.takeUnless { it.thumbnailUrl.isNullOrBlank() } ?: return null
            val thumbnail = record.thumbnailUrl?.takeIf(String::isNotBlank)?.let(thumbnailUrl)
            return MediaContent(
                key = key,
                image = when {
                    record.isAudio -> null
                    record.isVideo -> thumbnail
                    !loadOriginal -> null
                    else -> details?.let { mediaUrl(it.resolvedPath ?: it.caminho) }
                },
                preview = thumbnail.takeUnless { record.isAudio },
                isVideo = record.isVideo,
                isAudio = record.isAudio,
                description = record.cleanFilename,
            )
        }
    }
}

/**
 * A photo or video filling its page, with the gestures of a phone gallery:
 *
 * - tap: show or hide the controls (after the double-tap window, so a double
 *   tap is not taken for two taps);
 * - double tap: zoom in at that point, or back out;
 * - double tap and drag: zoom with one finger, down to enlarge, up to shrink;
 * - two fingers: zoom; once zoomed, one finger pans, and pushing past the
 *   photo's edge turns the page;
 * - unzoomed, sideways drags are the pager's; dragging down shrinks the photo
 *   and closes the viewer, dragging up opens the information panel;
 * - with [text] (a photo), a long press selects the word under the finger and
 *   dragging grows the selection; the selection's handles can be dragged, and
 *   a tap clears it.
 */
@Composable
internal fun ZoomableMedia(
    content: MediaContent,
    isCurrent: Boolean,
    onTap: () -> Unit,
    onZoomChanged: (Boolean) -> Unit,
    onSwipe: (ViewerGestures.Swipe) -> Unit,
    onTurnPage: (Int) -> Unit,
    text: PhotoTextState? = null,
    video: @Composable () -> Unit,
) {
    val scope = rememberCoroutineScope()
    val density = LocalDensity.current
    val swipeThreshold = with(density) { 96.dp.toPx() }
    val edgeThreshold = with(density) { 72.dp.toPx() }
    val handleSlack = with(density) { 28.dp.toPx() }
    val haptics = LocalHapticFeedback.current

    var scale by remember(content.key) { mutableFloatStateOf(1f) }
    var offset by remember(content.key) { mutableStateOf(Offset.Zero) }
    var dragY by remember(content.key) { mutableFloatStateOf(0f) }
    var closing by remember(content.key) { mutableStateOf(false) }
    var size by remember { mutableStateOf(Size.Zero) }
    var playing by remember(content.key) { mutableStateOf(false) }
    // The previous tap, to tell a double tap from two taps.
    var lastTapAt by remember { mutableLongStateOf(0L) }
    var lastTapPosition by remember { mutableStateOf(Offset.Zero) }
    var pendingTap by remember { mutableStateOf<Job?>(null) }
    val zoomable = !content.isPlayable
    val textLayer = text?.takeIf { zoomable }
    textLayer?.size = size

    // A point on screen, in the page's own coordinates before the zoom
    // (the layer scales around the centre, then moves by the offset).
    fun unzoomed(point: Offset): Offset {
        val centre = Offset(size.width / 2f, size.height / 2f)
        return centre + (point - centre - offset) / scale
    }

    // Leaving a page puts it back the way it opened.
    LaunchedEffect(isCurrent) {
        if (!isCurrent) {
            scale = 1f
            offset = Offset.Zero
            playing = false
        }
    }

    fun zoomTo(target: Float, point: Offset) {
        val startScale = scale
        val startOffset = offset
        scope.launch {
            animate(startScale, target) { value, _ ->
                scale = value
                offset = if (target > startScale) {
                    ViewerGestures.offsetKeeping(point, size, value)
                } else {
                    // Zooming out: shrink the translation along with the scale.
                    val progress = if (startScale > 1f) (value - 1f) / (startScale - 1f) else 0f
                    startOffset * progress
                }
            }
            onZoomChanged(scale > 1f)
        }
    }

    Box(
        modifier = Modifier
            .fillMaxSize()
            // A zoomed image stays inside the page, off the status bar and the next page.
            .clipToBounds()
            .onSizeChanged { size = it.toSize() }
            .pointerInput(content.key, playing, textLayer) {
                if (playing) return@pointerInput
                val doubleTapTimeout = viewConfiguration.doubleTapTimeoutMillis
                val slop = viewConfiguration.touchSlop
                val longPressTimeout = viewConfiguration.longPressTimeoutMillis
                awaitEachGesture {
                    val down = awaitFirstDown(requireUnconsumed = false)
                    val secondTap = zoomable &&
                        down.uptimeMillis - lastTapAt <= doubleTapTimeout &&
                        (down.position - lastTapPosition).getDistance() < slop * 6
                    if (secondTap) pendingTap?.cancel()

                    var mode = Mode.NONE
                    var total = Offset.Zero
                    var overscrollX = 0f
                    val startScale = scale
                    var upAt = down.uptimeMillis
                    var consumedElsewhere = false
                    // On a selection's handle, the finger drags the handle from the start.
                    val handle = textLayer?.handleAt(unzoomed(down.position), handleSlack / scale)
                    if (handle != null) {
                        mode = Mode.HANDLE
                        down.consume()
                    }
                    do {
                        // A still finger on a photo, held long enough, starts selecting its text.
                        val waitLongPress = textLayer != null && mode == Mode.NONE && !secondTap
                        val remaining = down.uptimeMillis + longPressTimeout - upAt
                        var waited = if (waitLongPress && remaining > 0) {
                            withTimeoutOrNull(remaining) { awaitPointerEvent() }
                        } else {
                            null
                        }
                        if (waitLongPress && waited == null) {
                            mode = Mode.SELECT
                            pendingTap?.cancel()
                            haptics.performHapticFeedback(HapticFeedbackType.LongPress)
                            textLayer?.pressAt(unzoomed(down.position))
                        }
                        if (waited == null) waited = awaitPointerEvent()
                        val event = waited
                        val pressed = event.changes.count { it.pressed }
                        upAt = event.changes.maxOf { it.uptimeMillis }
                        if (event.changes.any { it.isConsumed }) consumedElsewhere = true
                        if (mode == Mode.SELECT || mode == Mode.HANDLE) {
                            event.changes.firstOrNull { it.pressed }?.let { finger ->
                                textLayer?.dragTo(unzoomed(finger.position), handle)
                            }
                            event.changes.forEach { it.consume() }
                            continue
                        }
                        if (zoomable && pressed >= 2) {
                            mode = Mode.TRANSFORM
                            scale = (scale * event.calculateZoom()).coerceIn(1f, ViewerGestures.MAX_SCALE)
                            offset = if (scale > 1f) {
                                ViewerGestures.clampOffset(offset + event.calculatePan(), size, scale)
                            } else {
                                Offset.Zero
                            }
                            onZoomChanged(scale > 1f)
                            event.changes.forEach { it.consume() }
                            continue
                        }
                        if (mode == Mode.TRANSFORM) continue
                        val pan = event.calculatePan()
                        total += pan
                        when {
                            mode == Mode.QUICK_ZOOM || (secondTap && mode == Mode.NONE && total.getDistance() > slop) -> {
                                mode = Mode.QUICK_ZOOM
                                scale = ViewerGestures.quickZoomScale(startScale, total.y, size.height)
                                offset = if (scale > 1f) ViewerGestures.offsetKeeping(down.position, size, scale) else Offset.Zero
                                event.changes.forEach { it.consume() }
                            }
                            scale > 1f -> {
                                // A still finger is a tap (the double tap that zooms back out).
                                if (mode == Mode.PAN || total.getDistance() > slop) {
                                    mode = Mode.PAN
                                    val wanted = offset + pan
                                    val clamped = ViewerGestures.clampOffset(wanted, size, scale)
                                    overscrollX += wanted.x - clamped.x
                                    offset = clamped
                                    event.changes.forEach { it.consume() }
                                }
                            }
                            else -> {
                                if (mode == Mode.NONE && ViewerGestures.isVertical(total, slop)) mode = Mode.VERTICAL
                                if (mode == Mode.VERTICAL) {
                                    dragY = total.y
                                    event.changes.forEach { it.consume() }
                                } else if (total.getDistance() > slop) {
                                    // Sideways: the pager's, not a tap.
                                    mode = Mode.SIDEWAYS
                                }
                            }
                        }
                    } while (event.changes.any { it.pressed })

                    when (mode) {
                        Mode.VERTICAL -> {
                            val verdict = ViewerGestures.swipeVerdict(dragY, swipeThreshold)
                            val from = dragY
                            if (verdict == ViewerGestures.Swipe.CLOSE) {
                                if (!closing) {
                                    closing = true
                                    // Carry on down, shrinking and fading, then close.
                                    scope.launch {
                                        animate(from, size.height * 0.6f, animationSpec = tween(160)) { value, _ -> dragY = value }
                                        onSwipe(verdict)
                                        // Closing the information panel keeps this page mounted.
                                        // Return the image to its resting position after the dismissal.
                                        ViewerGestures.dragOffsetAfterSwipe(verdict)?.let { target ->
                                            animate(dragY, target, animationSpec = tween(180)) { value, _ -> dragY = value }
                                        }
                                        closing = false
                                    }
                                }
                            } else {
                                onSwipe(verdict)
                                scope.launch { animate(from, 0f) { value, _ -> dragY = value } }
                            }
                        }
                        Mode.PAN -> ViewerGestures.edgePage(overscrollX, edgeThreshold).takeIf { it != 0 }?.let(onTurnPage)
                        Mode.QUICK_ZOOM, Mode.TRANSFORM -> {
                            if (scale <= 1f) offset = Offset.Zero
                            onZoomChanged(scale > 1f)
                            lastTapAt = 0L
                        }
                        Mode.SIDEWAYS, Mode.SELECT, Mode.HANDLE -> Unit
                        Mode.NONE -> when {
                            consumedElsewhere -> Unit // a button on the page (play) took it
                            secondTap -> {
                                lastTapAt = 0L
                                if (scale > 1f) zoomTo(1f, down.position) else zoomTo(ViewerGestures.DOUBLE_TAP_SCALE, down.position)
                            }
                            !zoomable -> onTap()
                            else -> {
                                lastTapAt = upAt
                                lastTapPosition = down.position
                                pendingTap = scope.launch {
                                    delay(doubleTapTimeout)
                                    // With text selected, a tap lets go of it, as in any text.
                                    if (textLayer?.selection != null) textLayer.clearSelection() else onTap()
                                }
                            }
                        }
                    }
                }
            }
            .graphicsLayer {
                val (look, fade) = ViewerGestures.closingLook(dragY, size.height)
                // Follows the finger down while closing; the panel takes over going up.
                translationY = dragY.coerceAtLeast(0f)
                scaleX = look
                scaleY = look
                alpha = fade
            },
        contentAlignment = Alignment.Center
    ) {
        if (content.isPlayable) {
            if (playing) {
                // An audio has no picture: its icon stays behind the player's controls.
                if (content.isAudio) AudioIcon(content.description)
                video()
            } else {
                // A still with a large play button: plain to see, and the pager
                // can still be swiped, which a live player view would capture.
                if (content.isAudio) {
                    AudioIcon(content.description)
                } else {
                    AsyncImage(
                        model = imageRequest(content.image, content.preview, crossfade = false),
                        contentDescription = content.description,
                        contentScale = ContentScale.Fit,
                        modifier = Modifier.fillMaxSize()
                    )
                }
                Box(
                    modifier = Modifier
                        .size(80.dp)
                        .background(Color.Black.copy(alpha = 0.55f), CircleShape)
                        .pointerInput(Unit) { detectTapGestures(onTap = { playing = true }) },
                    contentAlignment = Alignment.Center
                ) {
                    Icon(
                        Icons.Default.PlayArrow,
                        contentDescription = stringResource(R.string.viewer_play_video),
                        tint = Color.White,
                        modifier = Modifier.size(48.dp)
                    )
                }
            }
        } else {
            Box(
                modifier = Modifier
                    .fillMaxSize()
                    .graphicsLayer {
                        scaleX = scale
                        scaleY = scale
                        translationX = offset.x
                        translationY = offset.y
                    },
                contentAlignment = Alignment.Center
            ) {
                PhotoLayers(content)
                textLayer?.let { PhotoTextLayer(it, scale) }
            }
        }
    }
}

/**
 * The photo, sharpening in place: the preview stays under the original until
 * that one is drawn, and both fill the same rectangle, so nothing moves and
 * nothing goes dark in between. Afterwards only the original is left, or a
 * transparent one would show the preview through it.
 */
@Composable
private fun PhotoLayers(content: MediaContent) {
    val cache = LocalContext.current.imageLoader.memoryCache
    var originalDrawn by remember(content.key, content.image) { mutableStateOf(false) }
    // Drawn by the grid a moment ago, so it is there from the first frame.
    var previewDrawn by remember(content.key, content.preview) {
        mutableStateOf(content.preview != null && cache?.get(MemoryCache.Key(content.preview)) != null)
    }
    val ownPreview = content.preview?.takeIf { it != content.image?.toString() }
    if (!originalDrawn) {
        // Square whatever the photo's shape, so it must not stand out behind the preview.
        content.placeholder?.takeIf { !previewDrawn }?.let {
            Image(it, contentDescription = null, contentScale = ContentScale.Fit, modifier = Modifier.fillMaxSize())
        }
        if (ownPreview != null) {
            AsyncImage(
                model = imageRequest(ownPreview, ownPreview, crossfade = false),
                contentDescription = content.description.takeIf { content.image == null },
                contentScale = ContentScale.Fit,
                modifier = Modifier.fillMaxSize(),
                onSuccess = { previewDrawn = true },
            )
        }
    }
    if (content.image != null) {
        val fadeIn = remember(content.key, content.image) { content.placeholder == null && content.preview == null }
        AsyncImage(
            model = imageRequest(content.image, content.preview, crossfade = fadeIn),
            contentDescription = content.description,
            contentScale = ContentScale.Fit,
            modifier = Modifier.fillMaxSize(),
            onSuccess = { originalDrawn = true },
        )
    }
}

/** Loads [data]; where the grid drew the same file, its smaller copy is shown from memory meanwhile. */
@Composable
private fun imageRequest(data: Any?, preview: String?, crossfade: Boolean): ImageRequest {
    val context = LocalContext.current
    return remember(context, data, preview, crossfade) {
        ImageRequest.Builder(context)
            .data(data)
            .crossfade(crossfade)
            .apply { if (preview != null && preview == data?.toString()) placeholderMemoryCacheKey(preview) }
            .build()
    }
}

private enum class Mode { NONE, TRANSFORM, PAN, QUICK_ZOOM, VERTICAL, SIDEWAYS, SELECT, HANDLE }

/** What an audio shows where a photo or a video's still would be. */
@Composable
private fun AudioIcon(description: String) {
    Icon(
        Icons.Default.MusicNote,
        contentDescription = description,
        tint = Color.White.copy(alpha = 0.35f),
        modifier = Modifier.size(160.dp)
    )
}
