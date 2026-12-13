package com.iris.app.ui.screens.gallery

import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.rememberModalBottomSheetState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.res.pluralStringResource
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.iris.app.R
import com.iris.app.data.model.TimelineBucket
import com.iris.app.ui.theme.IrisAccent
import com.iris.app.ui.theme.IrisSurface
import com.iris.app.ui.theme.IrisTextSoft
import java.text.NumberFormat
import java.time.YearMonth
import java.time.format.DateTimeFormatter
import java.time.format.TextStyle
import java.util.Locale

const val GALLERY_MONTHS_TAG = "gallery-months"

/** The months of one year, newest first; [year] is null for the undated items. */
internal data class TimelineYear(val year: Int?, val months: List<TimelineBucket>) {
    val count: Int get() = months.sumOf { it.count }
}

internal fun monthOf(entry: String): YearMonth? = runCatching { YearMonth.parse(entry) }.getOrNull()

internal fun timelineYears(buckets: List<TimelineBucket>): List<TimelineYear> =
    buckets.filter { it.count > 0 }
        // The server keeps one entry per month except next to 1970, where undated items split one.
        .distinctBy { it.month }
        .groupBy { monthOf(it.month)?.year }
        .map { (year, months) -> TimelineYear(year, months) }

/**
 * The library's months with how many items each has, to take the gallery
 * straight to one ([GalleryViewModel.jumpToMonth]).
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
internal fun GalleryMonthsSheet(
    timeline: GalleryTimeline,
    onLoad: () -> Unit,
    onSelect: (String) -> Unit,
    onDismiss: () -> Unit,
) {
    LaunchedEffect(Unit) { onLoad() }
    val years = remember(timeline.answer) { timelineYears(timeline.answer?.buckets.orEmpty()) }
    val locale = Locale.getDefault()
    val numbers = NumberFormat.getIntegerInstance(locale)
    ModalBottomSheet(
        onDismissRequest = onDismiss,
        sheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true),
        containerColor = IrisSurface,
    ) {
        Column(Modifier.fillMaxWidth().heightIn(max = 560.dp).padding(bottom = 12.dp)) {
            Text(
                stringResource(R.string.gallery_jump_title),
                fontSize = 20.sp,
                fontWeight = FontWeight.Bold,
                modifier = Modifier.padding(horizontal = 20.dp).padding(bottom = 8.dp).semantics { heading() },
            )
            when {
                years.isNotEmpty() -> LazyColumn(Modifier.testTag(GALLERY_MONTHS_TAG)) {
                    years.forEach { year ->
                        item(key = "year-${year.year}", contentType = "year") {
                            MonthRow(
                                label = year.year?.toString() ?: stringResource(R.string.common_unknown_date),
                                count = year.count,
                                numbers = numbers,
                                isYear = true,
                                // The undated items have no months below to choose from.
                                onClick = if (year.year == null) ({ onSelect(year.months.first().month) }) else null,
                            )
                        }
                        if (year.year == null) return@forEach
                        items(year.months, key = { it.month }, contentType = { "month" }) { entry ->
                            val name = monthOf(entry.month)!!.month.getDisplayName(TextStyle.FULL_STANDALONE, locale)
                            MonthRow(
                                label = name.replaceFirstChar { it.titlecase(locale) },
                                count = entry.count,
                                numbers = numbers,
                                isYear = false,
                                onClick = { onSelect(entry.month) },
                            )
                        }
                    }
                }
                timeline.failed -> Column(Modifier.padding(horizontal = 20.dp, vertical = 16.dp)) {
                    Text(stringResource(R.string.gallery_jump_error), color = IrisTextSoft)
                    TextButton(onClick = onLoad) { Text(stringResource(R.string.common_retry), color = IrisAccent) }
                }
                timeline.answer == null -> Box(Modifier.fillMaxWidth().padding(32.dp), contentAlignment = Alignment.Center) {
                    CircularProgressIndicator(color = IrisAccent)
                }
                else -> Text(
                    stringResource(R.string.gallery_jump_empty),
                    color = IrisTextSoft,
                    modifier = Modifier.padding(horizontal = 20.dp, vertical = 16.dp),
                )
            }
        }
    }
}

@Composable
private fun MonthRow(label: String, count: Int, numbers: NumberFormat, isYear: Boolean, onClick: (() -> Unit)?) {
    val spokenCount = pluralStringResource(R.plurals.backup_label_items, count, numbers.format(count))
    Row(
        verticalAlignment = Alignment.CenterVertically,
        modifier = Modifier
            .fillMaxWidth()
            .then(if (onClick != null) Modifier.clickable(onClick = onClick) else Modifier)
            .semantics(mergeDescendants = true) { if (isYear) heading() }
            .heightIn(min = 48.dp)
            .padding(horizontal = 20.dp),
    ) {
        Text(
            label,
            fontSize = if (isYear) 17.sp else 16.sp,
            fontWeight = if (isYear) FontWeight.SemiBold else FontWeight.Normal,
            modifier = Modifier.weight(1f),
        )
        Text(
            numbers.format(count),
            fontSize = 14.sp,
            color = IrisTextSoft,
            modifier = Modifier.semantics { contentDescription = spokenCount },
        )
    }
}

/** "junho de 2024", or that the date is unknown, for a timeline entry. */
@Composable
internal fun monthLabel(entry: String): String {
    val pattern = stringResource(R.string.gallery_month_pattern)
    return monthOf(entry)?.format(DateTimeFormatter.ofPattern(pattern, Locale.getDefault()))
        ?: stringResource(R.string.common_unknown_date)
}
