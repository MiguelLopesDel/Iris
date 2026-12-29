package com.iris.app.ui.screens.gallery

import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.painter.BitmapPainter
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import coil.compose.AsyncImage
import com.iris.app.IrisApplication
import com.iris.app.R
import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.OnThisDayYear
import com.iris.app.ui.components.decodeThumbHash
import com.iris.app.ui.text.appPlural
import com.iris.app.ui.text.countPluralResource
import java.time.LocalDate
import java.time.format.DateTimeFormatter
import java.time.format.FormatStyle

/** "1 year ago", "3 years ago": how long ago, said the way a person would. */
fun yearsAgoLabel(yearsAgo: Int): String =
    appPlural(R.plurals.on_this_day_years_ago, yearsAgo, yearsAgo)

/** How many photos a card shows: a large one and two beside it. */
private const val COVERS = 3

/** The photos on a year's card: the server's choice, or the day's first on an older server. */
internal fun memoryCovers(year: OnThisDayYear): List<MediaRecord> =
    year.covers.ifEmpty { year.records }.take(COVERS)

/**
 * The days of [year] that are remembered on [today]: the same date, and on
 * 28 February of a year without a leap day also the 29th, as the server
 * counts them (core/features/memories.py).
 */
internal fun memoryDays(today: LocalDate, year: Int): ClosedRange<LocalDate> {
    val day = today.withYear(year)
    val leapDayToo = today.monthValue == 2 && today.dayOfMonth == 28 && !today.isLeapYear && day.isLeapYear
    return day..(if (leapDayToo) day.plusDays(1) else day)
}

/** "29 de dezembro de 2023", the title of a day's photos; [isoDay] itself when it is not a date. */
internal fun dayTitle(isoDay: String): String =
    runCatching { LocalDate.parse(isoDay).format(DateTimeFormatter.ofLocalizedDate(FormatStyle.LONG)) }
        .getOrDefault(isoDay)

/**
 * One row of cards, one per earlier year with photos from today's date. Each
 * shows a few of that day's photos, with the text below them: over the
 * picture it was unreadable on a screenshot. A card opens the whole day.
 */
@Composable
fun OnThisDaySection(
    years: List<OnThisDayYear>,
    modifier: Modifier = Modifier,
    imageOf: (MediaRecord) -> Any? = thumbnails(),
    onYearClick: (OnThisDayYear) -> Unit,
) {
    Column(modifier = modifier.fillMaxWidth().padding(bottom = 12.dp)) {
        Text(
            text = stringResource(R.string.on_this_day_title),
            style = MaterialTheme.typography.titleMedium,
            fontWeight = FontWeight.SemiBold,
            modifier = Modifier.padding(horizontal = 4.dp, vertical = 8.dp),
        )
        LazyRow(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
            items(years, key = { "memory-${it.year}" }) { year -> MemoryCard(year, imageOf) { onYearClick(year) } }
        }
    }
}

/** An item's picture: the phone's copy, or the server's thumbnail. */
@Composable
private fun thumbnails(): (MediaRecord) -> Any? {
    val apiClient = (LocalContext.current.applicationContext as IrisApplication).apiClient
    return { record -> record.localCopyUri ?: apiClient.resolveThumbnailUrl(record.thumbnailUrl) }
}

@Composable
private fun MemoryCard(year: OnThisDayYear, imageOf: (MediaRecord) -> Any?, onClick: () -> Unit) {
    Column(
        modifier = Modifier
            .width(232.dp)
            .clip(RoundedCornerShape(20.dp))
            .clickable(role = Role.Button, onClick = onClick),
    ) {
        CoverMosaic(
            memoryCovers(year),
            imageOf,
            Modifier.fillMaxWidth().height(156.dp).clip(RoundedCornerShape(20.dp)),
        )
        Column(modifier = Modifier.padding(horizontal = 6.dp, vertical = 8.dp)) {
            Text(
                yearsAgoLabel(year.yearsAgo),
                style = MaterialTheme.typography.titleSmall,
                fontWeight = FontWeight.SemiBold,
                color = MaterialTheme.colorScheme.onSurface,
            )
            Text(
                "${year.year} · ${countPluralResource(R.plurals.common_media_count, year.total, year.total)}",
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
            )
        }
    }
}

/** One photo whole, two side by side, or a large one with two stacked beside it. */
@Composable
private fun CoverMosaic(covers: List<MediaRecord>, imageOf: (MediaRecord) -> Any?, modifier: Modifier) {
    Row(modifier, horizontalArrangement = Arrangement.spacedBy(3.dp)) {
        covers.firstOrNull()?.let {
            Cover(it, imageOf, Modifier.weight(if (covers.size > 2) 2f else 1f).fillMaxHeight())
        }
        if (covers.size > 1) {
            Column(Modifier.weight(1f).fillMaxHeight(), verticalArrangement = Arrangement.spacedBy(3.dp)) {
                covers.drop(1).forEach { Cover(it, imageOf, Modifier.weight(1f).fillMaxWidth()) }
            }
        }
    }
}

@Composable
private fun Cover(record: MediaRecord, imageOf: (MediaRecord) -> Any?, modifier: Modifier) {
    val preview = remember(record.thumbHash) { decodeThumbHash(record.thumbHash)?.let(::BitmapPainter) }
    Surface(color = MaterialTheme.colorScheme.surfaceVariant, modifier = modifier) {
        AsyncImage(
            model = imageOf(record),
            contentDescription = null, // the card's text says what it opens
            placeholder = preview,
            contentScale = ContentScale.Crop,
            modifier = Modifier.fillMaxSize(),
        )
    }
}
