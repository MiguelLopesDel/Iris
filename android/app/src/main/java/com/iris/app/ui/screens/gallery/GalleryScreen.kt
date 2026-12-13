package com.iris.app.ui.screens.gallery

import android.Manifest
import android.os.Build
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.foundation.background
import androidx.compose.foundation.gestures.awaitEachGesture
import androidx.compose.foundation.gestures.calculateZoom
import androidx.compose.foundation.gestures.detectDragGestures
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.grid.GridCells
import androidx.compose.foundation.lazy.grid.GridItemSpan
import androidx.compose.foundation.lazy.grid.LazyGridState
import androidx.compose.foundation.lazy.grid.LazyVerticalGrid
import androidx.compose.foundation.lazy.grid.items
import androidx.compose.foundation.lazy.grid.rememberLazyGridState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.ui.res.stringResource
import com.iris.app.IrisApplication
import com.iris.app.R
import androidx.compose.material.icons.filled.Add
import androidx.compose.material.icons.filled.ArrowUpward
import androidx.activity.compose.BackHandler
import androidx.compose.material.icons.filled.Close
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.testTag
import com.iris.app.ui.text.appString
import androidx.compose.material.icons.filled.Lock
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material.icons.outlined.PhotoLibrary
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ElevatedButton
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.material3.pulltorefresh.PullToRefreshBox
import androidx.annotation.StringRes
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.SideEffect
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.repeatOnLifecycle
import androidx.compose.runtime.derivedStateOf
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.runtime.withFrameNanos
import androidx.compose.runtime.snapshotFlow
import com.iris.app.ui.components.rememberImagePrefetcher
import kotlinx.coroutines.flow.distinctUntilChanged
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.composed
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.layout.onSizeChanged
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.IntOffset
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.CloudConnectionState
import com.iris.app.ui.components.EmptyState
import com.iris.app.ui.components.CloudSyncNotice
import com.iris.app.data.sync.MediaRecognitionWorker
import com.iris.app.ui.components.LibrarySelectionActions
import com.iris.app.ui.components.MediaCard
import com.iris.app.ui.components.SelectionTopBar
import com.iris.app.ui.theme.IrisOnAccent
import com.iris.app.ui.theme.IrisAccent
import com.iris.app.ui.theme.IrisBackground
import com.iris.app.ui.theme.IrisSurface
import java.time.Instant
import java.time.LocalDate
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.util.Locale
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlin.math.roundToInt

const val GALLERY_GRID_TAG = "gallery-grid"
const val GALLERY_BACK_TO_NEWEST_TAG = "gallery-back-to-newest"

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun GalleryScreen(
    viewModel: GalleryViewModel,
    onMediaClick: (Int) -> Unit,
    onDeviceMediaClick: (String) -> Unit = {},
    onBackupClick: () -> Unit,
    onLoginClick: () -> Unit = {},
    onMemoryClick: (records: List<com.iris.app.data.model.MediaRecord>, index: Int) -> Unit = { _, index -> onMediaClick(index) }
) {
    val uiState by viewModel.uiState.collectAsStateWithLifecycle()
    val appUpdates = remember { IrisApplication.instance.appUpdates }
    val appUpdate by appUpdates.available.collectAsStateWithLifecycle()
    val compat by com.iris.app.data.remote.ServerCompat.state.collectAsStateWithLifecycle()
    val updateScope = rememberCoroutineScope()
    val gridState = rememberLazyGridState()
    val signedOutText = signedOutMessage(uiState.serverReplaced, uiState.serverNeedsSetup)
    // While the server waits for its first account, notice it being created
    // without a restart; only while the gallery is on screen.
    val waitingForServerSetup = !uiState.isDeviceLoggedIn && uiState.serverNeedsSetup
    val lifecycleOwner = androidx.lifecycle.compose.LocalLifecycleOwner.current
    LaunchedEffect(waitingForServerSetup) {
        if (!waitingForServerSetup) return@LaunchedEffect
        lifecycleOwner.repeatOnLifecycle(androidx.lifecycle.Lifecycle.State.RESUMED) {
            while (true) {
                delay(SETUP_RECHECK_MILLIS)
                viewModel.recheckServerSetup()
            }
        }
    }
    val mediaPermissionLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions()
    ) {
        viewModel.onDeviceMediaPermission()
    }
    val requestedMediaPermissions = remember {
        com.iris.app.ui.screens.sync.mediaPermissionsForSdk(Build.VERSION.SDK_INT)
    }
    // Installs from before ACCESS_MEDIA_LOCATION was requested already hold the
    // media permission; ask for the location one alone so new uploads keep GPS.
    val galleryContext = androidx.compose.ui.platform.LocalContext.current
    val mediaLocationLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { }
    LaunchedEffect(Unit) {
        val mediaGranted = com.iris.app.ui.screens.sync.currentMediaLibraryAccess(galleryContext) !=
            com.iris.app.ui.screens.sync.MediaLibraryAccess.DENIED
        if (Build.VERSION.SDK_INT >= 29 && mediaGranted &&
            !com.iris.app.data.sync.MediaLocationAccess.granted(galleryContext)
        ) {
            mediaLocationLauncher.launch(Manifest.permission.ACCESS_MEDIA_LOCATION)
        }
    }
    // The real cost of a denser grid was the server generating thumbnails
    // synchronously on the FastAPI event loop on a cache miss (fixed
    // server-side: server.py now runs that in a threadpool). 3 is a normal
    // Google-Photos-ish default; pinch still goes denser or coarser.
    var columnCount by rememberSaveable { mutableIntStateOf(3) }

    // Infinite scroll trigger when reaching near the end
    val shouldLoadMore by remember {
        derivedStateOf {
            val totalItems = gridState.layoutInfo.totalItemsCount
            val visible = gridState.layoutInfo.visibleItemsInfo
            val lastVisibleIndex = visible.lastOrNull()?.index ?: 0
            // About two screens before the end, so a fling lands on loaded
            // items; a fixed few rows exposed server latency on every scroll.
            GridPrefetch.shouldLoadMore(lastVisibleIndex, visible.size, totalItems)
        }
    }

    // The thumbnails of about one screen below the last one shown, fetched
    // into the disk cache so a scroll draws them at once, after those on
    // screen; cancelled when the grid moves elsewhere (GridPrefetch, ImagePrefetcher).
    val thumbnailPrefetcher = rememberImagePrefetcher(GridPrefetch.THUMBNAILS_AT_ONCE)
    val prefetchClient = (galleryContext.applicationContext as IrisApplication).apiClient
    val loadedRecords = uiState.records
    val jumping = uiState.jumpingTo != null
    val recordPositions = remember(loadedRecords) {
        HashMap<Any, Int>(loadedRecords.size).apply { loadedRecords.forEachIndexed { i, r -> put(r.gridKey, i) } }
    }
    var firstShown by remember { mutableStateOf<Double?>(null) }
    LaunchedEffect(gridState, loadedRecords, jumping) {
        // Leaving for another month: nothing more for this place.
        if (jumping) {
            firstShown = null
            return@LaunchedEffect thumbnailPrefetcher.clear()
        }
        fun thumbnail(record: com.iris.app.data.model.MediaRecord): String? =
            record.thumbnailUrl
                ?.takeIf { it.isNotBlank() && record.deviceUri == null && record.localCopyUri == null }
                ?.let(prefetchClient::resolveThumbnailUrl)
        snapshotFlow { gridState.layoutInfo.visibleItemsInfo.map { it.key } }
            .distinctUntilChanged()
            .collect { shownKeys ->
                val positions = shownKeys.mapNotNull { recordPositions[it] }
                // None: the grid still shows what was there before a jump.
                if (positions.isEmpty()) return@collect thumbnailPrefetcher.clear()
                val first = positions.min()
                // Not a row of which only the edge shows, under the grid's top padding.
                val top = gridState.firstVisibleItemIndex
                val fromTop = gridState.layoutInfo.visibleItemsInfo.filter { it.index >= top }
                fromTop.firstNotNullOfOrNull { recordPositions[it.key] }
                    ?.let { viewModel.onTopItem(loadedRecords[it], fromTop.first().key) }
                // Upwards is towards later dates; before a jump, all of that was already seen.
                val date = loadedRecords[first].galleryDate
                val movingUp = uiState.place != null && firstShown.let { it != null && date > it }
                firstShown = date
                val ahead = (
                    if (movingUp) GridPrefetch.thumbnailsAbove(first, positions.size)
                    else GridPrefetch.thumbnailsAhead(positions.max(), positions.size, loadedRecords.size)
                ).mapNotNull { thumbnail(loadedRecords[it]) }
                thumbnailPrefetcher.update(ahead, keep = positions.mapNotNull { thumbnail(loadedRecords[it]) })
            }
    }

    // Keyed on the loaded page as well as the trigger. A fling that overshoots
    // the whole loaded range leaves shouldLoadMore stuck at true: the value
    // never changes again, so an effect keyed only on it never re-runs and
    // pagination stops for good until the user scrolls back up. Re-keying on
    // the page means each landed page re-evaluates whether to fetch the next.
    val place = uiState.place
    var selected by remember { mutableStateOf(emptySet<Any>()) }
    LaunchedEffect(shouldLoadMore, uiState.page, uiState.error, place?.version, uiState.isServerOnline, jumping) {
        if (shouldLoadMore) {
            viewModel.loadNextPage(keepAll = selected.isNotEmpty())
        }
    }

    // After a jump to a month, the items above are loaded as those below are.
    val shouldLoadNewer by remember {
        derivedStateOf {
            GridPrefetch.shouldLoadNewer(gridState.firstVisibleItemIndex, gridState.layoutInfo.visibleItemsInfo.size)
        }
    }
    LaunchedEffect(shouldLoadNewer, place?.version, uiState.isServerOnline, jumping) {
        if (shouldLoadNewer && place != null) {
            viewModel.loadNewerItems(keepAll = selected.isNotEmpty())
        }
    }

    // What belongs to the start of the gallery waits for the start to be loaded.
    val atStart = place == null || !place.hasNewer
    val showCompat = atStart && (compat.appTooOld != null || compat.serverTooOld)
    val showUpdate = atStart && appUpdate != null
    val showMemories = atStart && uiState.memories.isNotEmpty() && uiState.mediaType == "all"
    val sections = remember(uiState.records, atStart) { groupByDate(uiState.records, startsHere = atStart) }
    uiState.landing?.let { landing ->
        // With the new list, before it is measured: the grid never draws the place it leaves.
        SideEffect {
            val leading = listOfNotNull("compat".takeIf { showCompat }, "app-update".takeIf { showUpdate }, "on-this-day".takeIf { showMemories })
            val firstKey = gridState.layoutInfo.visibleItemsInfo.firstOrNull { it.index == gridState.firstVisibleItemIndex }?.key
            val first = GridScroll(gridState.firstVisibleItemIndex, gridState.firstVisibleItemScrollOffset)
            GalleryGridPlace(leading, sections).scrollFor(landing, firstKey, first)
                ?.let { gridState.requestScrollToItem(it.index, it.offset) }
            viewModel.landed(landing)
        }
    }

    val notice = uiState.notice
    LaunchedEffect(notice) {
        if (notice != null) {
            android.widget.Toast.makeText(galleryContext, notice, android.widget.Toast.LENGTH_SHORT).show()
            viewModel.clearNotice()
        }
    }
    var choosingMonth by rememberSaveable { mutableStateOf(false) }

    // A filter replaces the dataset; keeping the old offset makes a successful
    // filter change look like it did nothing when the user was deep in the grid.
    // Tracked against the previous value rather than keyed on the current one,
    // because a LaunchedEffect also runs when the screen re-enters composition
    // — which is what threw the user back to the top on returning from a photo.
    var lastAppliedMediaType by rememberSaveable { mutableStateOf(uiState.mediaType) }
    LaunchedEffect(uiState.mediaType) {
        if (uiState.mediaType != lastAppliedMediaType) {
            lastAppliedMediaType = uiState.mediaType
            gridState.scrollToItem(0)
        }
    }

    LaunchedEffect(uiState.records.isNotEmpty()) {
        if (uiState.records.isNotEmpty()) {
            withFrameNanos { viewModel.onFirstContentDrawn() }
        }
    }

    // Several items chosen by a long press; their grid keys. Only Iris
    // items take part: one only on this phone has nothing to trash or fetch.
    val selectedRecords = remember(selected, uiState.records) {
        uiState.records.filter { it.gridKey in selected && it.deviceUri == null && it.dbId != null }
    }

    // Which of the phone's photos Iris already holds, apart from the backup:
    // without it, a photo not backed up from here showed twice.
    val appContext = LocalContext.current.applicationContext
    val recognition by remember { MediaRecognitionWorker.progress(appContext) }.collectAsStateWithLifecycle(null)
    val recognizing by remember { MediaRecognitionWorker.active(appContext) }.collectAsStateWithLifecycle(false)
    var permissionSeen by remember { mutableStateOf<Boolean?>(null) }
    LaunchedEffect(uiState.deviceMediaPermissionGranted, uiState.isDeviceLoggedIn) {
        val granted = uiState.deviceMediaPermissionGranted
        // Access just granted: start at once rather than within the hour.
        if (granted && uiState.isDeviceLoggedIn) MediaRecognitionWorker.schedule(appContext, force = permissionSeen == false)
        permissionSeen = granted
    }
    // Read the results as they come, and once more when the run ends.
    LaunchedEffect(recognition?.done?.div(RECOGNITION_REFRESH_STEP), recognizing) { viewModel.refreshOrigins() }
    BackHandler(enabled = selected.isNotEmpty()) { selected = emptySet() }

    Scaffold(
        topBar = {
            if (selected.isNotEmpty()) {
                SelectionTopBar(count = selected.size, onCancel = { selected = emptySet() }) {
                    LibrarySelectionActions(records = selectedRecords, onFinished = { selected = emptySet() })
                }
                return@Scaffold
            }
            TopAppBar(
                title = {
                    // What the gallery holds, by kind: photos, videos and audio
                    // all live here, so the tab is "Galeria", not "Fotos".
                    GalleryTitle(
                        typeCounts = uiState.typeCounts,
                        totalItems = if (uiState.totalRecords > 0) uiState.totalRecords else uiState.records.size,
                    )
                },
                actions = {
                    // The backup's state at a glance; tapping it opens the backup screen.
                    BackupStatusButton(
                        state = backupState(
                            signedIn = uiState.isDeviceLoggedIn,
                            serverOnline = uiState.isServerOnline,
                            connectionState = uiState.cloudSyncStatus.connectionState,
                            syncError = uiState.cloudSyncStatus.syncError,
                        ),
                        onClick = onBackupClick,
                    )
                },
                colors = TopAppBarDefaults.topAppBarColors(
                    containerColor = IrisBackground
                )
            )
        },
        containerColor = IrisBackground
    ) { paddingValues ->
        Column(
            modifier = Modifier
                .fillMaxSize()
                .padding(paddingValues)
        ) {
            // Outside the grid, so an empty kind ("Áudios" with none) still
            // shows the chips to go back.
            GalleryTypeChips(
                selected = uiState.mediaType,
                onSelect = viewModel::setMediaType,
                onJumpToMonth = if (uiState.isDeviceLoggedIn) ({ choosingMonth = true }) else null,
            )

            if (!uiState.deviceMediaPermissionGranted) {
                TextButton(onClick = { mediaPermissionLauncher.launch(requestedMediaPermissions) }) {
                    Text(stringResource(R.string.gallery_show_device_photos))
                }
            }

            if (uiState.error == "AUTH_REQUIRED" && uiState.records.any { it.deviceUri != null }) {
                Text(
                    text = signedOutText?.let { stringResource(R.string.gallery_signed_out_with_device, it) }
                        ?: stringResource(R.string.gallery_signed_out_device_only),
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                    fontSize = 13.sp,
                    modifier = Modifier.padding(horizontal = 16.dp, vertical = 4.dp)
                )
            }

            if (uiState.isServerOnline == false ||
                uiState.cloudSyncStatus.connectionState == CloudConnectionState.OFFLINE ||
                uiState.cloudSyncStatus.syncError != null
            ) {
                CloudSyncNotice(
                    status = uiState.cloudSyncStatus,
                    serverUnavailable = uiState.isServerOnline == false,
                    offlineReason = uiState.offlineReason.takeIf { uiState.error == "SERVER_OFFLINE" },
                    modifier = Modifier.padding(horizontal = 12.dp, vertical = 4.dp),
                )
            }

            PullToRefreshBox(
                isRefreshing = uiState.isRefreshing,
                onRefresh = {
                    viewModel.refresh()
                    // Pulling to refresh also asks GitHub for a newer app at once.
                    updateScope.launch { appUpdates.refresh(force = true) }
                },
                modifier = Modifier.fillMaxSize()
            ) {
                when {
                    uiState.error == "AUTH_REQUIRED" && uiState.records.isEmpty() -> {
                        EmptyState(
                            icon = Icons.Default.Lock,
                            title = stringResource(R.string.gallery_login_required),
                            message = signedOutText
                                ?: stringResource(R.string.gallery_login_message),
                            actionLabel = stringResource(R.string.gallery_login_action),
                            onAction = onLoginClick
                        )
                    }

                    (uiState.isLoading || uiState.isServerChecking) && uiState.records.isEmpty() -> {
                        GalleryLoadingGrid()
                    }

                    uiState.error != null && uiState.records.isEmpty() -> {
                        EmptyState(
                            title = stringResource(R.string.gallery_error_connect),
                            message = if (uiState.error == "SERVER_OFFLINE") {
                                uiState.offlineReason
                                    ?: stringResource(R.string.gallery_error_server_unreachable)
                            } else {
                                uiState.error ?: stringResource(R.string.gallery_error_server_hint)
                            },
                            actionLabel = stringResource(R.string.common_retry),
                            onAction = { viewModel.checkServerAndLoad() }
                        )
                    }

                    uiState.records.isEmpty() -> {
                        EmptyState(
                            icon = Icons.Outlined.PhotoLibrary,
                            title = if (uiState.deviceMediaPermissionGranted) stringResource(R.string.gallery_empty_title) else stringResource(R.string.gallery_no_device_access_title),
                            message = if (uiState.deviceMediaPermissionGranted) {
                                stringResource(R.string.gallery_empty_message)
                            } else {
                                stringResource(R.string.gallery_no_device_access_message)
                            },
                            actionLabel = if (uiState.deviceMediaPermissionGranted) stringResource(R.string.common_refresh) else stringResource(R.string.gallery_allow_access),
                            onAction = {
                                if (uiState.deviceMediaPermissionGranted) viewModel.refresh()
                                else mediaPermissionLauncher.launch(requestedMediaPermissions)
                            }
                        )
                    }

                    else -> {
                        Box(modifier = Modifier.fillMaxSize()) {
                            LazyVerticalGrid(
                                // Fixed column count driven by pinch-to-zoom (Google
                                // Photos style) instead of Adaptive — the span needs
                                // to be known up front to size date-header rows
                                // correctly.
                                columns = GridCells.Fixed(columnCount),
                                state = gridState,
                                contentPadding = PaddingValues(8.dp),
                                horizontalArrangement = Arrangement.spacedBy(6.dp),
                                verticalArrangement = Arrangement.spacedBy(6.dp),
                                modifier = Modifier
                                    .testTag(GALLERY_GRID_TAG)
                                    .fillMaxSize()
                                    .pinchToZoomColumns(
                                        columnCount = columnCount,
                                        onColumnCountChange = { columnCount = it }
                                    )
                            ) {
                                // The app or the server too old for the other: said plainly (ServerCompat).
                                if (showCompat) {
                                    item(
                                        key = "compat",
                                        contentType = "compat",
                                        span = { GridItemSpan(maxLineSpan) }
                                    ) {
                                        CompatBanner(compat)
                                    }
                                }
                                appUpdate?.takeIf { showUpdate }?.let { release ->
                                    item(
                                        key = "app-update",
                                        contentType = "app-update",
                                        span = { GridItemSpan(maxLineSpan) }
                                    ) {
                                        AppUpdateBanner(release, appUpdates)
                                    }
                                }
                                if (showMemories) {
                                    item(
                                        key = "on-this-day",
                                        contentType = "on-this-day",
                                        span = { GridItemSpan(maxLineSpan) }
                                    ) {
                                        OnThisDaySection(uiState.memories, onMemoryClick)
                                    }
                                }
                                sections.forEach { section ->
                                    if (section.headed) {
                                        item(
                                            key = section.headerKey,
                                            contentType = "date-header",
                                            span = { GridItemSpan(maxLineSpan) }
                                        ) {
                                            DateSectionHeader(section.label)
                                        }
                                    }
                                    items(
                                        items = section.records,
                                        key = { record -> record.gridKey },
                                        contentType = { "media" }
                                    ) { record ->
                                        val selectable = record.deviceUri == null && record.dbId != null
                                        MediaCard(
                                            record = record,
                                            performanceMonitor = viewModel.performanceMonitor,
                                            origin = uiState.origins.originOf(record, uiState.backupPolicy),
                                            onClick = {
                                                val localUri = record.deviceUri
                                                when {
                                                    selected.isNotEmpty() -> if (selectable) {
                                                        selected = GallerySelection.toggled(selected, record.gridKey)
                                                    }
                                                    localUri != null -> onDeviceMediaClick(localUri)
                                                    else -> onMediaClick(record.index)
                                                }
                                            },
                                            onLongClick = if (selectable) {
                                                { selected = GallerySelection.toggled(selected, record.gridKey) }
                                            } else null,
                                            selected = if (selected.isNotEmpty() && selectable) record.gridKey in selected else null,
                                            // Animates position/size when the pinch
                                            // gesture changes columnCount instead of
                                            // the grid reflowing in a single abrupt
                                            // frame.
                                            modifier = Modifier.animateItem()
                                        )
                                    }
                                }

                                val loadingBelow = if (place != null) place.isLoadingOlder else uiState.isLoading
                                if (loadingBelow && uiState.records.isNotEmpty()) {
                                    items(12, contentType = { "placeholder" }) {
                                        GalleryPreviewSkeleton()
                                    }
                                }

                                // Outrunning the download used to look exactly
                                // like reaching the end of the library: the grid
                                // simply stopped, with nothing to say more was
                                // coming. This states it, and says how much.
                                if (if (place != null) place.hasOlder else uiState.records.size < uiState.totalRecords) {
                                    item(
                                        key = "loading-more",
                                        contentType = "loading-footer",
                                        span = { GridItemSpan(maxLineSpan) }
                                    ) {
                                        LoadingMoreFooter(
                                            // After a jump, what is loaded does not start at the
                                            // first item: a count would say nothing.
                                            if (place != null) stringResource(R.string.gallery_loading)
                                            else stringResource(R.string.gallery_loading_more, uiState.records.size, uiState.totalRecords)
                                        )
                                    }
                                }
                            }

                            if (uiState.totalRecords > 40) {
                                FastScrollbar(
                                    gridState = gridState,
                                    sections = sections,
                                    modifier = Modifier
                                        .align(Alignment.CenterEnd)
                                        .fillMaxHeight()
                                        .padding(vertical = 8.dp)
                                )
                            }

                            val atTop by remember { derivedStateOf { gridState.firstVisibleItemIndex == 0 } }
                            val jumpingTo = uiState.jumpingTo
                            if (jumpingTo != null) {
                                LoadingPill(
                                    stringResource(R.string.gallery_jump_opening, monthLabel(jumpingTo)),
                                    Modifier.align(Alignment.TopCenter),
                                )
                            } else if (place?.isLoadingNewer == true && atTop) {
                                // Not a row of the grid: at its top, it would hold the grid there.
                                LoadingPill(stringResource(R.string.gallery_loading), Modifier.align(Alignment.TopCenter))
                            }
                            if (place != null && jumpingTo == null && (place.hasNewer || !atTop)) {
                                BackToNewestButton(viewModel::backToNewest, Modifier.align(Alignment.BottomCenter))
                            }
                        }
                    }
                }
            }
        }
    }

    if (choosingMonth) {
        val currentCalendarDate = remember {
            val topIndex = gridState.firstVisibleItemIndex
            val visible = gridState.layoutInfo.visibleItemsInfo
            val byKey = HashMap<Any, com.iris.app.data.model.MediaRecord>(uiState.records.size).apply {
                uiState.records.forEach { put(it.gridKey, it) }
            }
            val topRecord = visible.firstNotNullOfOrNull { info ->
                if (info.index >= topIndex) byKey[info.key] else null
            } ?: uiState.records.firstOrNull()
            recordLocalDate(topRecord)
        }
        GalleryMonthsSheet(
            timeline = uiState.timeline,
            currentDate = currentCalendarDate,
            onLoad = viewModel::loadTimeline,
            onSelect = { target ->
                choosingMonth = false
                selected = emptySet()
                viewModel.jumpToMonth(target)
            },
            onDismiss = { choosingMonth = false },
        )
    }
}

@Composable
private fun BackToNewestButton(onClick: () -> Unit, modifier: Modifier = Modifier) {
    ElevatedButton(
        onClick = onClick,
        modifier = modifier.padding(bottom = 12.dp).testTag(GALLERY_BACK_TO_NEWEST_TAG),
        colors = ButtonDefaults.elevatedButtonColors(containerColor = IrisSurface, contentColor = IrisAccent),
        contentPadding = ButtonDefaults.ButtonWithIconContentPadding,
    ) {
        Icon(Icons.Default.ArrowUpward, contentDescription = null, modifier = Modifier.size(18.dp))
        Spacer(Modifier.width(8.dp))
        Text(stringResource(R.string.gallery_back_to_newest))
    }
}

@Composable
private fun LoadingPill(text: String, modifier: Modifier = Modifier) {
    Surface(
        modifier = modifier.padding(top = 12.dp).semantics { liveRegion = LiveRegionMode.Polite },
        shape = RoundedCornerShape(20.dp),
        color = IrisSurface,
        contentColor = MaterialTheme.colorScheme.onSurface,
        shadowElevation = 4.dp,
    ) {
        Row(
            modifier = Modifier.padding(horizontal = 14.dp, vertical = 9.dp),
            horizontalArrangement = Arrangement.spacedBy(8.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            CircularProgressIndicator(modifier = Modifier.size(16.dp), strokeWidth = 2.dp, color = IrisAccent)
            Text(text, fontSize = 13.sp)
        }
    }
}

@Composable
private fun GalleryLoadingGrid() {
    LazyVerticalGrid(
        columns = GridCells.Adaptive(150.dp),
        contentPadding = PaddingValues(8.dp),
        horizontalArrangement = Arrangement.spacedBy(6.dp),
        verticalArrangement = Arrangement.spacedBy(6.dp),
        modifier = Modifier.fillMaxSize()
    ) {
        items(18, contentType = { "placeholder" }) { GalleryPreviewSkeleton() }
    }
}

@Composable
private fun GalleryPreviewSkeleton() {
    Box(
        modifier = Modifier
            .fillMaxWidth()
            .aspectRatio(1f)
            .clip(RoundedCornerShape(12.dp))
            .background(IrisSurface)
    )
}

@Composable
private fun LoadingMoreFooter(text: String) {
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .padding(vertical = 20.dp),
        horizontalArrangement = Arrangement.Center,
        verticalAlignment = Alignment.CenterVertically
    ) {
        CircularProgressIndicator(
            modifier = Modifier.size(16.dp),
            strokeWidth = 2.dp,
            color = IrisAccent
        )
        Spacer(modifier = Modifier.width(10.dp))
        Text(
            text = text,
            fontSize = 13.sp,
            color = MaterialTheme.colorScheme.onSurfaceVariant
        )
    }
}

@Composable
private fun DateSectionHeader(label: String) {
    Text(
        text = label,
        fontSize = 15.sp,
        fontWeight = FontWeight.SemiBold,
        color = MaterialTheme.colorScheme.onBackground,
        modifier = Modifier.padding(top = 10.dp, bottom = 2.dp)
    )
}

private val dateSectionZone: ZoneId = ZoneId.systemDefault()
private val dateFormatterCache = java.util.concurrent.ConcurrentHashMap<Pair<Locale, Int>, DateTimeFormatter>()

private fun dateSectionFormatter(@StringRes pattern: Int, locale: Locale): DateTimeFormatter =
    dateFormatterCache.computeIfAbsent(locale to pattern) {
        DateTimeFormatter.ofPattern(appString(pattern), locale)
    }

/**
 * Buckets records into Google-Photos-style date sections. Relies on records
 * already arriving newest-first (server sort_by=data) — this only groups
 * consecutive same-day items, it does not re-sort them. [startsHere] is false
 * when the gallery goes on above [records], so their first day may be cut.
 */
private fun groupByDate(records: List<MediaRecord>, startsHere: Boolean): List<DateSection> {
    if (records.isEmpty()) return emptyList()
    val today = LocalDate.now(dateSectionZone)
    val yesterday = today.minusDays(1)
    val locale = Locale.getDefault()
    val sameYearFormatter = dateSectionFormatter(R.string.gallery_date_same_year_pattern, locale)
    val otherYearFormatter = dateSectionFormatter(R.string.gallery_date_other_year_pattern, locale)
    val unknownDate = appString(R.string.common_unknown_date)
    val todayLabel = appString(R.string.common_today)
    val yesterdayLabel = appString(R.string.common_yesterday)
    val formattedDays = HashMap<LocalDate, String>()

    fun labelFor(record: MediaRecord): String {
        val mtime = record.fileMtime ?: return unknownDate
        val day = Instant.ofEpochSecond(mtime.toLong()).atZone(dateSectionZone).toLocalDate()
        return when (day) {
            today -> todayLabel
            yesterday -> yesterdayLabel
            else -> formattedDays.getOrPut(day) {
                if (day.year == today.year) day.format(sameYearFormatter)
                else day.format(otherYearFormatter)
            }
        }
    }

    val sections = mutableListOf<DateSection>()
    var currentLabel: String? = null
    var currentBucket = mutableListOf<MediaRecord>()
    for (record in records) {
        val label = labelFor(record)
        if (label != currentLabel) {
            if (currentBucket.isNotEmpty()) {
                sections += DateSection(currentLabel!!, currentBucket)
            }
            currentLabel = label
            currentBucket = mutableListOf()
        }
        currentBucket += record
    }
    if (currentBucket.isNotEmpty()) {
        sections += DateSection(currentLabel!!, currentBucket)
    }
    if (!startsHere && sections.isNotEmpty()) sections[0] = sections[0].copy(headed = false)
    return sections
}

/**
 * Google-Photos-style fast-scroll rail on the trailing edge: drag anywhere on
 * it to jump through the whole gallery instead of flinging repeatedly, with a
 * date bubble showing where a release would land. Fades in on scroll/drag and
 * out after a second of inactivity so it doesn't sit on screen permanently.
 */
@Composable
private fun FastScrollbar(
    gridState: LazyGridState,
    sections: List<DateSection>,
    modifier: Modifier = Modifier
) {
    if (sections.isEmpty()) return
    val coroutineScope = rememberCoroutineScope()
    val density = LocalDensity.current

    // Mirrors the LazyGridScope item order built above (1 header slot + one
    // grid item per record per section) so a drag fraction maps back to the
    // same date the grid actually laid out at that position.
    val sectionFlatCounts = remember(sections) { sections.map { it.size } }
    val totalFlatItems = remember(sectionFlatCounts) { sectionFlatCounts.sum().coerceAtLeast(1) }

    var isDragging by remember { mutableStateOf(false) }
    var dragFraction by remember { mutableFloatStateOf(0f) }
    var trackHeightPx by remember { mutableFloatStateOf(0f) }
    val thumbHeightPx = with(density) { 32.dp.toPx() }

    val scrollFraction by remember {
        derivedStateOf {
            val total = gridState.layoutInfo.totalItemsCount
            if (total <= 1) 0f
            else (gridState.firstVisibleItemIndex.toFloat() / (total - 1).toFloat()).coerceIn(0f, 1f)
        }
    }

    // Keyed on isScrollInProgress (flips only at gesture start/stop) rather
    // than scrollFraction, which changes on nearly every frame while
    // scrolling — keying the effect on that relaunched a coroutine per frame.
    var recentlyScrolled by remember { mutableStateOf(false) }
    LaunchedEffect(gridState.isScrollInProgress) {
        if (gridState.isScrollInProgress) {
            recentlyScrolled = true
        } else {
            delay(1200)
            recentlyScrolled = false
        }
    }
    val thumbAlpha by animateFloatAsState(
        targetValue = if (isDragging || recentlyScrolled) 1f else 0f,
        label = "scrubberAlpha"
    )

    // Read the moving position during placement, not composition. Ordinary
    // scrolling should move the thumb without rebuilding its content.
    fun activeFraction() = if (isDragging) dragFraction else scrollFraction
    fun thumbY() = (trackHeightPx * activeFraction() - thumbHeightPx / 2)
        .coerceIn(0f, (trackHeightPx - thumbHeightPx).coerceAtLeast(0f))
    val activeLabel = if (isDragging) {
        labelForFraction(sections, sectionFlatCounts, totalFlatItems, dragFraction)
    } else {
        ""
    }

    fun seekTo(y: Float) {
        val fraction = (y / trackHeightPx.coerceAtLeast(1f)).coerceIn(0f, 1f)
        dragFraction = fraction
        val total = gridState.layoutInfo.totalItemsCount
        if (total > 0) {
            val targetIndex = (fraction * (total - 1)).roundToInt().coerceIn(0, total - 1)
            coroutineScope.launch { gridState.scrollToItem(targetIndex) }
        }
    }
    // Keep the long-lived gesture handler bound to the current paginated grid.
    val latestSeekTo by rememberUpdatedState<(Float) -> Unit>(::seekTo)

    Box(
        modifier = modifier
            .width(32.dp)
            .onSizeChanged { trackHeightPx = it.height.toFloat() }
            .pointerInput(Unit) {
                detectDragGestures(
                    onDragStart = { offset ->
                        isDragging = true
                        latestSeekTo(offset.y)
                    },
                    onDrag = { change, _ ->
                        change.consume()
                        latestSeekTo(change.position.y)
                    },
                    onDragEnd = { isDragging = false },
                    onDragCancel = { isDragging = false }
                )
            }
    ) {
        if (isDragging) {
            Box(
                modifier = Modifier
                    .align(Alignment.TopEnd)
                    .offset {
                        IntOffset(
                            x = -32.dp.roundToPx(),
                            y = (thumbY() + thumbHeightPx / 2 - 16.dp.toPx()).roundToInt()
                        )
                    }
                    .background(IrisAccent, RoundedCornerShape(8.dp))
                    .padding(horizontal = 10.dp, vertical = 6.dp)
            ) {
                Text(
                    text = activeLabel,
                    color = IrisOnAccent,
                    fontSize = 12.sp,
                    fontWeight = FontWeight.SemiBold,
                    maxLines = 1
                )
            }
        }

        Box(
            modifier = Modifier
                .align(Alignment.TopEnd)
                .graphicsLayer { alpha = thumbAlpha }
                .offset { IntOffset(x = 0, y = thumbY().roundToInt()) }
                .width(4.dp)
                .height(32.dp)
                .background(IrisAccent, RoundedCornerShape(2.dp))
        )
    }
}

private fun labelForFraction(
    sections: List<DateSection>,
    flatCounts: List<Int>,
    totalFlatItems: Int,
    fraction: Float
): String {
    val targetIndex = (fraction * totalFlatItems).toInt().coerceIn(0, totalFlatItems - 1)
    var cumulative = 0
    for (i in flatCounts.indices) {
        cumulative += flatCounts[i]
        if (targetIndex < cumulative) return sections[i].label
    }
    return sections.last().label
}

/**
 * Two-finger pinch changes the grid's column count (fewer columns = bigger
 * previews), the same gesture Google Photos uses. Only reacts once 2+
 * pointers are down and consumes events solely in that case, so a normal
 * one-finger drag keeps scrolling the grid untouched.
 */
private fun Modifier.pinchToZoomColumns(
    columnCount: Int,
    onColumnCountChange: (Int) -> Unit,
    minColumns: Int = 2,
    maxColumns: Int = 6
): Modifier = composed {
    // The gesture coroutine below is launched once (key = Unit) and lives across
    // recompositions; rememberUpdatedState lets it see the latest column count
    // and callback instead of the stale values captured at launch time — without
    // this, restarting the pointerInput on every column change would drop
    // fingers still on screen and turn a smooth pinch into single stepped taps.
    val latestColumnCount by rememberUpdatedState(columnCount)
    val latestOnColumnCountChange by rememberUpdatedState(onColumnCountChange)
    pointerInput(Unit) {
        val zoomOutThreshold = 1.25f
        val zoomInThreshold = 0.8f
        awaitEachGesture {
            var zoomAccumulator = 1f
            var pinching = false
            do {
                val event = awaitPointerEvent()
                val activePointers = event.changes.count { it.pressed }
                if (activePointers >= 2) {
                    pinching = true
                    zoomAccumulator *= event.calculateZoom()
                    event.changes.forEach { it.consume() }
                    if (zoomAccumulator > zoomOutThreshold) {
                        val next = (latestColumnCount - 1).coerceAtLeast(minColumns)
                        if (next != latestColumnCount) latestOnColumnCountChange(next)
                        zoomAccumulator = 1f
                    } else if (zoomAccumulator < zoomInThreshold) {
                        val next = (latestColumnCount + 1).coerceAtMost(maxColumns)
                        if (next != latestColumnCount) latestOnColumnCountChange(next)
                        zoomAccumulator = 1f
                    }
                } else if (pinching) {
                    // A pinch that drops back to one finger shouldn't hand off
                    // into a drag-scroll using the pinch's leftover finger.
                    event.changes.forEach { it.consume() }
                }
            } while (event.changes.any { it.pressed })
        }
    }
}

/** Items recognized between two rereads of where each item lives, while recognition runs. */
private const val RECOGNITION_REFRESH_STEP = 400
