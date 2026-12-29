package com.iris.app.ui.screens.search

import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Matrix
import android.media.ExifInterface
import android.net.Uri
import android.provider.OpenableColumns
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.PickVisualMediaRequest
import androidx.activity.result.contract.ActivityResultContracts
import androidx.annotation.StringRes
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.grid.GridCells
import androidx.compose.foundation.lazy.grid.GridItemSpan
import androidx.compose.foundation.lazy.grid.LazyVerticalGrid
import androidx.compose.foundation.lazy.grid.items
import androidx.compose.foundation.lazy.grid.rememberLazyGridState
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Casino
import androidx.compose.material.icons.filled.Clear
import androidx.compose.material.icons.filled.Search
import androidx.compose.material.icons.outlined.AutoAwesome
import androidx.compose.material.icons.outlined.Face
import androidx.compose.material.icons.outlined.ImageSearch
import androidx.compose.material.icons.outlined.Search
import androidx.compose.material3.AssistChip
import androidx.compose.material3.AssistChipDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilledTonalButton
import androidx.compose.material3.FilterChip
import androidx.compose.material3.FilterChipDefaults
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.OutlinedTextFieldDefaults
import androidx.compose.material3.Scaffold
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.SnackbarHostState
import androidx.compose.material3.Surface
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
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshotFlow
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.onFocusChanged
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.iris.app.R
import com.iris.app.data.model.SearchFilters
import com.iris.app.ui.components.EmptyState
import com.iris.app.ui.components.LibrarySelectionActions
import com.iris.app.ui.components.MediaCard
import com.iris.app.ui.components.SelectionTopBar
import com.iris.app.ui.components.rememberMediaOrigins
import com.iris.app.ui.components.rememberSelection
import com.iris.app.ui.screens.gallery.GalleryMediaType
import com.iris.app.ui.text.countPluralResource
import com.iris.app.ui.theme.IrisAccent
import com.iris.app.ui.theme.IrisBackground
import com.iris.app.ui.theme.IrisOnAccent
import com.iris.app.ui.theme.IrisSurface
import com.iris.app.ui.theme.IrisSurfaceBright
import com.iris.app.ui.theme.IrisText
import com.iris.app.ui.theme.IrisTextMuted
import com.iris.app.ui.theme.IrisTextSoft
import java.io.ByteArrayOutputStream
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.distinctUntilChanged
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

@OptIn(ExperimentalMaterial3Api::class, ExperimentalLayoutApi::class)
@Composable
fun SearchScreen(
    viewModel: SearchViewModel,
    onMediaClick: (Int) -> Unit,
    onDeviceMediaClick: (String) -> Unit = {},
) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val snackbarHostState = remember { SnackbarHostState() }
    val origins = rememberMediaOrigins()
    val uiState by viewModel.uiState.collectAsStateWithLifecycle()
    val focusManager = LocalFocusManager.current
    val imageReadError = stringResource(R.string.search_error_image_read)

    var pendingVisualKind by remember { mutableStateOf<VisualSearchKind?>(null) }
    val mediaPicker = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.PickVisualMedia()
    ) { uri ->
        val kind = pendingVisualKind
        pendingVisualKind = null
        if (uri == null || kind == null) return@rememberLauncherForActivityResult
        scope.launch {
            val picked = withContext(Dispatchers.IO) { readPickerImage(context, uri) }
            if (picked == null) {
                snackbarHostState.showSnackbar(imageReadError)
                return@launch
            }
            when (kind) {
                VisualSearchKind.IMAGE -> viewModel.searchByImage(picked.bytes, picked.filename, picked.mimeType)
                VisualSearchKind.FACE -> viewModel.searchByFace(picked.bytes, picked.filename, picked.mimeType)
            }
        }
    }

    fun launchVisualPicker(kind: VisualSearchKind) {
        focusManager.clearFocus()
        pendingVisualKind = kind
        mediaPicker.launch(PickVisualMediaRequest(ActivityResultContracts.PickVisualMedia.ImageOnly))
    }

    // Results chosen with a long press, by record index (covers primary + close-in-meaning).
    val selection = rememberSelection<Int>()
    val selectedRecords = remember(selection.keys, uiState.results, uiState.closeInMeaning) {
        uiState.allResults.filter { it.index in selection.keys && it.dbId != null }
    }

    // A new answer starts at its top; coming back from a photo keeps the place.
    val gridState = rememberLazyGridState()
    var answerShown by rememberSaveable { mutableIntStateOf(0) }
    LaunchedEffect(uiState.answer) {
        if (answerShown != uiState.answer) {
            answerShown = uiState.answer
            gridState.scrollToItem(0)
        }
    }
    LaunchedEffect(gridState) {
        snapshotFlow {
            val layout = gridState.layoutInfo
            val last = layout.visibleItemsInfo.lastOrNull()?.index ?: -1
            last >= 0 && last >= layout.totalItemsCount - LOAD_MORE_AHEAD
        }.distinctUntilChanged().collect { nearEnd -> if (nearEnd) viewModel.loadMore() }
    }
    LaunchedEffect(uiState.canLoadMore, uiState.isLoadingMore) {
        // More arrived and the end is still near: the flow above saw no change.
        val layout = gridState.layoutInfo
        val last = layout.visibleItemsInfo.lastOrNull()?.index ?: return@LaunchedEffect
        if (uiState.canLoadMore && !uiState.isLoadingMore && last >= layout.totalItemsCount - LOAD_MORE_AHEAD) {
            viewModel.loadMore()
        }
    }

    Scaffold(
        snackbarHost = { SnackbarHost(snackbarHostState) },
        topBar = {
            if (selection.active) {
                SelectionTopBar(count = selection.keys.size, onCancel = selection::clear) {
                    val chosen = selectedRecords.map { it.index }.toSet()
                    LibrarySelectionActions(
                        records = selectedRecords,
                        onFinished = selection::clear,
                        onLibraryChanged = { viewModel.dropResults(chosen) },
                    )
                }
                return@Scaffold
            }
            TopAppBar(
                title = {
                    Text(
                        text = stringResource(R.string.search_title),
                        fontSize = 20.sp,
                        fontWeight = FontWeight.Bold
                    )
                },
                actions = {
                    if (uiState.capabilities.imageSearch) {
                        IconButton(onClick = { launchVisualPicker(VisualSearchKind.IMAGE) }) {
                            Icon(
                                imageVector = Icons.Outlined.ImageSearch,
                                contentDescription = stringResource(R.string.search_by_image),
                                tint = IrisTextSoft
                            )
                        }
                    }
                    if (uiState.capabilities.faceSearch) {
                        IconButton(onClick = { launchVisualPicker(VisualSearchKind.FACE) }) {
                            Icon(
                                imageVector = Icons.Outlined.Face,
                                contentDescription = stringResource(R.string.search_by_face),
                                tint = IrisTextSoft
                            )
                        }
                    }
                    IconButton(onClick = {
                        focusManager.clearFocus()
                        viewModel.searchRandom()
                    }) {
                        Icon(
                            imageVector = Icons.Default.Casino,
                            contentDescription = stringResource(R.string.search_random),
                            tint = IrisAccent
                        )
                    }
                },
                colors = TopAppBarDefaults.topAppBarColors(containerColor = IrisBackground)
            )
        },
        containerColor = IrisBackground
    ) { paddingValues ->
        Column(
            modifier = Modifier
                .fillMaxSize()
                .padding(paddingValues)
        ) {
            // Pill search input field
            OutlinedTextField(
                value = uiState.query,
                onValueChange = { viewModel.onQueryChange(it) },
                placeholder = {
                    Text(
                        text = stringResource(uiState.mode.placeholderRes()),
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis,
                    )
                },
                leadingIcon = {
                    Icon(imageVector = Icons.Default.Search, contentDescription = null)
                },
                trailingIcon = {
                    if (uiState.query.isNotEmpty()) {
                        IconButton(onClick = { viewModel.onQueryChange("") }) {
                            Icon(
                                imageVector = Icons.Default.Clear,
                                contentDescription = stringResource(R.string.common_clear)
                            )
                        }
                    }
                },
                singleLine = true,
                keyboardOptions = KeyboardOptions(imeAction = ImeAction.Search),
                keyboardActions = KeyboardActions(onSearch = {
                    focusManager.clearFocus()
                    viewModel.performSearch()
                }),
                shape = RoundedCornerShape(24.dp),
                colors = OutlinedTextFieldDefaults.colors(
                    focusedContainerColor = IrisSurface,
                    unfocusedContainerColor = IrisSurface,
                    focusedBorderColor = IrisAccent,
                    unfocusedBorderColor = IrisSurfaceBright
                ),
                modifier = Modifier
                    .fillMaxWidth()
                    .onFocusChanged { if (it.isFocused) viewModel.onSearchFocused() }
                    .padding(horizontal = 12.dp, vertical = 6.dp)
            )

            // Search mode chips (matches web's Quick / Complete / Scene / Iris's notes / Written / Filename)
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .horizontalScroll(rememberScrollState())
                    .padding(horizontal = 12.dp),
                horizontalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                SearchMode.entries.forEach { mode ->
                    val available = mode.isAvailable(uiState.capabilities)
                    val selected = uiState.mode == mode && uiState.visualSearch == null
                    FilterChip(
                        selected = selected,
                        enabled = available,
                        onClick = { viewModel.setMode(mode) },
                        label = {
                            Text(
                                text = stringResource(mode.labelRes()),
                                fontWeight = if (selected) FontWeight.SemiBold else FontWeight.Normal,
                            )
                        },
                        colors = FilterChipDefaults.filterChipColors(
                            selectedContainerColor = IrisAccent,
                            selectedLabelColor = IrisOnAccent,
                        )
                    )
                }
            }

            if (uiState.visualSearch == null) {
                Text(
                    text = stringResource(uiState.mode.hintRes()),
                    fontSize = 11.sp,
                    lineHeight = 15.sp,
                    color = IrisTextMuted,
                    maxLines = if (uiState.hasSearched) 1 else 2,
                    overflow = TextOverflow.Ellipsis,
                    modifier = Modifier.padding(horizontal = 16.dp, vertical = 2.dp)
                )
            }

            // Filters (period, place, origin, person) and media type chips
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .horizontalScroll(rememberScrollState())
                    .padding(horizontal = 12.dp, vertical = 2.dp),
                horizontalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                SearchFiltersButton(activeCount = uiState.filters.activeCount, onClick = viewModel::openFilterPanel)
                GalleryMediaType.entries.forEach { type ->
                    FilterChip(
                        selected = uiState.mediaType == type.value,
                        onClick = { viewModel.setMediaType(type.value) },
                        label = { Text(stringResource(type.label)) },
                        colors = FilterChipDefaults.filterChipColors(
                            selectedContainerColor = IrisSurfaceBright,
                            selectedLabelColor = IrisText,
                        )
                    )
                }
            }

            ActiveFilterChips(filters = uiState.filters, onChange = viewModel::applyFilters)

            // Active image/face search banner
            uiState.visualSearch?.let { visual ->
                Surface(
                    shape = RoundedCornerShape(12.dp),
                    color = IrisSurface,
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(horizontal = 12.dp, vertical = 4.dp)
                ) {
                    Row(
                        modifier = Modifier.padding(horizontal = 12.dp, vertical = 6.dp),
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Icon(
                            imageVector = if (visual.kind == VisualSearchKind.FACE) {
                                Icons.Outlined.Face
                            } else {
                                Icons.Outlined.ImageSearch
                            },
                            contentDescription = null,
                            tint = IrisAccent,
                            modifier = Modifier.size(18.dp)
                        )
                        Spacer(modifier = Modifier.width(8.dp))
                        val kindLabel = stringResource(
                            if (visual.kind == VisualSearchKind.FACE) {
                                R.string.search_visual_face_label
                            } else {
                                R.string.search_visual_image_label
                            }
                        )
                        Text(
                            text = if (visual.label.isNotBlank()) "$kindLabel · ${visual.label}" else kindLabel,
                            fontSize = 13.sp,
                            color = IrisText,
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis,
                            modifier = Modifier.weight(1f)
                        )
                        IconButton(
                            onClick = { viewModel.clearVisualSearch() },
                            modifier = Modifier.size(32.dp)
                        ) {
                            Icon(
                                imageVector = Icons.Default.Clear,
                                contentDescription = stringResource(R.string.common_clear),
                                tint = IrisTextSoft,
                                modifier = Modifier.size(18.dp)
                            )
                        }
                    }
                }
            }

            uiState.phoneOnly?.let { coverage ->
                Column(modifier = Modifier.padding(horizontal = 16.dp, vertical = 4.dp)) {
                    Text(
                        text = stringResource(R.string.search_phone_only),
                        fontSize = 13.sp,
                        fontWeight = FontWeight.SemiBold,
                        color = IrisText,
                    )
                    if (!coverage.complete) {
                        Text(
                            text = stringResource(R.string.search_phone_text_progress, coverage.read, coverage.total),
                            fontSize = 12.sp,
                            color = IrisTextSoft,
                        )
                    }
                }
            }

            // Results count + optional "search also by what the photo shows" CTA
            val hasResults = uiState.results.isNotEmpty() || uiState.closeInMeaning.isNotEmpty()
            Box(modifier = Modifier.fillMaxWidth().height(2.dp)) {
                if (uiState.isSearching && hasResults) {
                    LinearProgressIndicator(
                        color = IrisAccent,
                        trackColor = IrisSurface,
                        modifier = Modifier.fillMaxSize()
                    )
                }
            }
            if (uiState.wordsMeanwhile || uiState.contentUnanswered) {
                Text(
                    text = stringResource(
                        if (uiState.wordsMeanwhile) R.string.search_words_meanwhile
                        else R.string.search_content_unanswered
                    ),
                    fontSize = 12.sp,
                    lineHeight = 16.sp,
                    color = IrisTextSoft,
                    modifier = Modifier.padding(horizontal = 16.dp, vertical = 2.dp)
                )
            }
            if (hasResults) {
                val countText = countPluralResource(R.plurals.search_result_count, uiState.total, uiState.total)
                val modeSuffix = uiState.activeResultMode?.let { " · ${stringResource(it.labelRes())}" }.orEmpty()
                val moreSuffix = if (uiState.canLoadMore) " · ${stringResource(R.string.search_more_below)}" else ""
                val untranslatedSuffix = if (uiState.untranslated) {
                    " · ${stringResource(R.string.search_untranslated)}"
                } else {
                    ""
                }
                Text(
                    text = if (uiState.isSearching && !uiState.wordsMeanwhile) {
                        stringResource(R.string.search_loading)
                    } else {
                        "$countText$modeSuffix$untranslatedSuffix$moreSuffix"
                    },
                    fontSize = 12.sp,
                    color = IrisTextSoft,
                    modifier = Modifier.padding(horizontal = 16.dp, vertical = 4.dp)
                )
                if (uiState.offerPhotoSearch) {
                    AssistChip(
                        onClick = { viewModel.searchAlsoByPhoto() },
                        label = { Text(stringResource(R.string.search_photo_too), fontSize = 12.sp) },
                        leadingIcon = {
                            Icon(
                                imageVector = Icons.Outlined.AutoAwesome,
                                contentDescription = null,
                                modifier = Modifier.size(16.dp),
                                tint = IrisAccent,
                            )
                        },
                        colors = AssistChipDefaults.assistChipColors(
                            containerColor = IrisSurface,
                            labelColor = IrisText,
                        ),
                        modifier = Modifier.padding(horizontal = 12.dp, vertical = 2.dp)
                    )
                }
            }

            if (uiState.showFilterPanel) {
                SearchFiltersSheet(
                    current = uiState.filters,
                    facets = uiState.facets,
                    persons = uiState.persons,
                    albums = uiState.albums,
                    onApply = viewModel::applyFilters,
                    onDismiss = viewModel::closeFilterPanel
                )
            }

            // Results area
            when {
                uiState.isSearching && !hasResults -> {
                    Box(
                        modifier = Modifier.fillMaxSize(),
                        contentAlignment = Alignment.Center
                    ) {
                        Column(horizontalAlignment = Alignment.CenterHorizontally) {
                            CircularProgressIndicator(color = IrisAccent)
                            Spacer(modifier = Modifier.height(12.dp))
                            Text(
                                text = stringResource(
                                    if (uiState.visualSearch != null) R.string.search_loading_visual
                                    else R.string.search_loading
                                ),
                                color = IrisTextSoft,
                                fontSize = 14.sp
                            )
                        }
                    }
                }

                uiState.error != null -> {
                    EmptyState(
                        title = stringResource(R.string.search_failed),
                        message = uiState.error ?: "",
                        actionLabel = stringResource(R.string.common_retry),
                        onAction = { viewModel.performSearch() }
                    )
                }

                !uiState.hasSearched -> {
                    SearchEmptyLanding(
                        canImageSearch = uiState.capabilities.imageSearch,
                        canFaceSearch = uiState.capabilities.faceSearch,
                        onPickImage = { launchVisualPicker(VisualSearchKind.IMAGE) },
                        onPickFace = { launchVisualPicker(VisualSearchKind.FACE) },
                        onRandom = { viewModel.searchRandom() },
                    )
                }

                uiState.results.isEmpty() && uiState.closeInMeaning.isEmpty() -> {
                    if (uiState.offerPhotoSearch) {
                        Box(
                            modifier = Modifier
                                .fillMaxSize()
                                .padding(horizontal = 24.dp),
                            contentAlignment = Alignment.Center
                        ) {
                            Column(
                                horizontalAlignment = Alignment.CenterHorizontally,
                                verticalArrangement = Arrangement.spacedBy(10.dp)
                            ) {
                                Text(
                                    text = stringResource(R.string.search_no_results_title),
                                    fontSize = 18.sp,
                                    fontWeight = FontWeight.SemiBold,
                                    color = IrisText,
                                    textAlign = TextAlign.Center
                                )
                                Text(
                                    text = stringResource(R.string.search_no_results_message, uiState.query),
                                    fontSize = 14.sp,
                                    color = IrisTextSoft,
                                    textAlign = TextAlign.Center
                                )
                                Spacer(modifier = Modifier.height(4.dp))
                                FilledTonalButton(onClick = { viewModel.searchAlsoByPhoto() }) {
                                    Icon(
                                        imageVector = Icons.Outlined.AutoAwesome,
                                        contentDescription = null,
                                        modifier = Modifier.size(18.dp)
                                    )
                                    Spacer(modifier = Modifier.width(8.dp))
                                    Text(stringResource(R.string.search_photo_too))
                                }
                                TextButton(onClick = { viewModel.onQueryChange("") }) {
                                    Text(stringResource(R.string.common_clear_search))
                                }
                            }
                        }
                    } else {
                        EmptyState(
                            title = stringResource(R.string.search_no_results_title),
                            message = when {
                                uiState.visualSearch != null -> stringResource(R.string.search_no_results_visual)
                                uiState.query.isBlank() -> stringResource(R.string.search_no_results_filters)
                                else -> stringResource(R.string.search_no_results_message, uiState.query)
                            },
                            actionLabel = stringResource(R.string.common_clear_search),
                            onAction = {
                                when {
                                    uiState.visualSearch != null -> viewModel.clearVisualSearch()
                                    uiState.query.isBlank() -> viewModel.applyFilters(SearchFilters())
                                    else -> viewModel.onQueryChange("")
                                }
                            }
                        )
                    }
                }

                else -> {
                    LazyVerticalGrid(
                        state = gridState,
                        columns = GridCells.Adaptive(110.dp),
                        contentPadding = PaddingValues(8.dp),
                        horizontalArrangement = Arrangement.spacedBy(6.dp),
                        verticalArrangement = Arrangement.spacedBy(6.dp),
                        modifier = Modifier.fillMaxSize()
                    ) {
                        items(
                            items = uiState.results,
                            key = { record -> record.index }
                        ) { record ->
                            val selectable = record.dbId != null
                            MediaCard(
                                record = record,
                                origin = origins?.originOf(record.contentHash),
                                onClick = {
                                    when {
                                        selection.active -> if (selectable) selection.toggle(record.index)
                                        record.deviceUri != null -> onDeviceMediaClick(record.deviceUri)
                                        else -> onMediaClick(record.index)
                                    }
                                },
                                onLongClick = if (selectable) {
                                    { selection.toggle(record.index) }
                                } else null,
                                selected = if (selection.active && selectable) record.index in selection.keys else null,
                            )
                        }

                        if (uiState.isLoadingMore) {
                            item(key = "loading_more", span = { GridItemSpan(maxLineSpan) }) {
                                Box(
                                    modifier = Modifier.fillMaxWidth().padding(12.dp),
                                    contentAlignment = Alignment.Center
                                ) {
                                    CircularProgressIndicator(color = IrisAccent, modifier = Modifier.size(24.dp))
                                }
                            }
                        }

                        if (uiState.closeInMeaning.isNotEmpty()) {
                            item(
                                key = "close_in_meaning_header",
                                span = { GridItemSpan(maxLineSpan) }
                            ) {
                                Column(
                                    modifier = Modifier
                                        .fillMaxWidth()
                                        .padding(top = 12.dp, bottom = 4.dp, start = 4.dp, end = 4.dp)
                                ) {
                                    Text(
                                        text = stringResource(R.string.search_also_close),
                                        fontSize = 14.sp,
                                        fontWeight = FontWeight.SemiBold,
                                        color = IrisText
                                    )
                                    Text(
                                        text = stringResource(R.string.search_also_close_hint),
                                        fontSize = 12.sp,
                                        color = IrisTextMuted
                                    )
                                }
                            }
                            items(
                                items = uiState.closeInMeaning,
                                key = { record -> "close_${record.index}" }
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
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun SearchEmptyLanding(
    canImageSearch: Boolean,
    canFaceSearch: Boolean,
    onPickImage: () -> Unit,
    onPickFace: () -> Unit,
    onRandom: () -> Unit,
) {
    Box(
        modifier = Modifier
            .fillMaxSize()
            .padding(horizontal = 24.dp),
        contentAlignment = Alignment.Center
    ) {
        Column(
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.spacedBy(10.dp)
        ) {
            Icon(
                imageVector = Icons.Outlined.Search,
                contentDescription = null,
                tint = IrisTextMuted,
                modifier = Modifier.size(48.dp)
            )
            Text(
                text = stringResource(R.string.search_empty_title),
                fontSize = 18.sp,
                fontWeight = FontWeight.SemiBold,
                color = IrisText,
                textAlign = TextAlign.Center
            )
            Text(
                text = stringResource(R.string.search_empty_message),
                fontSize = 14.sp,
                color = IrisTextSoft,
                textAlign = TextAlign.Center
            )
            Spacer(modifier = Modifier.height(4.dp))
            FlowRow(
                horizontalArrangement = Arrangement.spacedBy(8.dp, Alignment.CenterHorizontally),
                verticalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                if (canImageSearch) {
                    AssistChip(
                        onClick = onPickImage,
                        label = { Text(stringResource(R.string.search_use_image)) },
                        leadingIcon = {
                            Icon(
                                imageVector = Icons.Outlined.ImageSearch,
                                contentDescription = null,
                                modifier = Modifier.size(18.dp),
                                tint = IrisAccent,
                            )
                        },
                        colors = AssistChipDefaults.assistChipColors(containerColor = IrisSurface),
                    )
                }
                if (canFaceSearch) {
                    AssistChip(
                        onClick = onPickFace,
                        label = { Text(stringResource(R.string.search_by_face)) },
                        leadingIcon = {
                            Icon(
                                imageVector = Icons.Outlined.Face,
                                contentDescription = null,
                                modifier = Modifier.size(18.dp),
                                tint = IrisAccent,
                            )
                        },
                        colors = AssistChipDefaults.assistChipColors(containerColor = IrisSurface),
                    )
                }
                AssistChip(
                    onClick = onRandom,
                    label = { Text(stringResource(R.string.search_see_random)) },
                    leadingIcon = {
                        Icon(
                            imageVector = Icons.Default.Casino,
                            contentDescription = null,
                            modifier = Modifier.size(18.dp),
                            tint = IrisAccent,
                        )
                    },
                    colors = AssistChipDefaults.assistChipColors(containerColor = IrisSurface),
                )
            }
        }
    }
}

@StringRes
private fun SearchMode.labelRes(): Int = when (this) {
    SearchMode.QUICK -> R.string.search_mode_quick
    SearchMode.COMPLETE -> R.string.search_mode_complete
    SearchMode.SCENE -> R.string.search_mode_scene
    SearchMode.DESCRIPTION -> R.string.search_mode_description
    SearchMode.WRITTEN -> R.string.search_mode_written
    SearchMode.FILENAME -> R.string.search_mode_filename
}

@StringRes
private fun SearchMode.hintRes(): Int = when (this) {
    SearchMode.QUICK -> R.string.search_mode_quick_hint
    SearchMode.COMPLETE -> R.string.search_mode_complete_hint
    SearchMode.SCENE -> R.string.search_mode_scene_hint
    SearchMode.DESCRIPTION -> R.string.search_mode_description_hint
    SearchMode.WRITTEN -> R.string.search_mode_written_hint
    SearchMode.FILENAME -> R.string.search_mode_filename_hint
}

@StringRes
private fun SearchMode.placeholderRes(): Int = when (this) {
    SearchMode.WRITTEN -> R.string.search_placeholder_written
    SearchMode.FILENAME -> R.string.search_placeholder_filename
    SearchMode.QUICK, SearchMode.COMPLETE, SearchMode.SCENE, SearchMode.DESCRIPTION ->
        R.string.search_placeholder_general
}

private data class PickedImage(
    val bytes: ByteArray,
    val filename: String,
    val mimeType: String,
)

/** Items from the end of the grid at which more results are asked for. */
private const val LOAD_MORE_AHEAD = 18

private const val DIRECT_UPLOAD_MAX_BYTES = 1_500_000
private const val MAX_VISUAL_SEARCH_DIMENSION = 1600
private const val MAX_RAW_FALLBACK_BYTES = 10_000_000

/**
 * Reads an image chosen from the photo picker for visual/face search.
 * Small files are uploaded as-is (preserving EXIF orientation); large camera photos
 * are downscaled to <= 1600 px with EXIF rotation applied so uploads stay fast on mobile.
 */
private fun readPickerImage(context: Context, uri: Uri): PickedImage? {
    val resolver = context.contentResolver
    val mimeType = resolver.getType(uri)?.takeIf { it.startsWith("image/") } ?: "image/jpeg"
    val filename = queryDisplayName(context, uri) ?: "query.jpg"

    val rawBytes = runCatching {
        resolver.openInputStream(uri)?.use { stream ->
            val out = ByteArrayOutputStream()
            val buf = ByteArray(16 * 1024)
            var total = 0
            while (true) {
                val read = stream.read(buf)
                if (read <= 0) break
                total += read
                if (total > MAX_RAW_FALLBACK_BYTES) break
                out.write(buf, 0, read)
            }
            out.toByteArray()
        }
    }.getOrNull()

    if (rawBytes != null && rawBytes.isNotEmpty() && rawBytes.size <= DIRECT_UPLOAD_MAX_BYTES) {
        return PickedImage(rawBytes, filename, mimeType)
    }

    val downscaled = runCatching {
        val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        resolver.openInputStream(uri)?.use { BitmapFactory.decodeStream(it, null, bounds) }
        val maxSide = maxOf(bounds.outWidth, bounds.outHeight)
        var sampleSize = 1
        while (maxSide / (sampleSize * 2) >= MAX_VISUAL_SEARCH_DIMENSION) {
            sampleSize *= 2
        }
        val decodeOpts = BitmapFactory.Options().apply { inSampleSize = sampleSize }
        val decoded = resolver.openInputStream(uri)?.use { BitmapFactory.decodeStream(it, null, decodeOpts) }
            ?: return@runCatching null
        val orientation = resolver.openInputStream(uri)?.use {
            ExifInterface(it).getAttributeInt(
                ExifInterface.TAG_ORIENTATION,
                ExifInterface.ORIENTATION_NORMAL
            )
        } ?: ExifInterface.ORIENTATION_NORMAL
        val rotated = applyExifOrientation(decoded, orientation)
        val out = ByteArrayOutputStream()
        rotated.compress(Bitmap.CompressFormat.JPEG, 85, out)
        if (rotated !== decoded) rotated.recycle()
        decoded.recycle()
        out.toByteArray()
    }.getOrNull()

    if (downscaled != null && downscaled.isNotEmpty()) {
        val jpgName = filename.substringBeforeLast('.') + ".jpg"
        return PickedImage(downscaled, jpgName, "image/jpeg")
    }

    return rawBytes?.takeIf { it.isNotEmpty() }?.let { PickedImage(it, filename, mimeType) }
}

private fun queryDisplayName(context: Context, uri: Uri): String? = runCatching {
    context.contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { cursor ->
        if (cursor.moveToFirst()) cursor.getString(0)?.takeIf { it.isNotBlank() } else null
    }
}.getOrNull()

private fun applyExifOrientation(bitmap: Bitmap, orientation: Int): Bitmap {
    val matrix = Matrix()
    when (orientation) {
        ExifInterface.ORIENTATION_ROTATE_90 -> matrix.postRotate(90f)
        ExifInterface.ORIENTATION_ROTATE_180 -> matrix.postRotate(180f)
        ExifInterface.ORIENTATION_ROTATE_270 -> matrix.postRotate(270f)
        ExifInterface.ORIENTATION_FLIP_HORIZONTAL -> matrix.postScale(-1f, 1f)
        ExifInterface.ORIENTATION_FLIP_VERTICAL -> matrix.postScale(1f, -1f)
        ExifInterface.ORIENTATION_TRANSPOSE -> {
            matrix.postRotate(90f)
            matrix.postScale(-1f, 1f)
        }
        ExifInterface.ORIENTATION_TRANSVERSE -> {
            matrix.postRotate(270f)
            matrix.postScale(-1f, 1f)
        }
        else -> return bitmap
    }
    return Bitmap.createBitmap(bitmap, 0, 0, bitmap.width, bitmap.height, matrix, true)
}
