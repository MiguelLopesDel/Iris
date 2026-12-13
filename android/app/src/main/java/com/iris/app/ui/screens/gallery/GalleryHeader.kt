package com.iris.app.ui.screens.gallery

import androidx.annotation.PluralsRes
import androidx.annotation.StringRes
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.CalendarMonth
import androidx.compose.material3.FilterChip
import androidx.compose.material3.FilterChipDefaults
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.res.pluralStringResource
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.iris.app.R
import com.iris.app.ui.theme.IrisAccent
import com.iris.app.ui.theme.IrisOnAccent
import com.iris.app.ui.theme.IrisTextSoft
import java.text.NumberFormat
import java.util.Locale

const val GALLERY_TYPE_CHIPS_TAG = "gallery-type-chips"

/** A chip of the gallery: the server's ``media_type`` value and its label. */
enum class GalleryMediaType(val value: String, @StringRes val label: Int) {
    ALL("all", R.string.gallery_type_all),
    PHOTOS("image", R.string.gallery_type_photos),
    VIDEOS("video", R.string.gallery_type_videos),
    AUDIO("audio", R.string.gallery_type_audio),
}

/** One part of the header's count line ("488 vídeos"). */
data class GalleryCount(@PluralsRes val plural: Int, val count: Int)

/**
 * What the header counts: each kind the library has, photos first. Kinds with
 * none are left out ("12 fotos" rather than "12 fotos · 0 vídeos · 0 áudios").
 * Empty when the server has not said, so the header falls back to a total.
 */
fun galleryCounts(typeCounts: Map<String, Int>): List<GalleryCount> = listOf(
    GalleryCount(R.plurals.gallery_count_photos, typeCounts["image"] ?: 0),
    GalleryCount(R.plurals.gallery_count_videos, typeCounts["video"] ?: 0),
    GalleryCount(R.plurals.gallery_count_audio, typeCounts["audio"] ?: 0),
).filter { it.count > 0 }

/** "Galeria" and, below it, "17.258 fotos · 488 vídeos · 156 áudios". */
@Composable
fun GalleryTitle(typeCounts: Map<String, Int>, totalItems: Int) {
    val format = NumberFormat.getIntegerInstance(Locale.getDefault())
    val counts = galleryCounts(typeCounts)
    val line = if (counts.isNotEmpty()) {
        counts.map { pluralStringResource(it.plural, it.count, format.format(it.count)) }.joinToString(" · ")
    } else if (totalItems > 0) {
        pluralStringResource(R.plurals.backup_label_items, totalItems, format.format(totalItems))
    } else {
        null
    }
    Column {
        Text(text = stringResource(R.string.gallery_title), fontSize = 24.sp, fontWeight = FontWeight.Bold)
        if (line != null) {
            Text(text = line, fontSize = 12.sp, color = IrisTextSoft, maxLines = 1)
        }
    }
}

/**
 * Tudo · Fotos · Vídeos · Áudios: which kind of media the grid shows, and at
 * the end of the row the way to a month ([GalleryMonthsSheet]); null hides it.
 */
@Composable
fun GalleryTypeChips(
    selected: String,
    onSelect: (String) -> Unit,
    modifier: Modifier = Modifier,
    onJumpToMonth: (() -> Unit)? = null,
) {
    Row(modifier = modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
        Row(
            modifier = Modifier
                .weight(1f)
                .testTag(GALLERY_TYPE_CHIPS_TAG)
                .horizontalScroll(rememberScrollState())
                .padding(horizontal = 12.dp, vertical = 4.dp),
            horizontalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            GalleryMediaType.entries.forEach { type ->
                FilterChip(
                    selected = selected == type.value,
                    onClick = { onSelect(type.value) },
                    label = { Text(stringResource(type.label)) },
                    colors = FilterChipDefaults.filterChipColors(
                        selectedContainerColor = IrisAccent,
                        selectedLabelColor = IrisOnAccent,
                    ),
                )
            }
        }
        if (onJumpToMonth != null) {
            IconButton(onClick = onJumpToMonth, modifier = Modifier.padding(end = 4.dp)) {
                Icon(
                    Icons.Outlined.CalendarMonth,
                    contentDescription = stringResource(R.string.gallery_jump_title),
                    tint = IrisTextSoft,
                )
            }
        }
    }
}
