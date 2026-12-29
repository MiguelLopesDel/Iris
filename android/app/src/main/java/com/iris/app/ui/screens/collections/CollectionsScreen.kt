package com.iris.app.ui.screens.collections

import com.iris.app.ui.components.AlbumNameDialog
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.AlertDialog
import androidx.compose.material.icons.filled.MoreVert
import androidx.compose.material.icons.filled.Add
import androidx.compose.material3.TextButton
import androidx.compose.material3.LinearProgressIndicator
import android.widget.Toast
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material.icons.outlined.Image
import androidx.compose.material.icons.outlined.RemoveCircleOutline
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.platform.LocalContext
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.grid.GridCells
import androidx.compose.foundation.lazy.grid.GridItemSpan
import androidx.compose.foundation.lazy.grid.LazyVerticalGrid
import androidx.compose.foundation.lazy.grid.items
import androidx.compose.foundation.lazy.grid.rememberLazyGridState
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.Description
import androidx.compose.material.icons.outlined.Delete
import androidx.compose.material.icons.outlined.PhoneAndroid
import androidx.compose.material.icons.outlined.StarBorder
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.Folder
import androidx.compose.material.icons.filled.Lightbulb
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material.icons.outlined.FolderSpecial
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Tab
import androidx.compose.material3.ScrollableTabRow
import androidx.compose.material3.TabRow
import androidx.compose.material3.TabRowDefaults
import androidx.compose.material3.TabRowDefaults.tabIndicatorOffset
import androidx.compose.material3.Text
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.material3.pulltorefresh.PullToRefreshBox
import androidx.compose.runtime.Composable
import com.iris.app.ui.text.countPluralResource
import androidx.compose.ui.res.stringResource
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.compose.runtime.getValue
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.withFrameNanos
import androidx.compose.runtime.derivedStateOf
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.iris.app.R
import com.iris.app.ui.components.EmptyState
import com.iris.app.ui.components.LibrarySelectionActions
import com.iris.app.ui.components.MediaCard
import com.iris.app.ui.components.SelectionTopBar
import com.iris.app.ui.components.rememberSelection
import com.iris.app.ui.components.rememberMediaOrigins
import com.iris.app.ui.theme.IrisOnAccent
import com.iris.app.ui.theme.IrisAccent
import com.iris.app.ui.theme.IrisBackground
import com.iris.app.ui.theme.IrisSurface
import com.iris.app.ui.theme.IrisSurfaceBright
import com.iris.app.ui.theme.IrisTextMuted
import com.iris.app.ui.theme.IrisTextSoft
import com.iris.app.ui.theme.IrisViolet

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun CollectionsScreen(
    viewModel: CollectionsViewModel,
    onCollectionClick: (Int, String) -> Unit,
    onPeopleClick: () -> Unit,
    onGroupsClick: () -> Unit = {},
    onSmartAlbumClick: (key: String, name: String) -> Unit = { _, _ -> },
    onTrashClick: () -> Unit = {},
    onDocumentsClick: () -> Unit = {},
    onDuplicatesClick: () -> Unit = {},
    onDeviceFoldersClick: () -> Unit = {}
) {
    val uiState by viewModel.uiState.collectAsStateWithLifecycle()
    val context = LocalContext.current
    var naming by remember { mutableStateOf(false) }
    LaunchedEffect(uiState.message) {
        uiState.message?.let {
            Toast.makeText(context, it, Toast.LENGTH_SHORT).show()
            viewModel.messageShown()
        }
    }
    if (naming) {
        AlbumNameDialog(
            title = stringResource(R.string.album_new),
            onDismiss = { naming = false },
            onConfirm = { name ->
                naming = false
                viewModel.createAlbum(name) { id -> onCollectionClick(id, name) }
            },
        )
    }
    LaunchedEffect(Unit) { viewModel.onShown() }

    Scaffold(
        topBar = {
            TopAppBar(
                title = {
                    Text(
                        text = stringResource(R.string.collections_title),
                        fontSize = 24.sp,
                        fontWeight = FontWeight.Bold
                    )
                },
                actions = {
                    IconButton(onClick = { naming = true }) {
                        Icon(imageVector = Icons.Default.Add, contentDescription = stringResource(R.string.album_new))
                    }
                    IconButton(onClick = { viewModel.loadData(isRefresh = true) }) {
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
            onRefresh = { viewModel.loadData(isRefresh = true) },
            modifier = Modifier
                .fillMaxSize()
                .padding(paddingValues)
        ) {
            Column(Modifier.fillMaxSize()) {
                if (uiState.isLoading && uiState.collections.isEmpty() && uiState.smartAlbums.isEmpty()) {
                    LinearProgressIndicator(color = IrisAccent, modifier = Modifier.fillMaxWidth())
                }
                // Beside the rest, not in its place: the phone's folders need no server.
                uiState.error?.let { message ->
                    Row(
                        verticalAlignment = Alignment.CenterVertically,
                        modifier = Modifier.fillMaxWidth().padding(horizontal = 16.dp),
                    ) {
                        Text(message, fontSize = 13.sp, color = IrisTextSoft, modifier = Modifier.weight(1f))
                        TextButton(onClick = { viewModel.loadData(isRefresh = true) }) {
                            Text(stringResource(R.string.common_retry))
                        }
                    }
                }

                // Fixado (by kind, origin, hearts), Meus álbuns with covers, then Mais.
                AlbumsOverview(
                    smartAlbums = uiState.smartAlbums,
                    collections = uiState.collections,
                    onSmartAlbumClick = onSmartAlbumClick,
                    onCollectionClick = onCollectionClick,
                    onPeopleClick = onPeopleClick,
                    onGroupsClick = onGroupsClick,
                    onDocumentsClick = onDocumentsClick,
                    onDuplicatesClick = onDuplicatesClick,
                    onDeviceFoldersClick = onDeviceFoldersClick,
                    onTrashClick = onTrashClick,
                    albumsKnown = !uiState.isLoading && uiState.error == null,
                )
            }
        }
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun CollectionMediaScreen(
    viewModel: CollectionMediaViewModel,
    onBack: () -> Unit,
    onMediaClick: (Int) -> Unit
) {
    val origins = rememberMediaOrigins()
    val uiState by viewModel.uiState.collectAsStateWithLifecycle()
    val gridState = rememberLazyGridState()
    // Items chosen with a long press, by record index.
    val selection = rememberSelection<Int>()
    val selectedRecords = remember(selection.keys, uiState.members) {
        uiState.members.filter { it.index in selection.keys && it.dbId != null }
    }
    val context = LocalContext.current
    LaunchedEffect(uiState.message) {
        uiState.message?.let {
            Toast.makeText(context, it, Toast.LENGTH_SHORT).show()
            viewModel.messageShown()
        }
    }
    var menuOpen by remember { mutableStateOf(false) }
    var renaming by remember { mutableStateOf(false) }
    var confirmingDelete by remember { mutableStateOf(false) }
    if (renaming) {
        AlbumNameDialog(
            title = stringResource(R.string.album_rename),
            current = uiState.collectionName,
            onDismiss = { renaming = false },
            onConfirm = { renaming = false; viewModel.renameAlbum(it) },
        )
    }
    if (confirmingDelete) {
        AlertDialog(
            onDismissRequest = { confirmingDelete = false },
            title = { Text(stringResource(R.string.album_delete_title, uiState.collectionName)) },
            text = { Text(stringResource(R.string.album_delete_message)) },
            confirmButton = {
                TextButton(onClick = { confirmingDelete = false; viewModel.deleteAlbum(onBack) }) {
                    Text(stringResource(R.string.album_delete))
                }
            },
            dismissButton = {
                TextButton(onClick = { confirmingDelete = false }) { Text(stringResource(R.string.common_cancel)) }
            },
        )
    }
    val shouldLoadMore by remember {
        derivedStateOf {
            val visible = gridState.layoutInfo.visibleItemsInfo
            val lastVisible = visible.lastOrNull()?.index ?: 0
            com.iris.app.ui.screens.gallery.GridPrefetch.shouldLoadMore(
                lastVisible, visible.size, gridState.layoutInfo.totalItemsCount
            )
        }
    }

    LaunchedEffect(uiState.members.isNotEmpty()) {
        if (uiState.members.isNotEmpty()) {
            withFrameNanos { viewModel.onFirstContentDrawn() }
        }
    }

    // Keyed on the page too, as in the gallery: a page shorter than what is read
    // ahead leaves shouldLoadMore at true, and an effect keyed only on it never ran again.
    LaunchedEffect(shouldLoadMore, uiState.page) {
        if (shouldLoadMore) viewModel.loadNextPage()
    }

    Scaffold(
        topBar = {
            if (selection.active) {
                SelectionTopBar(count = selection.keys.size, onCancel = selection::clear) {
                    LibrarySelectionActions(
                        records = selectedRecords,
                        onFinished = selection::clear,
                        onLibraryChanged = viewModel::loadMembers,
                        primary = {
                            if (viewModel.canChooseCover) {
                                IconButton(onClick = {
                                    viewModel.removeFromAlbum(selectedRecords)
                                    selection.clear()
                                }) {
                                    Icon(
                                        Icons.Outlined.RemoveCircleOutline,
                                        contentDescription = stringResource(R.string.selection_remove_from_album)
                                    )
                                }
                            }
                        },
                        menu = { dismiss ->
                            val only = selectedRecords.singleOrNull()
                            if (viewModel.canChooseCover && only != null) {
                                DropdownMenuItem(
                                    text = { Text(stringResource(R.string.album_use_as_cover)) },
                                    leadingIcon = { Icon(Icons.Outlined.Image, contentDescription = null) },
                                    onClick = {
                                        dismiss()
                                        viewModel.useAsCover(only)
                                        selection.clear()
                                    }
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
                            text = uiState.collectionName,
                            fontSize = 18.sp,
                            fontWeight = FontWeight.Bold
                        )
                        Text(
                            text = countPluralResource(R.plurals.common_media_count, uiState.totalRecords, uiState.totalRecords),
                            fontSize = 12.sp,
                            color = IrisTextSoft
                        )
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
                    if (viewModel.canChooseCover) {
                        IconButton(onClick = { menuOpen = true }) {
                            Icon(Icons.Default.MoreVert, contentDescription = stringResource(R.string.selection_more))
                        }
                        DropdownMenu(expanded = menuOpen, onDismissRequest = { menuOpen = false }) {
                            DropdownMenuItem(
                                text = { Text(stringResource(R.string.album_rename)) },
                                onClick = { menuOpen = false; renaming = true },
                            )
                            DropdownMenuItem(
                                text = { Text(stringResource(R.string.album_delete)) },
                                onClick = { menuOpen = false; confirmingDelete = true },
                            )
                        }
                    }
                    IconButton(onClick = { viewModel.loadMembers() }) {
                        Icon(imageVector = Icons.Default.Refresh, contentDescription = stringResource(R.string.common_refresh))
                    }
                },
                colors = TopAppBarDefaults.topAppBarColors(containerColor = IrisBackground)
            )
        },
        containerColor = IrisBackground
    ) { paddingValues ->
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

            uiState.showsErrorScreen -> {
                EmptyState(
                    title = stringResource(R.string.collection_error_load),
                    message = uiState.error ?: "",
                    actionLabel = stringResource(R.string.common_retry),
                    onAction = { viewModel.loadMembers() },
                    modifier = Modifier.padding(paddingValues)
                )
            }

            uiState.members.isEmpty() -> {
                EmptyState(
                    title = stringResource(R.string.collection_empty_title),
                    message = stringResource(R.string.collection_empty_message),
                    modifier = Modifier.padding(paddingValues)
                )
            }

            else -> {
                LazyVerticalGrid(
                    state = gridState,
                    columns = GridCells.Adaptive(110.dp),
                    contentPadding = PaddingValues(8.dp),
                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                    verticalArrangement = Arrangement.spacedBy(6.dp),
                    modifier = Modifier
                        .fillMaxSize()
                        .padding(paddingValues)
                ) {
                    items(
                        items = uiState.members,
                        key = { it.index }
                    ) { record ->
                        val selectable = record.dbId != null
                        MediaCard(
                            record = record,
                            performanceMonitor = viewModel.performanceMonitor,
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
                    if (uiState.error != null) {
                        item(key = "retry-more", span = { GridItemSpan(maxLineSpan) }) {
                            TextButton(onClick = viewModel::loadNextPage) { Text(stringResource(R.string.common_retry)) }
                        }
                    }
                    if (uiState.isLoadingMore) {
                        item(key = "loading-more") {
                            Box(
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .aspectRatio(1f),
                                contentAlignment = Alignment.Center
                            ) {
                                CircularProgressIndicator(color = IrisAccent)
                            }
                        }
                    }
                }
            }
        }
    }
}
