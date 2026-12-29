package com.iris.app.ui.screens.duplicates

import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.outlined.ContentCopy
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilterChip
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.iris.app.IrisApplication
import com.iris.app.R
import com.iris.app.data.LibraryChanges
import com.iris.app.data.model.DuplicateGroup
import com.iris.app.data.model.MediaRecord
import com.iris.app.ui.components.EmptyState
import com.iris.app.ui.components.LibrarySelectionActions
import com.iris.app.ui.components.MediaCard
import com.iris.app.ui.components.SelectionTopBar
import com.iris.app.ui.components.rememberSelection
import com.iris.app.ui.text.countPluralResource
import com.iris.app.ui.theme.IrisAccent
import com.iris.app.ui.theme.IrisBackground
import com.iris.app.ui.theme.IrisTextSoft

/** How alike two items must be to count as duplicates, as on the web. */
private enum class Likeness(val threshold: Float, val label: Int) {
    EXACT(0.995f, R.string.duplicates_exact),
    CLOSE(0.985f, R.string.duplicates_close),
}

/** The groups as records a grid shows, those with a single item left dropped. */
internal fun duplicateRows(groups: List<DuplicateGroup>, gone: Set<Int> = emptySet()): List<List<MediaRecord>> =
    groups.map { group ->
        group.items.filter { it.dbId != null && it.dbId !in gone }.map { item ->
            MediaRecord(
                index = item.index,
                dbId = item.dbId,
                arquivo = item.arquivo,
                thumbnailUrl = item.thumbnailUrl.ifBlank { null },
                fileMtime = item.fileMtime,
            )
        }
    }.filter { it.size > 1 }

/**
 * Equal or nearly equal photos, a row per group. Nothing is chosen by itself:
 * the person marks what is spare ("Marcar as cópias" leaves the first of a
 * group out) and moves it to the trash, from where it can come back.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun DuplicatesScreen(onBack: () -> Unit, onMediaClick: (List<MediaRecord>, Int) -> Unit) {
    val repository = (LocalContext.current.applicationContext as IrisApplication).irisRepository
    var likeness by rememberSaveable { mutableStateOf(Likeness.EXACT) }
    var groups by remember { mutableStateOf<List<DuplicateGroup>?>(null) }
    var gone by remember { mutableStateOf(emptySet<Int>()) }
    var failed by remember { mutableStateOf(false) }
    var attempt by remember { mutableIntStateOf(0) }
    val selection = rememberSelection<Int>()

    LaunchedEffect(likeness, attempt) {
        failed = false
        groups = null
        repository.getDuplicates(likeness.threshold).onSuccess { groups = it }.onFailure { failed = true }
    }
    LaunchedEffect(Unit) { LibraryChanges.trashed.collect { gone = gone + it } }

    val rows = remember(groups, gone) { groups?.let { duplicateRows(it, gone) } }
    val chosen = remember(rows, selection.keys) { rows.orEmpty().flatten().filter { it.dbId in selection.keys } }

    Scaffold(
        topBar = {
            if (selection.active) {
                SelectionTopBar(count = selection.keys.size, onCancel = selection::clear) {
                    LibrarySelectionActions(records = chosen, onFinished = selection::clear)
                }
                return@Scaffold
            }
            TopAppBar(
                title = { Text(stringResource(R.string.duplicates_title)) },
                navigationIcon = {
                    IconButton(onClick = onBack) {
                        Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = stringResource(R.string.common_back))
                    }
                },
                colors = TopAppBarDefaults.topAppBarColors(containerColor = IrisBackground),
            )
        },
        containerColor = IrisBackground,
    ) { padding ->
        Column(Modifier.fillMaxSize().padding(padding)) {
            Row(
                Modifier.padding(horizontal = 16.dp),
                horizontalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                Likeness.entries.forEach { option ->
                    FilterChip(
                        selected = likeness == option,
                        onClick = { selection.clear(); likeness = option },
                        label = { Text(stringResource(option.label)) },
                    )
                }
            }
            when {
                failed -> EmptyState(
                    title = stringResource(R.string.duplicates_error),
                    message = stringResource(R.string.common_check_connection),
                    actionLabel = stringResource(R.string.common_retry),
                    onAction = { attempt++ },
                )
                rows == null -> Column(
                    Modifier.fillMaxSize().padding(24.dp),
                    verticalArrangement = Arrangement.spacedBy(12.dp, Alignment.CenterVertically),
                    horizontalAlignment = Alignment.CenterHorizontally,
                ) {
                    CircularProgressIndicator(color = IrisAccent)
                    Text(stringResource(R.string.duplicates_searching), fontSize = 14.sp, color = IrisTextSoft)
                }
                rows.isEmpty() -> EmptyState(
                    icon = Icons.Outlined.ContentCopy,
                    title = stringResource(R.string.duplicates_none_title),
                    message = stringResource(R.string.duplicates_none_message),
                )
                else -> LazyColumn(
                    contentPadding = PaddingValues(vertical = 8.dp),
                    verticalArrangement = Arrangement.spacedBy(12.dp),
                    modifier = Modifier.fillMaxSize(),
                ) {
                    items(rows, key = { it.first().dbId ?: it.first().index }) { row ->
                        DuplicateRow(
                            row = row,
                            chosen = selection.keys,
                            choosing = selection.active,
                            onToggle = selection::toggle,
                            onOpen = { onMediaClick(row, it) },
                        )
                    }
                }
            }
        }
    }
}

@Composable
private fun DuplicateRow(
    row: List<MediaRecord>,
    chosen: Set<Int>,
    choosing: Boolean,
    onToggle: (Int) -> Unit,
    onOpen: (Int) -> Unit,
) {
    Column(Modifier.fillMaxWidth()) {
        Row(
            Modifier.fillMaxWidth().padding(start = 16.dp, end = 8.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Text(
                countPluralResource(R.plurals.common_media_count, row.size, row.size),
                fontWeight = FontWeight.SemiBold,
                fontSize = 14.sp,
                modifier = Modifier.weight(1f),
            )
            TextButton(onClick = {
                row.drop(1).mapNotNull { it.dbId }.filter { it !in chosen }.forEach(onToggle)
            }) { Text(stringResource(R.string.duplicates_mark_copies)) }
        }
        Row(
            Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()).padding(horizontal = 16.dp),
            horizontalArrangement = Arrangement.spacedBy(6.dp),
        ) {
            row.forEach { record ->
                val id = record.dbId ?: return@forEach
                Box(Modifier.width(120.dp)) {
                    MediaCard(
                        record = record,
                        onClick = { if (choosing) onToggle(id) else onOpen(record.index) },
                        onLongClick = { onToggle(id) },
                        selected = if (choosing) id in chosen else null,
                    )
                }
            }
        }
    }
}
