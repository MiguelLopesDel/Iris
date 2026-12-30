package com.iris.app.ui.screens.gallery

import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.foundation.background
import androidx.compose.foundation.gestures.detectDragGestures
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.wrapContentWidth
import androidx.compose.foundation.lazy.grid.LazyGridState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.derivedStateOf
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.layout.onSizeChanged
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.IntOffset
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.iris.app.data.model.TimelineResponse
import com.iris.app.ui.theme.IrisAccent
import com.iris.app.ui.theme.IrisOnAccent
import java.time.Instant
import java.time.ZoneId
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlin.math.roundToInt

const val GALLERY_RAIL_TAG = "gallery-rail"
const val GALLERY_RAIL_LABEL_TAG = "gallery-rail-label"

/** The whole library along the rail: each day (or month) takes the length of its items. */
internal class LibraryRail(timeline: TimelineResponse, private val zone: ZoneId = ZoneId.systemDefault()) {
    private class Entry(val name: String, val offset: Int, val count: Int)

    private val byDay = timeline.days.isNotEmpty()
    private val entries: List<Entry> =
        if (byDay) timeline.days.filter { it.count > 0 }.map { Entry(it.day, it.offset, it.count) }
        // A server without days answers months only.
        else timeline.buckets.filter { it.count > 0 }.map { Entry(it.month, it.offset, it.count) }
    private val total = entries.lastOrNull()?.let { it.offset + it.count } ?: 0

    /** The items without a date, at the end; null when all have one. */
    private val undated = entries.lastOrNull()?.takeIf { if (byDay) dayOf(it.name) == null else monthOf(it.name) == null }

    val isEmpty: Boolean get() = total == 0

    /** The day (or month) at [fraction] of the rail, as the timeline names it. */
    fun entryAt(fraction: Float): String {
        val position = (fraction * total).toInt().coerceIn(0, total - 1)
        return entries.last { it.offset <= position }.name
    }

    /** Whether [entry] is the newest one: the gallery's start. */
    fun isNewest(entry: String): Boolean = entries.first().name == entry

    /** Where an item of this date is along the rail; later in the day comes first. */
    fun fractionOf(seconds: Double): Float {
        if (seconds <= 0.0) return (undated?.offset ?: total).toFloat() / total
        val moment = Instant.ofEpochSecond(seconds.toLong()).atZone(zone)
        val day = moment.toLocalDate()
        val name = if (byDay) day.toString() else day.toString().take(MONTH_LENGTH)
        // Newest first; a day only the phone has falls where the next older one starts.
        val entry = entries.firstOrNull { it !== undated && it.name <= name } ?: return (undated?.offset ?: total).toFloat() / total
        if (entry.name != name) return entry.offset.toFloat() / total
        val gone = 1f - moment.toLocalTime().toSecondOfDay() / SECONDS_IN_A_DAY
        val inside = if (byDay) gone else (day.lengthOfMonth() - day.dayOfMonth + gone) / day.lengthOfMonth()
        return (entry.offset + entry.count * inside) / total
    }

    private companion object {
        const val MONTH_LENGTH = 7
        const val SECONDS_IN_A_DAY = 86_400f
    }
}

/** How long the finger rests on the rail before the gallery opens there without letting go. */
private const val REST_MILLIS = 350L

/**
 * The rail on the trailing edge. Its length is the whole library ([rail]):
 * dragging shows the date under the finger, and resting or letting go opens
 * the gallery there ([onOpen]; null is its start). Without the server's days
 * (signed out, server away) it covers only the items loaded.
 *
 * Shows while scrolling and fades out after a second.
 */
@Composable
internal fun FastScrollbar(
    gridState: LazyGridState,
    sections: List<DateSection>,
    rail: LibraryRail?,
    /** The date of the item at the top of the grid. */
    dateAtTop: () -> Double?,
    /** The place asked for is still being read. */
    opening: Boolean,
    onOpen: (String?) -> Unit,
    modifier: Modifier = Modifier,
) {
    if (sections.isEmpty()) return
    val scope = rememberCoroutineScope()
    val thumbHeightPx = with(LocalDensity.current) { 32.dp.toPx() }
    val latestRail by rememberUpdatedState(rail)
    val latestDateAtTop by rememberUpdatedState(dateAtTop)
    val latestSections by rememberUpdatedState(sections)
    val latestOnOpen by rememberUpdatedState(onOpen)

    var isDragging by remember { mutableStateOf(false) }
    var dragFraction by remember { mutableFloatStateOf(0f) }
    var trackHeightPx by remember { mutableFloatStateOf(0f) }
    // Asked for by the finger resting; not asked again when it lets go.
    var asked by remember { mutableStateOf<String?>(null) }

    val scrollFraction by remember {
        derivedStateOf {
            val whole = latestRail
            val total = gridState.layoutInfo.totalItemsCount
            when {
                whole != null -> latestDateAtTop()?.let(whole::fractionOf) ?: 0f
                total <= 1 -> 0f
                else -> (gridState.firstVisibleItemIndex.toFloat() / (total - 1)).coerceIn(0f, 1f)
            }
        }
    }

    // Keyed on isScrollInProgress, which changes only as a gesture starts or stops.
    var recentlyScrolled by remember { mutableStateOf(false) }
    LaunchedEffect(gridState.isScrollInProgress, isDragging, opening) {
        if (gridState.isScrollInProgress || isDragging || opening) {
            recentlyScrolled = true
        } else {
            delay(1200)
            recentlyScrolled = false
        }
    }
    val shown = isDragging || recentlyScrolled
    val thumbAlpha by animateFloatAsState(targetValue = if (shown) 1f else 0f, label = "railAlpha")

    fun open(entry: String) {
        if (asked == entry) return
        asked = entry
        latestOnOpen(entry.takeUnless { latestRail?.isNewest(entry) == true })
    }
    LaunchedEffect(isDragging, dragFraction) {
        if (!isDragging) return@LaunchedEffect
        delay(REST_MILLIS)
        latestRail?.let { open(it.entryAt(dragFraction)) }
    }

    fun dragTo(y: Float) {
        // The thumb's middle under the finger: the ends are reached half a thumb before the edge.
        dragFraction = ((y - thumbHeightPx / 2) / (trackHeightPx - thumbHeightPx).coerceAtLeast(1f)).coerceIn(0f, 1f)
        if (latestRail != null) return
        val total = gridState.layoutInfo.totalItemsCount
        if (total > 0) {
            val target = (dragFraction * (total - 1)).roundToInt()
            scope.launch { gridState.scrollToItem(target) }
        }
    }

    // Read during placement: scrolling moves the thumb without composing it again.
    // While the place asked for is read, the thumb stays where the finger left it.
    fun thumbY() = (trackHeightPx - thumbHeightPx).coerceAtLeast(0f) * (if (isDragging || opening) dragFraction else scrollFraction)

    Box(
        modifier = modifier
            .testTag(GALLERY_RAIL_TAG)
            .width(32.dp)
            .onSizeChanged { trackHeightPx = it.height.toFloat() }
            // Only while the thumb shows: hidden, this strip over the last column
            // took the taps meant for its photos.
            .then(if (!shown) Modifier else Modifier.pointerInput(Unit) {
                detectDragGestures(
                    onDragStart = { offset ->
                        asked = null
                        isDragging = true
                        dragTo(offset.y)
                    },
                    onDrag = { change, _ ->
                        change.consume()
                        dragTo(change.position.y)
                    },
                    onDragEnd = {
                        latestRail?.let { open(it.entryAt(dragFraction)) }
                        isDragging = false
                    },
                    onDragCancel = { isDragging = false },
                )
            })
    ) {
        if (isDragging) {
            Text(
                text = rail?.let { monthLabel(it.entryAt(dragFraction)) } ?: loadedLabel(latestSections, dragFraction),
                color = IrisOnAccent,
                fontSize = 13.sp,
                fontWeight = FontWeight.SemiBold,
                maxLines = 1,
                softWrap = false,
                modifier = Modifier
                    .align(Alignment.TopEnd)
                    .offset {
                        IntOffset(
                            x = -40.dp.roundToPx(),
                            y = (thumbY() + thumbHeightPx / 2 - 16.dp.toPx()).roundToInt(),
                        )
                    }
                    // Wider than the rail: held to its width, only a date's first digit fitted.
                    .wrapContentWidth(Alignment.End, unbounded = true)
                    .testTag(GALLERY_RAIL_LABEL_TAG)
                    .background(IrisAccent, RoundedCornerShape(8.dp))
                    .padding(horizontal = 12.dp, vertical = 7.dp),
            )
        }
        Box(
            modifier = Modifier
                .align(Alignment.TopEnd)
                .graphicsLayer { alpha = thumbAlpha }
                .offset { IntOffset(x = 0, y = thumbY().roundToInt()) }
                .width(5.dp)
                .height(32.dp)
                .background(IrisAccent, RoundedCornerShape(3.dp))
        )
    }
}

/** The day at [fraction] of the items loaded. */
private fun loadedLabel(sections: List<DateSection>, fraction: Float): String {
    var left = (fraction * sections.sumOf { it.size }).toInt()
    for (section in sections) {
        left -= section.size
        if (left < 0) return section.label
    }
    return sections.last().label
}
