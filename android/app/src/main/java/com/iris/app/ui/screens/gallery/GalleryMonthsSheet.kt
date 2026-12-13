package com.iris.app.ui.screens.gallery

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.KeyboardArrowLeft
import androidx.compose.material.icons.automirrored.filled.KeyboardArrowRight
import androidx.compose.material.icons.filled.ArrowDropDown
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.rememberModalBottomSheetState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.res.pluralStringResource
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.iris.app.R
import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.TimelineBucket
import com.iris.app.data.model.TimelineResponse
import com.iris.app.ui.theme.IrisAccent
import com.iris.app.ui.theme.IrisBorder
import com.iris.app.ui.theme.IrisOnAccent
import com.iris.app.ui.theme.IrisSurface
import com.iris.app.ui.theme.IrisSurfaceBright
import com.iris.app.ui.theme.IrisText
import com.iris.app.ui.theme.IrisTextMuted
import com.iris.app.ui.theme.IrisTextSoft
import java.text.NumberFormat
import java.time.DayOfWeek
import java.time.Instant
import java.time.LocalDate
import java.time.Month
import java.time.YearMonth
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.time.format.TextStyle
import java.time.temporal.WeekFields
import java.util.Locale

const val GALLERY_MONTHS_TAG = "gallery-months"
const val GALLERY_CALENDAR_MONTH_BUTTON_TAG = "gallery-calendar-month-button"
const val GALLERY_CALENDAR_YEAR_BUTTON_TAG = "gallery-calendar-year-button"
const val GALLERY_CALENDAR_DECADE_BUTTON_TAG = "gallery-calendar-decade-button"

/** The months of one year, newest first; [year] is null for the undated items. */
internal data class TimelineYear(val year: Int?, val months: List<TimelineBucket>) {
    val count: Int get() = months.sumOf { it.count }
}

internal fun monthOf(entry: String): YearMonth? = runCatching { YearMonth.parse(entry) }.getOrNull()

internal fun dayOf(entry: String): LocalDate? = runCatching { LocalDate.parse(entry) }.getOrNull()

internal fun decadeOf(year: Int): Int = Math.floorDiv(year, 10) * 10

internal fun recordLocalDate(record: MediaRecord?, zone: ZoneId = ZoneId.systemDefault()): LocalDate? =
    record?.fileMtime?.takeIf { it > 0.0 }?.let { seconds ->
        Instant.ofEpochSecond(seconds.toLong()).atZone(zone).toLocalDate()
    }

internal fun timelineYears(buckets: List<TimelineBucket>): List<TimelineYear> =
    buckets.filter { it.count > 0 }
        // The server keeps one entry per month except next to 1970, where undated items split one.
        .distinctBy { it.month }
        .groupBy { monthOf(it.month)?.year }
        .map { (year, months) -> TimelineYear(year, months) }

internal enum class CalendarLevel { DAYS, MONTHS, YEARS, DECADES }

/** Aggregated day, month, year, and decade counts derived from a server [TimelineResponse]. */
internal data class CalendarIndex(
    val dayCounts: Map<LocalDate, Int>,
    val monthCounts: Map<YearMonth, Int>,
    val yearCounts: Map<Int, Int>,
    val decadeCounts: Map<Int, Int>,
    val undatedKey: String?,
    val undatedCount: Int,
) {
    val hasDayData: Boolean = dayCounts.isNotEmpty()
    val isEmpty: Boolean = monthCounts.isEmpty() && dayCounts.isEmpty() && undatedCount == 0
    val newestMonth: YearMonth? = monthCounts.keys.maxOrNull() ?: dayCounts.keys.maxOrNull()?.let(YearMonth::from)
    val oldestMonth: YearMonth? = monthCounts.keys.minOrNull() ?: dayCounts.keys.minOrNull()?.let(YearMonth::from)
    val newestYear: Int? = yearCounts.keys.maxOrNull()
    val oldestYear: Int? = yearCounts.keys.minOrNull()
    val newestDecade: Int? = decadeCounts.keys.maxOrNull()
    val oldestDecade: Int? = decadeCounts.keys.minOrNull()
    val decadesDescending: List<Int> = decadeCounts.keys.sortedDescending()

    companion object {
        fun from(response: TimelineResponse): CalendarIndex {
            val days = LinkedHashMap<LocalDate, Int>()
            for (entry in response.days) {
                if (entry.count <= 0) continue
                val parsed = dayOf(entry.day) ?: continue
                days[parsed] = (days[parsed] ?: 0) + entry.count
            }

            val months = LinkedHashMap<YearMonth, Int>()
            var undatedKey: String? = null
            var undatedCount = 0
            for (entry in response.buckets) {
                if (entry.count <= 0) continue
                val parsed = monthOf(entry.month)
                if (parsed == null) {
                    if (undatedKey == null) undatedKey = entry.month
                    undatedCount += entry.count
                } else {
                    months[parsed] = (months[parsed] ?: 0) + entry.count
                }
            }
            if (months.isEmpty() && days.isNotEmpty()) {
                for ((day, count) in days) {
                    val ym = YearMonth.from(day)
                    months[ym] = (months[ym] ?: 0) + count
                }
            }

            val years = LinkedHashMap<Int, Int>()
            for ((ym, count) in months) {
                years[ym.year] = (years[ym.year] ?: 0) + count
            }

            val decades = LinkedHashMap<Int, Int>()
            for ((year, count) in years) {
                val dec = decadeOf(year)
                decades[dec] = (decades[dec] ?: 0) + count
            }

            return CalendarIndex(
                dayCounts = days,
                monthCounts = months,
                yearCounts = years,
                decadeCounts = decades,
                undatedKey = undatedKey,
                undatedCount = undatedCount,
            )
        }
    }
}

/** Navigation state across the four calendar levels (Days -> Months -> Years -> Decades). */
internal data class CalendarState(
    val level: CalendarLevel,
    val displayMonth: YearMonth,
    val displayYear: Int,
    val displayDecade: Int,
) {
    fun openMonths(): CalendarState = copy(
        level = CalendarLevel.MONTHS,
        displayYear = displayMonth.year,
        displayDecade = decadeOf(displayMonth.year),
    )

    fun openYears(): CalendarState {
        val anchorYear = if (level == CalendarLevel.DAYS) displayMonth.year else displayYear
        return copy(
            level = CalendarLevel.YEARS,
            displayYear = anchorYear,
            displayDecade = decadeOf(anchorYear),
        )
    }

    fun openDecades(): CalendarState = copy(level = CalendarLevel.DECADES)

    fun selectDecade(decade: Int): CalendarState = copy(
        level = CalendarLevel.YEARS,
        displayDecade = decade,
    )

    fun selectYear(year: Int): CalendarState = copy(
        level = CalendarLevel.MONTHS,
        displayYear = year,
        displayDecade = decadeOf(year),
    )

    fun selectMonth(month: YearMonth): CalendarState = copy(
        level = CalendarLevel.DAYS,
        displayMonth = month,
        displayYear = month.year,
        displayDecade = decadeOf(month.year),
    )

    fun stepMonth(delta: Long): CalendarState {
        val next = displayMonth.plusMonths(delta)
        return copy(displayMonth = next, displayYear = next.year, displayDecade = decadeOf(next.year))
    }

    fun stepYear(delta: Int): CalendarState {
        val next = displayYear + delta
        return copy(displayYear = next, displayDecade = decadeOf(next))
    }

    fun stepDecade(delta: Int): CalendarState = copy(displayDecade = displayDecade + delta * 10)

    companion object {
        fun initial(index: CalendarIndex, currentDate: LocalDate?, fallback: YearMonth = YearMonth.now()): CalendarState {
            val anchorMonth = currentDate?.let(YearMonth::from) ?: index.newestMonth ?: fallback
            val level = if (index.hasDayData) CalendarLevel.DAYS else CalendarLevel.MONTHS
            return CalendarState(
                level = level,
                displayMonth = anchorMonth,
                displayYear = anchorMonth.year,
                displayDecade = decadeOf(anchorMonth.year),
            )
        }
    }
}

/** Seven weekday headers starting on the locale's first day of the week. */
internal fun orderedWeekDays(firstDayOfWeek: DayOfWeek): List<DayOfWeek> =
    List(7) { offset -> firstDayOfWeek.plus(offset.toLong()) }

/**
 * Leading blanks, all days of [month], and trailing blanks padded to whole 7-day
 * weeks so every row aligns under [orderedWeekDays].
 */
internal fun buildMonthCalendarCells(month: YearMonth, firstDayOfWeek: DayOfWeek): List<LocalDate?> {
    val firstDay = month.atDay(1)
    val leading = (firstDay.dayOfWeek.value - firstDayOfWeek.value + 7) % 7
    val totalDays = month.lengthOfMonth()
    val trailing = (7 - (leading + totalDays) % 7) % 7
    return buildList(leading + totalDays + trailing) {
        repeat(leading) { add(null) }
        for (day in 1..totalDays) add(month.atDay(day))
        repeat(trailing) { add(null) }
    }
}

/**
 * Hierarchical calendar picker to jump directly to a day (or month/undated bucket)
 * in the gallery ([GalleryViewModel.jumpToMonth]).
 *
 * Opens on the year and month currently visible in the gallery:
 * Days -> tap month -> Months -> tap year -> Years -> tap decade -> Decades.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
internal fun GalleryMonthsSheet(
    timeline: GalleryTimeline,
    onLoad: () -> Unit,
    onSelect: (String) -> Unit,
    onDismiss: () -> Unit,
    currentDate: LocalDate? = null,
) {
    LaunchedEffect(Unit) { onLoad() }
    val index = remember(timeline.answer) { timeline.answer?.let(CalendarIndex::from) }
    val locale = Locale.getDefault()
    val numbers = remember(locale) { NumberFormat.getIntegerInstance(locale) }
    val firstDayOfWeek = remember(locale) { WeekFields.of(locale).firstDayOfWeek }

    var state by remember { mutableStateOf<CalendarState?>(null) }
    LaunchedEffect(index != null) {
        if (index != null && state == null) {
            state = CalendarState.initial(index, currentDate)
        }
    }

    ModalBottomSheet(
        onDismissRequest = onDismiss,
        sheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true),
        containerColor = IrisSurface,
    ) {
        Column(
            modifier = Modifier
                .fillMaxWidth()
                .heightIn(max = 580.dp)
                .padding(bottom = 16.dp),
        ) {
            Text(
                stringResource(R.string.gallery_jump_title),
                fontSize = 20.sp,
                fontWeight = FontWeight.Bold,
                modifier = Modifier
                    .padding(horizontal = 20.dp)
                    .padding(bottom = 12.dp)
                    .semantics { heading() },
            )
            when {
                index != null && !index.isEmpty -> {
                    val activeState = state ?: CalendarState.initial(index, currentDate)
                    Column(
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(horizontal = 16.dp)
                            .testTag(GALLERY_MONTHS_TAG),
                    ) {
                        if (index.monthCounts.isEmpty()) {
                            // Library only contains undated items.
                            index.undatedKey?.let { key ->
                                UndatedFooterButton(
                                    count = index.undatedCount,
                                    numbers = numbers,
                                    onClick = { onSelect(key) },
                                )
                            }
                        } else {
                            when (activeState.level) {
                                CalendarLevel.DAYS -> DaysView(
                                    index = index,
                                    state = activeState,
                                    currentDate = currentDate,
                                    locale = locale,
                                    firstDayOfWeek = firstDayOfWeek,
                                    numbers = numbers,
                                    onStateChange = { state = it },
                                    onSelectDay = { date -> onSelect(date.toString()) },
                                )
                                CalendarLevel.MONTHS -> MonthsView(
                                    index = index,
                                    state = activeState,
                                    currentDate = currentDate,
                                    locale = locale,
                                    numbers = numbers,
                                    onStateChange = { state = it },
                                    onSelectMonthDirect = { ym -> onSelect(ym.toString()) },
                                )
                                CalendarLevel.YEARS -> YearsView(
                                    index = index,
                                    state = activeState,
                                    currentDate = currentDate,
                                    numbers = numbers,
                                    onStateChange = { state = it },
                                )
                                CalendarLevel.DECADES -> DecadesView(
                                    index = index,
                                    currentDate = currentDate,
                                    numbers = numbers,
                                    onSelectDecade = { decade -> state = activeState.selectDecade(decade) },
                                )
                            }
                            if (index.undatedCount > 0 && index.undatedKey != null) {
                                Spacer(Modifier.height(8.dp))
                                UndatedFooterButton(
                                    count = index.undatedCount,
                                    numbers = numbers,
                                    onClick = { onSelect(index.undatedKey) },
                                )
                            }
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
private fun DaysView(
    index: CalendarIndex,
    state: CalendarState,
    currentDate: LocalDate?,
    locale: Locale,
    firstDayOfWeek: DayOfWeek,
    numbers: NumberFormat,
    onStateChange: (CalendarState) -> Unit,
    onSelectDay: (LocalDate) -> Unit,
) {
    val month = state.displayMonth
    val canPrev = index.oldestMonth == null || month > index.oldestMonth
    val canNext = index.newestMonth == null || month < index.newestMonth
    val monthName = remember(month, locale) {
        month.month.getDisplayName(TextStyle.FULL_STANDALONE, locale)
            .replaceFirstChar { it.titlecase(locale) }
    }
    val weekDays = remember(firstDayOfWeek) { orderedWeekDays(firstDayOfWeek) }
    val cells = remember(month, firstDayOfWeek) { buildMonthCalendarCells(month, firstDayOfWeek) }
    val dayFormatter = remember(locale) {
        DateTimeFormatter.ofPattern("d MMMM yyyy", locale)
    }

    CalendarNavHeader(
        canPrev = canPrev,
        canNext = canNext,
        prevDescription = stringResource(R.string.gallery_calendar_previous_month),
        nextDescription = stringResource(R.string.gallery_calendar_next_month),
        onPrev = { onStateChange(state.stepMonth(-1)) },
        onNext = { onStateChange(state.stepMonth(1)) },
    ) {
        Row(horizontalArrangement = Arrangement.spacedBy(6.dp), verticalAlignment = Alignment.CenterVertically) {
            HeaderSelectorPill(
                text = monthName,
                description = stringResource(R.string.gallery_calendar_choose_month),
                tag = GALLERY_CALENDAR_MONTH_BUTTON_TAG,
                onClick = { onStateChange(state.openMonths()) },
            )
            HeaderSelectorPill(
                text = month.year.toString(),
                description = stringResource(R.string.gallery_calendar_choose_year),
                tag = GALLERY_CALENDAR_YEAR_BUTTON_TAG,
                onClick = { onStateChange(state.openYears()) },
            )
        }
    }

    Spacer(Modifier.height(10.dp))

    // Weekday initials row
    Row(Modifier.fillMaxWidth()) {
        for (dow in weekDays) {
            val label = dow.getDisplayName(TextStyle.NARROW_STANDALONE, locale).uppercase(locale)
            Text(
                text = label,
                fontSize = 12.sp,
                fontWeight = FontWeight.Medium,
                color = IrisTextMuted,
                textAlign = TextAlign.Center,
                modifier = Modifier.weight(1f),
            )
        }
    }

    Spacer(Modifier.height(6.dp))

    // Day cells (up to 6 rows of 7)
    val rows = remember(cells) { cells.chunked(7) }
    Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
        for (week in rows) {
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(2.dp)) {
                for (date in week) {
                    if (date == null) {
                        Spacer(Modifier.weight(1f).height(44.dp))
                    } else {
                        val count = index.dayCounts[date] ?: 0
                        val hasMedia = count > 0
                        val isCurrent = date == currentDate
                        val spokenCount = if (hasMedia) {
                            pluralStringResource(R.plurals.backup_label_items, count, numbers.format(count))
                        } else {
                            ""
                        }
                        val spokenDate = date.format(dayFormatter)
                        val containerColor = when {
                            isCurrent && hasMedia -> IrisAccent
                            hasMedia -> IrisAccent.copy(alpha = 0.16f)
                            else -> androidx.compose.ui.graphics.Color.Transparent
                        }
                        val textColor = when {
                            isCurrent && hasMedia -> IrisOnAccent
                            hasMedia -> IrisText
                            isCurrent -> IrisTextSoft
                            else -> IrisTextMuted.copy(alpha = 0.45f)
                        }
                        Box(
                            contentAlignment = Alignment.Center,
                            modifier = Modifier
                                .weight(1f)
                                .height(44.dp)
                                .clip(RoundedCornerShape(12.dp))
                                .background(containerColor)
                                .then(
                                    if (isCurrent && !hasMedia) {
                                        Modifier.border(1.5.dp, IrisAccent, RoundedCornerShape(12.dp))
                                    } else {
                                        Modifier
                                    }
                                )
                                .then(
                                    if (hasMedia) Modifier.clickable { onSelectDay(date) } else Modifier
                                )
                                .testTag("calendar-day-$date")
                                .semantics(mergeDescendants = true) {
                                    contentDescription = if (spokenCount.isNotEmpty()) "$spokenDate, $spokenCount" else spokenDate
                                },
                        ) {
                            Column(horizontalAlignment = Alignment.CenterHorizontally) {
                                Text(
                                    text = date.dayOfMonth.toString(),
                                    fontSize = 14.sp,
                                    fontWeight = if (hasMedia || isCurrent) FontWeight.SemiBold else FontWeight.Normal,
                                    color = textColor,
                                )
                                if (hasMedia && !isCurrent) {
                                    Box(
                                        modifier = Modifier
                                            .padding(top = 2.dp)
                                            .size(4.dp)
                                            .clip(CircleShape)
                                            .background(IrisAccent),
                                    )
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    Spacer(Modifier.height(10.dp))

    val monthCount = index.monthCounts[month] ?: 0
    val monthSummary = if (monthCount > 0) {
        pluralStringResource(R.plurals.backup_label_items, monthCount, numbers.format(monthCount))
    } else {
        stringResource(R.string.gallery_calendar_no_items_month)
    }
    Text(
        text = monthSummary,
        fontSize = 13.sp,
        color = IrisTextSoft,
        modifier = Modifier.padding(horizontal = 4.dp),
    )
}

@Composable
private fun MonthsView(
    index: CalendarIndex,
    state: CalendarState,
    currentDate: LocalDate?,
    locale: Locale,
    numbers: NumberFormat,
    onStateChange: (CalendarState) -> Unit,
    onSelectMonthDirect: (YearMonth) -> Unit,
) {
    val year = state.displayYear
    val canPrev = index.oldestYear == null || year > index.oldestYear
    val canNext = index.newestYear == null || year < index.newestYear

    CalendarNavHeader(
        canPrev = canPrev,
        canNext = canNext,
        prevDescription = stringResource(R.string.gallery_calendar_previous_year),
        nextDescription = stringResource(R.string.gallery_calendar_next_year),
        onPrev = { onStateChange(state.stepYear(-1)) },
        onNext = { onStateChange(state.stepYear(1)) },
    ) {
        HeaderSelectorPill(
            text = year.toString(),
            description = stringResource(R.string.gallery_calendar_choose_year),
            tag = GALLERY_CALENDAR_YEAR_BUTTON_TAG,
            onClick = { onStateChange(state.openYears()) },
        )
    }

    Spacer(Modifier.height(12.dp))

    val rows = remember { Month.entries.chunked(3) }
    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
        for (row in rows) {
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                for (m in row) {
                    val ym = YearMonth.of(year, m)
                    val count = index.monthCounts[ym] ?: 0
                    val hasMedia = count > 0
                    val isCurrent = currentDate != null && YearMonth.from(currentDate) == ym
                    val shortName = m.getDisplayName(TextStyle.SHORT_STANDALONE, locale)
                        .trimEnd('.')
                        .replaceFirstChar { it.titlecase(locale) }
                    val fullName = m.getDisplayName(TextStyle.FULL_STANDALONE, locale)
                        .replaceFirstChar { it.titlecase(locale) }
                    val spokenCount = if (hasMedia) {
                        pluralStringResource(R.plurals.backup_label_items, count, numbers.format(count))
                    } else {
                        ""
                    }

                    CalendarGridTile(
                        title = shortName,
                        subtitle = if (hasMedia) numbers.format(count) else "—",
                        enabled = hasMedia,
                        highlighted = isCurrent,
                        description = if (spokenCount.isNotEmpty()) "$fullName $year, $spokenCount" else "$fullName $year",
                        modifier = Modifier
                            .weight(1f)
                            .height(60.dp)
                            .testTag("calendar-month-$ym"),
                        onClick = {
                            if (index.hasDayData) onStateChange(state.selectMonth(ym))
                            else onSelectMonthDirect(ym)
                        },
                    )
                }
            }
        }
    }
}

@Composable
private fun YearsView(
    index: CalendarIndex,
    state: CalendarState,
    currentDate: LocalDate?,
    numbers: NumberFormat,
    onStateChange: (CalendarState) -> Unit,
) {
    val decade = state.displayDecade
    val canPrev = index.oldestDecade == null || decade > index.oldestDecade
    val canNext = index.newestDecade == null || decade < index.newestDecade

    CalendarNavHeader(
        canPrev = canPrev,
        canNext = canNext,
        prevDescription = stringResource(R.string.gallery_calendar_previous_decade),
        nextDescription = stringResource(R.string.gallery_calendar_next_decade),
        onPrev = { onStateChange(state.stepDecade(-1)) },
        onNext = { onStateChange(state.stepDecade(1)) },
    ) {
        HeaderSelectorPill(
            text = "$decade – ${decade + 9}",
            description = stringResource(R.string.gallery_calendar_choose_decade),
            tag = GALLERY_CALENDAR_DECADE_BUTTON_TAG,
            onClick = { onStateChange(state.openDecades()) },
        )
    }

    Spacer(Modifier.height(12.dp))

    val rows = remember(decade) { (decade..(decade + 9)).toList().chunked(2) }
    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
        for (row in rows) {
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                for (year in row) {
                    val count = index.yearCounts[year] ?: 0
                    val hasMedia = count > 0
                    val isCurrent = currentDate?.year == year
                    val spokenCount = if (hasMedia) {
                        pluralStringResource(R.plurals.backup_label_items, count, numbers.format(count))
                    } else {
                        ""
                    }
                    CalendarGridTile(
                        title = year.toString(),
                        subtitle = if (hasMedia) numbers.format(count) else "—",
                        enabled = hasMedia,
                        highlighted = isCurrent,
                        description = if (spokenCount.isNotEmpty()) "$year, $spokenCount" else year.toString(),
                        modifier = Modifier
                            .weight(1f)
                            .height(56.dp)
                            .testTag("calendar-year-$year"),
                        onClick = { onStateChange(state.selectYear(year)) },
                    )
                }
            }
        }
    }
}

@Composable
private fun DecadesView(
    index: CalendarIndex,
    currentDate: LocalDate?,
    numbers: NumberFormat,
    onSelectDecade: (Int) -> Unit,
) {
    Box(
        modifier = Modifier
            .fillMaxWidth()
            .heightIn(min = 44.dp),
        contentAlignment = Alignment.Center,
    ) {
        Text(
            text = stringResource(R.string.gallery_calendar_decades),
            fontSize = 16.sp,
            fontWeight = FontWeight.SemiBold,
            color = IrisText,
            modifier = Modifier.semantics { heading() },
        )
    }

    Spacer(Modifier.height(12.dp))

    val currentDecade = currentDate?.year?.let(::decadeOf)
    val rows = remember(index.decadesDescending) { index.decadesDescending.chunked(2) }
    LazyColumn(
        modifier = Modifier.heightIn(max = 360.dp),
        verticalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        items(rows, key = { it.first() }) { row ->
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                for (decade in row) {
                    val count = index.decadeCounts[decade] ?: 0
                    val label = "$decade – ${decade + 9}"
                    val spokenCount = pluralStringResource(R.plurals.backup_label_items, count, numbers.format(count))
                    CalendarGridTile(
                        title = label,
                        subtitle = numbers.format(count),
                        enabled = count > 0,
                        highlighted = decade == currentDecade,
                        description = "$label, $spokenCount",
                        modifier = Modifier
                            .weight(1f)
                            .height(60.dp)
                            .testTag("calendar-decade-$decade"),
                        onClick = { onSelectDecade(decade) },
                    )
                }
                if (row.size == 1) {
                    Spacer(Modifier.weight(1f))
                }
            }
        }
    }
}

@Composable
private fun CalendarNavHeader(
    canPrev: Boolean,
    canNext: Boolean,
    prevDescription: String,
    nextDescription: String,
    onPrev: () -> Unit,
    onNext: () -> Unit,
    center: @Composable () -> Unit,
) {
    Row(
        modifier = Modifier.fillMaxWidth(),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.SpaceBetween,
    ) {
        IconButton(onClick = onPrev, enabled = canPrev) {
            Icon(
                Icons.AutoMirrored.Filled.KeyboardArrowLeft,
                contentDescription = prevDescription,
                tint = if (canPrev) IrisText else IrisTextMuted.copy(alpha = 0.35f),
            )
        }
        Box(contentAlignment = Alignment.Center, modifier = Modifier.weight(1f)) {
            center()
        }
        IconButton(onClick = onNext, enabled = canNext) {
            Icon(
                Icons.AutoMirrored.Filled.KeyboardArrowRight,
                contentDescription = nextDescription,
                tint = if (canNext) IrisText else IrisTextMuted.copy(alpha = 0.35f),
            )
        }
    }
}

@Composable
private fun HeaderSelectorPill(
    text: String,
    description: String,
    tag: String,
    onClick: () -> Unit,
) {
    Surface(
        onClick = onClick,
        shape = RoundedCornerShape(12.dp),
        color = IrisSurfaceBright,
        border = BorderStroke(1.dp, IrisBorder),
        modifier = Modifier
            .testTag(tag)
            .semantics(mergeDescendants = true) { contentDescription = "$text, $description" },
    ) {
        Row(
            verticalAlignment = Alignment.CenterVertically,
            modifier = Modifier.padding(start = 12.dp, end = 6.dp, top = 7.dp, bottom = 7.dp),
        ) {
            Text(
                text = text,
                fontSize = 15.sp,
                fontWeight = FontWeight.SemiBold,
                color = IrisText,
            )
            Spacer(Modifier.width(2.dp))
            Icon(
                Icons.Default.ArrowDropDown,
                contentDescription = null,
                tint = IrisTextSoft,
                modifier = Modifier.size(18.dp),
            )
        }
    }
}

@Composable
private fun CalendarGridTile(
    title: String,
    subtitle: String,
    enabled: Boolean,
    highlighted: Boolean,
    description: String,
    modifier: Modifier = Modifier,
    onClick: () -> Unit,
) {
    val background = when {
        highlighted && enabled -> IrisAccent.copy(alpha = 0.18f)
        enabled -> IrisSurfaceBright
        else -> IrisSurface
    }
    val border = when {
        highlighted -> BorderStroke(1.5.dp, IrisAccent)
        enabled -> BorderStroke(1.dp, IrisBorder)
        else -> BorderStroke(1.dp, IrisBorder.copy(alpha = 0.4f))
    }
    Surface(
        onClick = onClick,
        enabled = enabled,
        shape = RoundedCornerShape(14.dp),
        color = background,
        border = border,
        modifier = modifier.semantics(mergeDescendants = true) { contentDescription = description },
    ) {
        Column(
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.Center,
            modifier = Modifier.padding(horizontal = 8.dp, vertical = 6.dp),
        ) {
            Text(
                text = title,
                fontSize = 15.sp,
                fontWeight = if (enabled) FontWeight.SemiBold else FontWeight.Normal,
                color = if (enabled) IrisText else IrisTextMuted.copy(alpha = 0.5f),
                maxLines = 1,
            )
            Text(
                text = subtitle,
                fontSize = 12.sp,
                color = if (enabled) IrisTextSoft else IrisTextMuted.copy(alpha = 0.4f),
                maxLines = 1,
            )
        }
    }
}

@Composable
private fun UndatedFooterButton(
    count: Int,
    numbers: NumberFormat,
    onClick: () -> Unit,
) {
    Row(
        modifier = Modifier.fillMaxWidth(),
        horizontalArrangement = Arrangement.End,
    ) {
        TextButton(onClick = onClick) {
            Text(
                text = stringResource(R.string.gallery_calendar_undated, numbers.format(count)),
                color = IrisAccent,
                fontSize = 13.sp,
            )
        }
    }
}

/** "15 de junho de 2024", "junho de 2024", or unknown date, for a timeline jump target. */
@Composable
internal fun monthLabel(entry: String): String {
    val locale = Locale.getDefault()
    val day = dayOf(entry)
    if (day != null) {
        val pattern = stringResource(R.string.gallery_date_other_year_pattern)
        return day.format(DateTimeFormatter.ofPattern(pattern, locale))
    }
    val pattern = stringResource(R.string.gallery_month_pattern)
    return monthOf(entry)?.format(DateTimeFormatter.ofPattern(pattern, locale))
        ?: stringResource(R.string.common_unknown_date)
}
