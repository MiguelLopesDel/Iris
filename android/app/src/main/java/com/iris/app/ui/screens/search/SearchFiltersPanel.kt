package com.iris.app.ui.screens.search

import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.CalendarMonth
import androidx.compose.material.icons.outlined.Close
import androidx.compose.material.icons.outlined.FilterList
import androidx.compose.material.icons.outlined.Person
import androidx.compose.material.icons.outlined.PhotoAlbum
import androidx.compose.material.icons.outlined.Place
import androidx.compose.material3.Badge
import androidx.compose.material3.BadgedBox
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.DatePickerDialog
import androidx.compose.material3.DateRangePicker
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilterChip
import androidx.compose.material3.FilterChipDefaults
import androidx.compose.material3.Icon
import androidx.compose.material3.InputChip
import androidx.compose.material3.InputChipDefaults
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.rememberDateRangePickerState
import androidx.compose.material3.rememberModalBottomSheetState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import coil.compose.AsyncImage
import com.iris.app.IrisApplication
import com.iris.app.R
import com.iris.app.data.model.IrisCollection
import com.iris.app.data.model.Person
import com.iris.app.data.model.SearchFacets
import com.iris.app.data.model.SearchFilters
import com.iris.app.ui.screens.collections.SmartAlbumKind
import com.iris.app.ui.theme.IrisAccent
import com.iris.app.ui.theme.IrisOnAccent
import com.iris.app.ui.theme.IrisSurface
import com.iris.app.ui.theme.IrisSurfaceBright
import com.iris.app.ui.theme.IrisTextMuted
import com.iris.app.ui.theme.IrisTextSoft
import com.iris.app.ui.theme.IrisViolet
import java.time.Instant
import java.time.LocalDate
import java.time.ZoneOffset
import java.time.format.DateTimeFormatter
import java.time.format.FormatStyle

const val SEARCH_FILTERS_BUTTON_TAG = "search-filters-button"
const val SEARCH_FILTERS_SHEET_TAG = "search-filters-sheet"
private const val PLACES_SHOWN = 6

/** How a period reads on its chip. */
sealed interface PeriodLabel {
    data object ThisMonth : PeriodLabel
    data object ThisYear : PeriodLabel
    data class Year(val year: Int) : PeriodLabel
    data class Range(val from: LocalDate, val to: LocalDate) : PeriodLabel
    data class Since(val from: LocalDate) : PeriodLabel
    data class Until(val to: LocalDate) : PeriodLabel
}

/** "Este mês", "2024", "01/02/2024 – 10/03/2024"...: the shortest true name of a period. */
fun periodLabel(from: LocalDate?, to: LocalDate?, today: LocalDate): PeriodLabel? = when {
    from == null && to == null -> null
    from == null -> PeriodLabel.Until(to!!)
    to == null -> PeriodLabel.Since(from)
    from == today.withDayOfMonth(1) && to == today -> PeriodLabel.ThisMonth
    from == today.withDayOfYear(1) && to == today -> PeriodLabel.ThisYear
    from.dayOfYear == 1 && to == from.withMonth(12).withDayOfMonth(31) -> PeriodLabel.Year(from.year)
    else -> PeriodLabel.Range(from, to)
}

@Composable
private fun periodText(label: PeriodLabel): String {
    val format = DateTimeFormatter.ofLocalizedDate(FormatStyle.SHORT)
    return when (label) {
        PeriodLabel.ThisMonth -> stringResource(R.string.search_period_this_month)
        PeriodLabel.ThisYear -> stringResource(R.string.search_period_this_year)
        is PeriodLabel.Year -> label.year.toString()
        is PeriodLabel.Range -> "${label.from.format(format)} – ${label.to.format(format)}"
        is PeriodLabel.Since -> stringResource(R.string.search_period_since, label.from.format(format))
        is PeriodLabel.Until -> stringResource(R.string.search_period_until, label.to.format(format))
    }
}

@Composable
private fun sourceName(key: String): String =
    SmartAlbumKind.of(key)?.let { stringResource(it.label) } ?: key

/** "Filtros" with how many are on. */
@Composable
fun SearchFiltersButton(activeCount: Int, onClick: () -> Unit) {
    FilterChip(
        selected = activeCount > 0,
        onClick = onClick,
        modifier = Modifier.testTag(SEARCH_FILTERS_BUTTON_TAG),
        leadingIcon = { Icon(Icons.Outlined.FilterList, contentDescription = null, modifier = Modifier.size(18.dp)) },
        label = {
            BadgedBox(badge = { if (activeCount > 0) Badge { Text(activeCount.toString()) } }) {
                Text(stringResource(R.string.search_filters), modifier = Modifier.padding(end = if (activeCount > 0) 10.dp else 0.dp))
            }
        },
        colors = FilterChipDefaults.filterChipColors(
            selectedContainerColor = IrisSurfaceBright,
            selectedLabelColor = IrisAccent,
            selectedLeadingIconColor = IrisAccent,
        ),
    )
}

/** The filters that are on, each removable with its ✕. */
@Composable
fun ActiveFilterChips(filters: SearchFilters, onChange: (SearchFilters) -> Unit, modifier: Modifier = Modifier) {
    if (filters.isEmpty) return
    val today = LocalDate.now()
    Row(
        modifier = modifier
            .fillMaxWidth()
            .horizontalScroll(rememberScrollState())
            .padding(horizontal = 12.dp),
        horizontalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        periodLabel(filters.dateFrom, filters.dateTo, today)?.let { label ->
            RemovableChip(Icons.Outlined.CalendarMonth, periodText(label)) {
                onChange(filters.copy(dateFrom = null, dateTo = null))
            }
        }
        filters.location?.let { place ->
            RemovableChip(Icons.Outlined.Place, place) { onChange(filters.copy(location = null)) }
        }
        filters.source?.let { key ->
            val kind = SmartAlbumKind.of(key)
            RemovableChip(kind?.icon ?: Icons.Outlined.FilterList, sourceName(key)) { onChange(filters.copy(source = null)) }
        }
        filters.personId?.let {
            RemovableChip(Icons.Outlined.Person, filters.personName) {
                onChange(filters.copy(personId = null, personName = ""))
            }
        }
        filters.collectionId?.let {
            RemovableChip(Icons.Outlined.PhotoAlbum, filters.collectionName) {
                onChange(filters.copy(collectionId = null, collectionName = ""))
            }
        }
    }
}

@Composable
private fun RemovableChip(icon: androidx.compose.ui.graphics.vector.ImageVector, text: String, onRemove: () -> Unit) {
    InputChip(
        selected = true,
        onClick = onRemove,
        label = { Text(text, maxLines = 1, overflow = TextOverflow.Ellipsis) },
        leadingIcon = { Icon(icon, contentDescription = null, modifier = Modifier.size(16.dp)) },
        trailingIcon = {
            Icon(Icons.Outlined.Close, contentDescription = stringResource(R.string.common_clear), modifier = Modifier.size(16.dp))
        },
        colors = InputChipDefaults.inputChipColors(
            selectedContainerColor = IrisViolet.copy(alpha = 0.18f),
            selectedLabelColor = IrisTextSoft,
            selectedLeadingIconColor = IrisViolet,
            selectedTrailingIconColor = IrisTextSoft,
        ),
    )
}

/**
 * The filter panel, from the bottom. It edits a copy: nothing changes until
 * "Ver resultados", and closing it some other way keeps the filters as they were.
 */
@OptIn(ExperimentalMaterial3Api::class, ExperimentalLayoutApi::class)
@Composable
fun SearchFiltersSheet(
    current: SearchFilters,
    facets: SearchFacets?,
    persons: List<Person>,
    albums: List<IrisCollection> = emptyList(),
    onApply: (SearchFilters) -> Unit,
    onDismiss: () -> Unit,
) {
    var draft by remember(current) { mutableStateOf(current) }
    var choosingDates by remember { mutableStateOf(false) }
    var allPlaces by remember { mutableStateOf(false) }
    val today = remember { LocalDate.now() }
    val apiClient = (LocalContext.current.applicationContext as IrisApplication).apiClient

    ModalBottomSheet(
        onDismissRequest = onDismiss,
        sheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true),
        containerColor = IrisSurface,
        modifier = Modifier.testTag(SEARCH_FILTERS_SHEET_TAG),
    ) {
        Column(
            modifier = Modifier
                .fillMaxWidth()
                .verticalScroll(rememberScrollState())
                .padding(horizontal = 20.dp)
                .padding(bottom = 24.dp),
        ) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text(stringResource(R.string.search_filters), fontSize = 20.sp, fontWeight = FontWeight.Bold, modifier = Modifier.weight(1f))
                TextButton(onClick = { draft = SearchFilters() }, enabled = !draft.isEmpty) {
                    Text(stringResource(R.string.search_filters_clear), color = IrisAccent)
                }
            }
            if (facets == null) {
                Box(Modifier.fillMaxWidth().padding(32.dp), contentAlignment = Alignment.Center) {
                    CircularProgressIndicator(color = IrisAccent)
                }
                return@Column
            }

            // Período: quick choices, the library's years, or any range.
            SectionLabel(stringResource(R.string.search_filters_period))
            FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                val choices = buildList {
                    add(today.withDayOfMonth(1) to today)
                    add(today.withDayOfYear(1) to today)
                    facets.years.forEach { add(LocalDate.of(it.year, 1, 1) to LocalDate.of(it.year, 12, 31)) }
                }
                choices.distinct().forEach { (from, to) ->
                    val selected = draft.dateFrom == from && draft.dateTo == to
                    OptionChip(periodText(periodLabel(from, to, today)!!), selected) {
                        draft = if (selected) draft.copy(dateFrom = null, dateTo = null) else draft.copy(dateFrom = from, dateTo = to)
                    }
                }
                val custom = draft.hasPeriod && choices.none { it.first == draft.dateFrom && it.second == draft.dateTo }
                OptionChip(
                    if (custom) periodText(periodLabel(draft.dateFrom, draft.dateTo, today)!!) else stringResource(R.string.search_period_choose),
                    custom,
                ) { choosingDates = true }
            }

            if (facets.locations.isNotEmpty()) {
                SectionLabel(stringResource(R.string.search_filters_location))
                FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                    val shown = if (allPlaces) facets.locations else facets.locations.take(PLACES_SHOWN)
                    // The chosen place stays visible even past the first few.
                    val places = (shown + facets.locations.filter { it.label == draft.location }).distinct()
                    places.forEach { place ->
                        val selected = draft.location == place.label
                        OptionChip(place.label, selected, count = place.count) {
                            draft = draft.copy(location = if (selected) null else place.label)
                        }
                    }
                    if (!allPlaces && facets.locations.size > PLACES_SHOWN) {
                        OptionChip(stringResource(R.string.search_filters_more), false) { allPlaces = true }
                    }
                }
            }

            if (facets.sources.isNotEmpty()) {
                SectionLabel(stringResource(R.string.search_filters_source))
                FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                    facets.sources.forEach { source ->
                        val selected = draft.source == source.key
                        OptionChip(sourceName(source.key), selected, count = source.count) {
                            draft = draft.copy(source = if (selected) null else source.key)
                        }
                    }
                }
            }

            if (albums.isNotEmpty()) {
                SectionLabel(stringResource(R.string.search_filters_albums))
                FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                    albums.forEach { album ->
                        val selected = draft.collectionId == album.id
                        OptionChip(album.name, selected, count = album.count) {
                            draft = if (selected) draft.copy(collectionId = null, collectionName = "")
                            else draft.copy(collectionId = album.id, collectionName = album.name)
                        }
                    }
                }
            }

            if (persons.isNotEmpty()) {
                SectionLabel(stringResource(R.string.search_filters_person))
                Row(
                    modifier = Modifier.horizontalScroll(rememberScrollState()),
                    horizontalArrangement = Arrangement.spacedBy(12.dp),
                ) {
                    persons.forEach { person ->
                        val selected = draft.personId == person.id
                        Column(
                            horizontalAlignment = Alignment.CenterHorizontally,
                            modifier = Modifier
                                .width(64.dp)
                                .clip(RoundedCornerShape(12.dp))
                                .clickable {
                                    draft = if (selected) draft.copy(personId = null, personName = "")
                                    else draft.copy(personId = person.id, personName = person.name)
                                },
                        ) {
                            Box(
                                modifier = Modifier
                                    .size(52.dp)
                                    .clip(CircleShape)
                                    .background(IrisSurfaceBright)
                                    .then(if (selected) Modifier.border(3.dp, IrisAccent, CircleShape) else Modifier),
                                contentAlignment = Alignment.Center,
                            ) {
                                val thumb = person.coverFaceId?.let(apiClient::resolveFaceThumbnailUrl)
                                if (thumb != null) {
                                    AsyncImage(model = thumb, contentDescription = null, contentScale = ContentScale.Crop, modifier = Modifier.size(52.dp))
                                } else {
                                    Icon(Icons.Outlined.Person, contentDescription = null, tint = IrisTextMuted)
                                }
                            }
                            Text(
                                person.name,
                                fontSize = 11.sp,
                                maxLines = 1,
                                overflow = TextOverflow.Ellipsis,
                                color = if (selected) IrisAccent else IrisTextSoft,
                                modifier = Modifier.padding(top = 4.dp),
                            )
                        }
                    }
                }
            }

            Spacer(Modifier.height(20.dp))
            Button(
                onClick = { onApply(draft) },
                modifier = Modifier.fillMaxWidth().height(48.dp),
                shape = RoundedCornerShape(24.dp),
                colors = ButtonDefaults.buttonColors(containerColor = IrisAccent, contentColor = IrisOnAccent),
            ) {
                Text(stringResource(R.string.search_filters_apply), fontWeight = FontWeight.Bold)
            }
        }
    }

    if (choosingDates) {
        val state = rememberDateRangePickerState(
            initialSelectedStartDateMillis = draft.dateFrom?.atStartOfDay(ZoneOffset.UTC)?.toInstant()?.toEpochMilli(),
            initialSelectedEndDateMillis = draft.dateTo?.atStartOfDay(ZoneOffset.UTC)?.toInstant()?.toEpochMilli(),
        )
        fun day(millis: Long?): LocalDate? = millis?.let { Instant.ofEpochMilli(it).atZone(ZoneOffset.UTC).toLocalDate() }
        DatePickerDialog(
            onDismissRequest = { choosingDates = false },
            confirmButton = {
                TextButton(
                    enabled = state.selectedStartDateMillis != null,
                    onClick = {
                        val from = day(state.selectedStartDateMillis)
                        draft = draft.copy(dateFrom = from, dateTo = day(state.selectedEndDateMillis) ?: from)
                        choosingDates = false
                    },
                ) { Text(stringResource(android.R.string.ok)) }
            },
            dismissButton = {
                TextButton(onClick = { choosingDates = false }) { Text(stringResource(R.string.common_cancel)) }
            },
        ) {
            DateRangePicker(state = state, modifier = Modifier.height(480.dp))
        }
    }
}

@Composable
private fun SectionLabel(text: String) {
    Text(
        text.uppercase(),
        fontSize = 12.sp,
        fontWeight = FontWeight.SemiBold,
        color = IrisTextMuted,
        letterSpacing = 0.6.sp,
        modifier = Modifier.padding(top = 16.dp, bottom = 6.dp),
    )
}

@Composable
private fun OptionChip(text: String, selected: Boolean, count: Int? = null, onClick: () -> Unit) {
    FilterChip(
        selected = selected,
        onClick = onClick,
        label = {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text(text, maxLines = 1, overflow = TextOverflow.Ellipsis)
                if (count != null) {
                    Text(" $count", fontSize = 11.sp, color = if (selected) IrisOnAccent else IrisTextMuted)
                }
            }
        },
        colors = FilterChipDefaults.filterChipColors(
            selectedContainerColor = IrisAccent,
            selectedLabelColor = IrisOnAccent,
        ),
    )
}
