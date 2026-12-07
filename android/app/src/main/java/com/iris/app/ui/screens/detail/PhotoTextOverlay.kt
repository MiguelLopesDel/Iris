package com.iris.app.ui.screens.detail

import android.content.Context
import android.os.Build
import android.widget.Toast
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Close
import androidx.compose.material.icons.outlined.ContentCopy
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.Stable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalClipboardManager
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.graphics.drawable.toBitmap
import coil.imageLoader
import coil.request.ImageRequest
import coil.request.SuccessResult
import com.google.mlkit.vision.common.InputImage
import com.google.mlkit.vision.text.TextRecognition
import com.google.mlkit.vision.text.latin.TextRecognizerOptions
import com.iris.app.R
import com.iris.app.ui.theme.IrisAccent
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.launch
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.withContext
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException

/** The photo's longest side when it is read: enough for small print, light on memory. */
private const val READ_SIZE = 2048

/**
 * The text of the photo on screen, read on the phone itself (ML Kit, no
 * network, nothing stored), and what of it is selected.
 *
 * Points given to it are in the page's own coordinates, before zoom: the
 * photo fills that page fitted, so [size] is enough to place each glyph.
 */
@Stable
internal class PhotoTextState(
    private val context: Context,
    private val image: Any,
    private val scope: CoroutineScope,
) {
    sealed interface Reading {
        data object Idle : Reading
        data object Busy : Reading
        data object Failed : Reading
        data class Done(val width: Int, val height: Int, val glyphs: List<PhotoText.Glyph>) : Reading
    }

    enum class Handle { START, END }

    var reading by mutableStateOf<Reading>(Reading.Idle)
        private set

    /** The text button was pressed: show where the text is, and the bar to copy it. */
    var showing by mutableStateOf(false)
        private set

    var selection by mutableStateOf<IntRange?>(null)
        private set

    /** The page's size, set by the page that shows the photo. */
    var size: Size = Size.Zero

    /** True while the viewer belongs to the text: its bar, back and taps. */
    val active: Boolean get() = showing || selection != null

    private var job: Job? = null
    private var pressedWord: IntRange? = null
    private var pendingPress: Offset? = null

    private val done get() = reading as? Reading.Done
    private val fit get() = done?.let { PhotoText.fit(it.width, it.height, size.width, size.height) }

    fun show() {
        showing = true
        read()
    }

    fun close() {
        showing = false
        selection = null
        pendingPress = null
    }

    fun clearSelection() {
        selection = null
    }

    fun selectAll() {
        val glyphs = done?.glyphs ?: return
        if (glyphs.isNotEmpty()) selection = glyphs.indices
    }

    fun selectedText(): String {
        val glyphs = done?.glyphs ?: return ""
        return PhotoText.textOf(glyphs, selection ?: glyphs.indices)
    }

    /** A long press at [point]: select the word there, once the text is read. */
    fun pressAt(point: Offset) {
        if (done == null) {
            pendingPress = point
            read()
            return
        }
        selectWordAt(point)
    }

    /** The handle under [point], [slack] page pixels around it, when there is a selection. */
    fun handleAt(point: Offset, slack: Float): Handle? {
        val range = selection ?: return null
        val glyphs = done?.glyphs ?: return null
        val fit = fit ?: return null
        val start = fit.toView(glyphs[range.first].box)
        val end = fit.toView(glyphs[range.last].box)
        val toStart = (Offset(start.left, start.bottom) - point).getDistance()
        val toEnd = (Offset(end.right, end.bottom) - point).getDistance()
        return when {
            toStart > slack && toEnd > slack -> null
            toStart <= toEnd -> Handle.START
            else -> Handle.END
        }
    }

    /** The finger moved to [point]: drag [handle], or grow the long-pressed word when it is null. */
    fun dragTo(point: Offset, handle: Handle?) {
        val glyphs = done?.glyphs ?: return
        val fit = fit ?: return
        val current = selection ?: return
        val to = PhotoText.nearestGlyph(glyphs, fit.toImageX(point.x), fit.toImageY(point.y)) ?: return
        selection = when (handle) {
            Handle.START -> minOf(to, current.last)..current.last
            Handle.END -> current.first..maxOf(to, current.first)
            null -> PhotoText.extend(pressedWord ?: current, to)
        }
    }

    private fun selectWordAt(point: Offset) {
        val glyphs = done?.glyphs ?: return
        val fit = fit ?: return
        // A finger is wide: a few screen pixels of slack around small print.
        val slack = 12f / fit.scale
        val index = PhotoText.glyphAt(glyphs, fit.toImageX(point.x), fit.toImageY(point.y), slack) ?: return
        val word = PhotoText.wordRange(glyphs, index)
        pressedWord = word
        selection = word
    }

    private fun read() {
        if (reading is Reading.Done || job?.isActive == true) return
        reading = Reading.Busy
        job = scope.launch {
            reading = runCatching { recognize(context, image) }.getOrElse { Reading.Failed }
            pendingPress?.let { point ->
                pendingPress = null
                selectWordAt(point)
            }
        }
    }
}

/**
 * Drawn over the photo, inside its zoom: where the text is (when shown), the
 * selection, and its two handles. [zoom] keeps the handles one size on screen.
 */
@Composable
internal fun PhotoTextLayer(state: PhotoTextState, zoom: Float) {
    val done = state.reading as? PhotoTextState.Reading.Done ?: return
    val accent = IrisAccent
    Canvas(Modifier.fillMaxSize()) {
        val fit = PhotoText.fit(done.width, done.height, size.width, size.height)
        val pad = 3.dp.toPx() / zoom
        val corner = CornerRadius(4.dp.toPx() / zoom)
        fun drawBox(box: PhotoText.Box, color: Color, outline: Float = 0f) {
            val view = fit.toView(box)
            val topLeft = Offset(view.left - pad, view.top - pad)
            val boxSize = Size(view.right - view.left + 2 * pad, view.bottom - view.top + 2 * pad)
            drawRoundRect(color, topLeft, boxSize, corner)
            if (outline > 0f) drawRoundRect(accent, topLeft, boxSize, corner, style = Stroke(width = outline))
        }
        val selection = state.selection
        if (state.showing && selection == null) {
            // Where the text is, visible on light and dark photos alike.
            val outline = 2.dp.toPx() / zoom
            PhotoText.lineBoxes(done.glyphs, done.glyphs.indices).forEach { drawBox(it, accent.copy(alpha = 0.15f), outline) }
        }
        if (selection != null) {
            PhotoText.lineBoxes(done.glyphs, selection).forEach { drawBox(it, accent.copy(alpha = 0.45f)) }
            // Handles: a dot under each end of the selection, as a phone's text selection has.
            val radius = 9.dp.toPx() / zoom
            val stem = 2.dp.toPx() / zoom
            val start = fit.toView(done.glyphs[selection.first].box)
            val end = fit.toView(done.glyphs[selection.last].box)
            drawRect(accent, Offset(start.left - stem / 2, start.top), Size(stem, start.bottom - start.top))
            drawRect(accent, Offset(end.right - stem / 2, end.top), Size(stem, end.bottom - end.top))
            drawCircle(accent, radius, Offset(start.left, start.bottom + radius))
            drawCircle(accent, radius, Offset(end.right, end.bottom + radius))
        }
    }
}

/** The viewer's bottom bar while the text is in use: what is going on, and copy. */
@Composable
internal fun PhotoTextBar(state: PhotoTextState) {
    val context = LocalContext.current
    val clipboard = LocalClipboardManager.current
    val copied = stringResource(R.string.photo_text_copied)
    val accent = IrisAccent
    val done = state.reading as? PhotoTextState.Reading.Done
    val hasText = done != null && done.glyphs.isNotEmpty()
    Column(
        modifier = Modifier
            .fillMaxWidth()
            .background(Color.Black.copy(alpha = 0.75f))
            // A tap on the bar must not reach the photo and clear the selection.
            .pointerInput(Unit) { detectTapGestures { } }
            .navigationBarsPadding()
            .padding(horizontal = 16.dp, vertical = 10.dp)
    ) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            if (state.reading is PhotoTextState.Reading.Busy) {
                CircularProgressIndicator(color = accent, strokeWidth = 2.dp, modifier = Modifier.size(18.dp))
                Spacer(Modifier.width(10.dp))
            }
            Text(
                stringResource(
                    when {
                        state.reading is PhotoTextState.Reading.Busy -> R.string.photo_text_reading
                        state.reading is PhotoTextState.Reading.Failed -> R.string.photo_text_failed
                        done != null && !hasText -> R.string.photo_text_none
                        else -> R.string.photo_text_hint
                    }
                ),
                color = Color.White.copy(alpha = 0.9f),
                fontSize = 15.sp,
                textAlign = TextAlign.Start,
                modifier = Modifier.weight(1f)
            )
            IconButton(onClick = state::close, modifier = Modifier.size(48.dp)) {
                Icon(Icons.Default.Close, contentDescription = stringResource(R.string.photo_text_close), tint = Color.White)
            }
        }
        if (hasText) {
            Spacer(Modifier.height(8.dp))
            Row(horizontalArrangement = Arrangement.spacedBy(12.dp), modifier = Modifier.fillMaxWidth()) {
                OutlinedButton(onClick = state::selectAll, modifier = Modifier.weight(1f).height(50.dp)) {
                    Text(stringResource(R.string.photo_text_select_all), color = Color.White, fontSize = 16.sp)
                }
                Button(
                    onClick = {
                        clipboard.setText(AnnotatedString(state.selectedText()))
                        // Android 13 and later show their own notice for the clipboard.
                        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) {
                            Toast.makeText(context, copied, Toast.LENGTH_SHORT).show()
                        }
                    },
                    colors = ButtonDefaults.buttonColors(containerColor = accent),
                    modifier = Modifier.weight(1f).height(50.dp)
                ) {
                    Icon(Icons.Outlined.ContentCopy, contentDescription = null, modifier = Modifier.size(20.dp))
                    Spacer(Modifier.width(8.dp))
                    Text(
                        stringResource(if (state.selection == null) R.string.photo_text_copy_all else R.string.photo_text_copy_selected),
                        fontSize = 16.sp
                    )
                }
            }
        }
    }
}

/** Loads the photo through the app's Coil (so Iris's sign-in applies) and reads its text. */
private suspend fun recognize(context: Context, image: Any): PhotoTextState.Reading.Done {
    val request = ImageRequest.Builder(context)
        .data(image)
        .size(READ_SIZE)
        // The recognizer needs pixels it can read; a hardware bitmap has none.
        .allowHardware(false)
        .build()
    val result = context.imageLoader.execute(request) as? SuccessResult ?: error("image not loaded")
    val bitmap = withContext(Dispatchers.Default) {
        result.drawable.toBitmap()
    }
    val recognizer = TextRecognition.getClient(TextRecognizerOptions.DEFAULT_OPTIONS)
    try {
        val text = suspendCancellableCoroutine { continuation ->
            recognizer.process(InputImage.fromBitmap(bitmap, 0))
                .addOnSuccessListener { continuation.resume(it) }
                .addOnFailureListener { continuation.resumeWithException(it) }
        }
        val glyphs = mutableListOf<PhotoText.Glyph>()
        var word = 0
        var line = 0
        for (block in text.textBlocks) {
            for (textLine in block.lines) {
                for (element in textLine.elements) {
                    val elementBox = element.boundingBox ?: continue
                    // Characters when the recognizer gives them; else the word as one piece.
                    val symbols = element.symbols.filter { it.boundingBox != null }
                    if (symbols.isEmpty()) {
                        glyphs += PhotoText.Glyph(element.text, elementBox.toBox(), word, line)
                    } else {
                        symbols.forEach { glyphs += PhotoText.Glyph(it.text, it.boundingBox!!.toBox(), word, line) }
                    }
                    word++
                }
                line++
            }
        }
        return PhotoTextState.Reading.Done(bitmap.width, bitmap.height, glyphs)
    } finally {
        recognizer.close()
    }
}

private fun android.graphics.Rect.toBox() =
    PhotoText.Box(left.toFloat(), top.toFloat(), right.toFloat(), bottom.toFloat())
