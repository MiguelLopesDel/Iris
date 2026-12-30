package com.iris.app.ui.screens.persons

import android.widget.Toast
import androidx.compose.material.icons.filled.Edit
import androidx.compose.material.icons.filled.MoreVert
import androidx.compose.material.icons.filled.People
import androidx.compose.material.icons.filled.PersonRemove
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.TextButton
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.lifecycle.compose.LifecycleResumeEffect
import com.iris.app.ui.components.PersonPickerDialog
import com.iris.app.ui.text.appString
import kotlinx.coroutines.launch
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.lazy.grid.GridCells
import androidx.compose.foundation.lazy.grid.LazyVerticalGrid
import androidx.compose.foundation.lazy.grid.items
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.Person
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material.icons.outlined.Face
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.material3.pulltorefresh.PullToRefreshBox
import androidx.compose.runtime.Composable
import com.iris.app.ui.text.countPluralResource
import androidx.compose.ui.res.stringResource
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import coil.compose.AsyncImage
import coil.compose.SubcomposeAsyncImage
import coil.request.ImageRequest
import com.iris.app.IrisApplication
import com.iris.app.R
import com.iris.app.ui.components.EmptyState
import com.iris.app.ui.components.LibrarySelectionActions
import com.iris.app.ui.components.MediaCard
import com.iris.app.ui.components.SelectionTopBar
import com.iris.app.ui.components.rememberSelection
import com.iris.app.ui.components.rememberMediaOrigins
import com.iris.app.ui.theme.IrisAccent
import com.iris.app.ui.theme.IrisBackground
import com.iris.app.ui.theme.IrisSurface
import com.iris.app.ui.theme.IrisSurfaceBright
import com.iris.app.ui.theme.IrisTextSoft

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun PersonsScreen(
    viewModel: PersonsViewModel,
    onBack: () -> Unit = {},
    onPersonClick: (Int, String) -> Unit
) {
    val uiState by viewModel.uiState.collectAsStateWithLifecycle()
    val context = LocalContext.current
    val apiClient = (context.applicationContext as IrisApplication).apiClient
    // Back from a person, who may have been renamed, merged or removed there.
    var resumedBefore by remember { mutableStateOf(false) }
    LifecycleResumeEffect(Unit) {
        if (resumedBefore) viewModel.loadPersons(isRefresh = true)
        resumedBefore = true
        onPauseOrDispose { }
    }

    Scaffold(
        topBar = {
            TopAppBar(
                title = {
                    Text(
                        text = stringResource(R.string.persons_title),
                        fontSize = 20.sp,
                        fontWeight = FontWeight.Bold
                    )
                },
                navigationIcon = {
                    IconButton(onClick = onBack) {
                        Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = stringResource(R.string.common_back))
                    }
                },
                actions = {
                    IconButton(onClick = { viewModel.loadPersons(isRefresh = true) }) {
                        Icon(imageVector = Icons.Default.Refresh, contentDescription = stringResource(R.string.common_refresh))
                    }
                },
                colors = TopAppBarDefaults.topAppBarColors(containerColor = IrisBackground)
            )
        },
        containerColor = IrisBackground
    ) { paddingValues ->
        PullToRefreshBox(
            isRefreshing = uiState.isRefreshing,
            onRefresh = { viewModel.loadPersons(isRefresh = true) },
            modifier = Modifier
                .fillMaxSize()
                .padding(paddingValues)
        ) {
            when {
                uiState.isLoading && uiState.persons.isEmpty() -> {
                    Box(
                        modifier = Modifier.fillMaxSize(),
                        contentAlignment = Alignment.Center
                    ) {
                        CircularProgressIndicator(color = IrisAccent)
                    }
                }

                uiState.error != null && uiState.persons.isEmpty() -> {
                    EmptyState(
                        title = stringResource(R.string.persons_error_load),
                        message = uiState.error ?: "",
                        actionLabel = stringResource(R.string.common_retry),
                        onAction = { viewModel.loadPersons() }
                    )
                }

                uiState.persons.isEmpty() -> {
                    EmptyState(
                        icon = Icons.Outlined.Face,
                        title = stringResource(R.string.persons_empty_title),
                        message = stringResource(R.string.persons_empty_message),
                        actionLabel = stringResource(R.string.common_refresh),
                        onAction = { viewModel.loadPersons(isRefresh = true) }
                    )
                }

                else -> {
                    LazyVerticalGrid(
                        columns = GridCells.Adaptive(130.dp),
                        contentPadding = PaddingValues(12.dp),
                        horizontalArrangement = Arrangement.spacedBy(10.dp),
                        verticalArrangement = Arrangement.spacedBy(10.dp),
                        modifier = Modifier.fillMaxSize()
                    ) {
                        items(
                            items = uiState.persons,
                            key = { it.id }
                        ) { person ->
                            // Someone marked only by hand has no face: one of their photos.
                            val faceThumbUrl = person.coverFaceId?.let {
                                apiClient.resolveFaceThumbnailUrl(it)
                            } ?: person.coverThumbnailUrl.takeIf { it.isNotBlank() }?.let {
                                apiClient.resolveThumbnailUrl(it)
                            }

                            Card(
                                shape = RoundedCornerShape(16.dp),
                                colors = CardDefaults.cardColors(containerColor = IrisSurface),
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .clip(RoundedCornerShape(16.dp))
                                    .clickable { onPersonClick(person.id, person.name) }
                            ) {
                                Column(
                                    modifier = Modifier
                                        .fillMaxWidth()
                                        .padding(12.dp),
                                    horizontalAlignment = Alignment.CenterHorizontally
                                ) {
                                    Box(
                                        modifier = Modifier
                                            .size(72.dp)
                                            .clip(CircleShape)
                                            .background(IrisSurfaceBright),
                                        contentAlignment = Alignment.Center
                                    ) {
                                        if (faceThumbUrl != null) {
                                            SubcomposeAsyncImage(
                                                model = ImageRequest.Builder(context)
                                                    .data(faceThumbUrl)
                                                    .crossfade(false)
                                                    .build(),
                                                contentDescription = person.name,
                                                contentScale = ContentScale.Crop,
                                                modifier = Modifier.fillMaxSize(),
                                                loading = {
                                                    CircularProgressIndicator(
                                                        modifier = Modifier.size(20.dp),
                                                        strokeWidth = 2.dp,
                                                        color = IrisAccent
                                                    )
                                                },
                                                error = {
                                                    Icon(
                                                        imageVector = Icons.Default.Person,
                                                        contentDescription = null,
                                                        tint = IrisTextSoft,
                                                        modifier = Modifier.size(36.dp)
                                                    )
                                                }
                                            )
                                        } else {
                                            Icon(
                                                imageVector = Icons.Default.Person,
                                                contentDescription = null,
                                                tint = IrisTextSoft,
                                                modifier = Modifier.size(36.dp)
                                            )
                                        }
                                    }

                                    Spacer(modifier = Modifier.height(8.dp))
                                    Text(
                                        text = person.name.ifBlank { stringResource(R.string.person_fallback_name, person.id) },
                                        fontWeight = FontWeight.SemiBold,
                                        fontSize = 14.sp,
                                        maxLines = 1,
                                        textAlign = TextAlign.Center
                                    )
                                    Spacer(modifier = Modifier.height(2.dp))
                                    Text(
                                        text = countPluralResource(R.plurals.common_media_count, person.mediaCount, person.mediaCount),
                                        fontSize = 11.sp,
                                        color = IrisTextSoft
                                    )
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun PersonMediaScreen(
    viewModel: PersonMediaViewModel,
    onBack: () -> Unit,
    onMediaClick: (Int) -> Unit
) {
    val origins = rememberMediaOrigins()
    val uiState by viewModel.uiState.collectAsStateWithLifecycle()
    // Items chosen with a long press, by record index.
    val selection = rememberSelection<Int>()
    val selectedRecords = remember(selection.keys, uiState.media) {
        uiState.media.filter { it.index in selection.keys && it.dbId != null }
    }
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val toast: (String) -> Unit = { Toast.makeText(context, it, Toast.LENGTH_SHORT).show() }
    val personName = uiState.personName.ifBlank { stringResource(R.string.person_this) }
    var confirmingNotThem by remember { mutableStateOf(false) }
    var renaming by remember { mutableStateOf(false) }
    var merging by remember { mutableStateOf(false) }
    var confirmingDelete by remember { mutableStateOf(false) }
    var menuOpen by remember { mutableStateOf(false) }

    Scaffold(
        topBar = {
            if (selection.active) {
                SelectionTopBar(count = selection.keys.size, onCancel = selection::clear) {
                    LibrarySelectionActions(
                        records = selectedRecords,
                        onFinished = selection::clear,
                        onLibraryChanged = viewModel::loadMedia,
                        primary = {
                            // Grouped here by mistake: take them away, and the AI learns it.
                            IconButton(onClick = { confirmingNotThem = true }) {
                                Icon(
                                    Icons.Default.PersonRemove,
                                    contentDescription = stringResource(R.string.person_not_them_action, personName),
                                )
                            }
                        },
                    )
                }
                return@Scaffold
            }
            TopAppBar(
                title = {
                    Column {
                        Text(
                            text = uiState.personName.ifBlank { stringResource(R.string.person_fallback_name, uiState.personId) },
                            fontSize = 18.sp,
                            fontWeight = FontWeight.Bold
                        )
                        if (uiState.total > 0) {
                            Text(
                                text = countPluralResource(R.plurals.common_media_count, uiState.total, uiState.total),
                                fontSize = 12.sp,
                                color = IrisTextSoft
                            )
                        }
                    }
                },
                navigationIcon = {
                    IconButton(onClick = onBack) {
                        Icon(
                            imageVector = Icons.AutoMirrored.Filled.ArrowBack,
                            contentDescription = stringResource(R.string.common_back)
                        )
                    }
                },
                actions = {
                    IconButton(onClick = { viewModel.loadMedia() }) {
                        Icon(imageVector = Icons.Default.Refresh, contentDescription = stringResource(R.string.common_refresh))
                    }
                    Box {
                        IconButton(onClick = { menuOpen = true }) {
                            Icon(Icons.Default.MoreVert, contentDescription = stringResource(R.string.selection_more))
                        }
                        DropdownMenu(expanded = menuOpen, onDismissRequest = { menuOpen = false }) {
                            DropdownMenuItem(
                                text = { Text(stringResource(R.string.person_rename)) },
                                leadingIcon = { Icon(Icons.Default.Edit, contentDescription = null) },
                                onClick = { menuOpen = false; renaming = true },
                            )
                            DropdownMenuItem(
                                text = { Text(stringResource(R.string.person_merge)) },
                                leadingIcon = { Icon(Icons.Default.People, contentDescription = null) },
                                onClick = { menuOpen = false; merging = true },
                            )
                            DropdownMenuItem(
                                text = { Text(stringResource(R.string.person_delete)) },
                                leadingIcon = { Icon(Icons.Default.PersonRemove, contentDescription = null) },
                                onClick = { menuOpen = false; confirmingDelete = true },
                            )
                        }
                    }
                },
                colors = TopAppBarDefaults.topAppBarColors(containerColor = IrisBackground)
            )
        },
        containerColor = IrisBackground
    ) { paddingValues ->
        PersonEditDialogs(
            personId = uiState.personId,
            personName = uiState.personName,
            confirmingNotThem = confirmingNotThem,
            selectedCount = selectedRecords.size,
            renaming = renaming,
            merging = merging,
            confirmingDelete = confirmingDelete,
            onNotThem = {
                confirmingNotThem = false
                val dbIds = selectedRecords.mapNotNull { it.dbId }
                selection.clear()
                scope.launch {
                    viewModel.removeMedia(dbIds)
                        .onSuccess { toast(appString(R.string.person_removed_count, it)) }
                        .onFailure { toast(appString(R.string.people_error)) }
                }
            },
            onRename = { name ->
                renaming = false
                scope.launch { viewModel.rename(name).onFailure { toast(appString(R.string.people_error)) } }
            },
            onMerge = { target ->
                merging = false
                scope.launch {
                    viewModel.mergeInto(target)
                        .onSuccess { toast(appString(R.string.person_merged)); onBack() }
                        .onFailure { toast(appString(R.string.people_error)) }
                }
            },
            onDelete = {
                confirmingDelete = false
                scope.launch {
                    viewModel.delete()
                        .onSuccess { onBack() }
                        .onFailure { toast(appString(R.string.people_error)) }
                }
            },
            onDismiss = {
                confirmingNotThem = false
                renaming = false
                merging = false
                confirmingDelete = false
            },
        )
        when {
            uiState.isLoading -> {
                Box(
                    modifier = Modifier
                        .fillMaxSize()
                        .padding(paddingValues),
                    contentAlignment = Alignment.Center
                ) {
                    CircularProgressIndicator(color = IrisAccent)
                }
            }

            uiState.error != null -> {
                EmptyState(
                    title = stringResource(R.string.person_media_error_load),
                    message = uiState.error ?: "",
                    actionLabel = stringResource(R.string.common_retry),
                    onAction = { viewModel.loadMedia() },
                    modifier = Modifier.padding(paddingValues)
                )
            }

            uiState.media.isEmpty() -> {
                EmptyState(
                    title = stringResource(R.string.person_media_empty_title),
                    message = stringResource(R.string.person_media_empty_message),
                    modifier = Modifier.padding(paddingValues)
                )
            }

            else -> {
                LazyVerticalGrid(
                    columns = GridCells.Adaptive(110.dp),
                    contentPadding = PaddingValues(8.dp),
                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                    verticalArrangement = Arrangement.spacedBy(6.dp),
                    modifier = Modifier
                        .fillMaxSize()
                        .padding(paddingValues)
                ) {
                    items(
                        items = uiState.media,
                        key = { it.index }
                    ) { record ->
                        val selectable = record.dbId != null
                        MediaCard(
                            record = record,
                            origin = origins?.originOf(record.contentHash),
                            onClick = {
                                when {
                                    selection.active -> if (selectable) selection.toggle(record.index)
                                    else -> onMediaClick(record.index)
                                }
                            },
                            onLongClick = if (selectable) {
                                { selection.toggle(record.index) }
                            } else null,
                            selected = if (selection.active && selectable) record.index in selection.keys else null,
                        )
                    }
                }
            }
        }
    }
}

/** The dialogs of a person's screen: "not them", rename, merge and remove. */
@Composable
private fun PersonEditDialogs(
    personId: Int,
    personName: String,
    confirmingNotThem: Boolean,
    selectedCount: Int,
    renaming: Boolean,
    merging: Boolean,
    confirmingDelete: Boolean,
    onNotThem: () -> Unit,
    onRename: (String) -> Unit,
    onMerge: (Int) -> Unit,
    onDelete: () -> Unit,
    onDismiss: () -> Unit,
) {
    val shownName = personName.ifBlank { stringResource(R.string.person_this) }
    if (confirmingNotThem) {
        AlertDialog(
            onDismissRequest = onDismiss,
            title = { Text(stringResource(R.string.person_not_them_title, selectedCount, shownName)) },
            text = { Text(stringResource(R.string.person_not_them_message)) },
            confirmButton = { TextButton(onClick = onNotThem) { Text(stringResource(R.string.common_remove)) } },
            dismissButton = { TextButton(onClick = onDismiss) { Text(stringResource(R.string.common_cancel)) } },
        )
    }
    if (renaming) {
        var name by remember { mutableStateOf(personName) }
        AlertDialog(
            onDismissRequest = onDismiss,
            title = { Text(stringResource(R.string.person_rename)) },
            text = {
                OutlinedTextField(
                    value = name,
                    onValueChange = { name = it },
                    singleLine = true,
                    label = { Text(stringResource(R.string.person_name_label)) },
                )
            },
            confirmButton = { TextButton(onClick = { onRename(name) }) { Text(stringResource(R.string.common_ok)) } },
            dismissButton = { TextButton(onClick = onDismiss) { Text(stringResource(R.string.common_cancel)) } },
        )
    }
    if (merging) {
        PersonPickerDialog(
            title = stringResource(R.string.person_merge),
            exclude = personId,
            onDismiss = onDismiss,
            onPicked = onMerge,
        )
    }
    if (confirmingDelete) {
        AlertDialog(
            onDismissRequest = onDismiss,
            title = { Text(stringResource(R.string.person_delete)) },
            text = { Text(stringResource(R.string.person_delete_message)) },
            confirmButton = { TextButton(onClick = onDelete) { Text(stringResource(R.string.common_remove)) } },
            dismissButton = { TextButton(onClick = onDismiss) { Text(stringResource(R.string.common_cancel)) } },
        )
    }
}
