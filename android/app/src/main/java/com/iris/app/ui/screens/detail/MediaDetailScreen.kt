package com.iris.app.ui.screens.detail

import androidx.media3.common.AudioAttributes
import androidx.lifecycle.viewmodel.compose.viewModel
import androidx.activity.compose.BackHandler
import android.app.Activity
import android.graphics.Color as AndroidColor
import android.net.Uri
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.pager.HorizontalPager
import androidx.compose.foundation.pager.PagerState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Add
import androidx.compose.material.icons.outlined.DriveFileRenameOutline
import androidx.compose.material.icons.outlined.FileDownload
import androidx.compose.material.icons.outlined.Info
import androidx.compose.material.icons.outlined.FavoriteBorder
import androidx.compose.material.icons.filled.Favorite
import androidx.compose.ui.res.stringResource
import com.iris.app.R
import com.iris.app.ui.text.appString
import com.iris.app.ui.theme.IrisDanger
import androidx.compose.material.icons.outlined.Delete
import androidx.compose.material.icons.outlined.Share
import androidx.compose.material.icons.outlined.TextFields
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.SideEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.produceState
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshotFlow
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.luminance
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.core.view.WindowCompat
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.media3.common.MediaItem
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.exoplayer.source.DefaultMediaSourceFactory
import androidx.media3.ui.PlayerView
import com.iris.app.IrisApplication
import com.iris.app.data.local.DeviceBackupState
import com.iris.app.data.local.DeviceMediaDetails
import com.iris.app.data.net.isActiveNetworkMetered
import com.iris.app.data.remote.IrisApiClient
import com.iris.app.data.remote.IrisMediaDataSourceFactory
import com.iris.app.ui.components.EmptyState
import com.iris.app.ui.components.decodeThumbHash
import com.iris.app.ui.components.rememberMediaDownload
import com.iris.app.ui.components.rememberMediaShare
import com.iris.app.ui.screens.gallery.rememberNotInBackupNotice
import com.iris.app.ui.screens.spaces.SpacePickerDialog
import com.iris.app.ui.theme.IrisAccent
import com.iris.app.ui.theme.IrisBackground
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

/** Identity for the device-backup lookup shown by the information panel. */
internal data class DeviceBackupLookup(val uri: String, val accountIdentity: String, val panelRevision: Int)

internal data class DeviceBackupSnapshot(val lookup: DeviceBackupLookup, val state: DeviceBackupState)

internal fun deviceBackupLookup(
    uri: String?,
    accountIdentity: String?,
    panelOpen: Boolean,
    panelRevision: Int,
): DeviceBackupLookup? = if (panelOpen && uri != null && accountIdentity != null) {
    DeviceBackupLookup(uri, accountIdentity, panelRevision)
} else {
    null
}

internal fun visibleDeviceBackupState(
    lookup: DeviceBackupLookup?,
    snapshot: DeviceBackupSnapshot?,
    currentAccountIdentity: String?,
): DeviceBackupState? {
    if (lookup?.accountIdentity != currentAccountIdentity) return null
    return snapshot?.takeIf { it.lookup == lookup }?.state
}

/**
 * Full-bleed media viewer, behaving like the phone's own gallery.
 *
 * It opens with its controls showing, so it is plain what can be done; a tap
 * hides them. Swiping sideways goes through the grid it was opened from
 * ([ViewerSequence]), Iris's items and the phone's own alike; the gestures
 * are those of [ZoomableMedia]. Every gesture also has a visible button, for
 * whoever does not know it.
 *
 * The information panel rises from the bottom and pushes the photo up rather
 * than covering it, so the photo it describes stays in view. It and the bars
 * follow the item shown: Iris's has its catalog, actions and similar photos;
 * a phone's file has what the media store knows and where it stands with the
 * backup.
 */
@Composable
internal fun MediaDetailScreen(
    start: ViewerItem,
    viewModelFor: (ViewerItem.Server) -> MediaDetailViewModel,
    onBack: () -> Unit,
    onMediaClick: (Int, Int?) -> Unit,
    onPersonClick: (Int, String) -> Unit,
    onAlbumClick: (Int, String) -> Unit,
    onSubjectClick: (String) -> Unit,
    onFaceClick: (Int) -> Unit = {},
    onSearchText: (String) -> Unit,
) {
    val context = LocalContext.current
    val application = context.applicationContext as IrisApplication
    val apiClient = application.apiClient
    val accountIdentity by application.credentialsStore.accountIdentity.collectAsStateWithLifecycle()
    // Kept with this screen: opening a similar photo or a person sets another
    // sequence, and coming back must find this one.
    val holder: KeptSequence = viewModel()
    val kept = remember(start) { holder.apply { open(start) } }
    val sequence = kept.sequence
    // The item on screen is saved by key, not by page: a saved page only means
    // something against the sequence it was saved with, and that sequence lives
    // in memory, so after process death it is gone (issue #190).
    var currentKey by rememberSaveable(start.key) { mutableStateOf(start.key) }
    // Kept while the sequence grows: it only gains items at its end.
    val pagerState = remember(start) {
        PagerState(currentPage = ViewerSequence.pageOf(sequence, currentKey, start)) { kept.sequence.size }
    }
    LaunchedEffect(pagerState, sequence) {
        snapshotFlow { pagerState.currentPage }.collect { page ->
            sequence.getOrNull(page)?.let { currentKey = it.key }
            kept.onShown(page)
        }
    }
    PrefetchNextPage(pagerState, sequence, viewModelFor)

    var chromeVisible by remember { mutableStateOf(true) }
    var zoomed by remember { mutableStateOf(false) }
    var showDetails by remember { mutableStateOf(false) }
    var detailPanelRevision by remember { mutableStateOf(0) }
    var renaming by remember { mutableStateOf(false) }
    var confirmingTrash by remember { mutableStateOf(false) }
    var pickingSpace by remember { mutableStateOf(false) }
    val scope = rememberCoroutineScope()

    fun openDetails() {
        if (!showDetails) detailPanelRevision++
        showDetails = true
    }

    LaunchedEffect(pagerState.currentPage) { zoomed = false }
    // Light icons over the black viewer; the navigation bar's follow the panel when it is up.
    val lightPanel = MaterialTheme.colorScheme.surface.luminance() > 0.5f
    ViewerSystemBarIcons(darkNavigationIcons = showDetails && lightPanel)

    val current = sequence[pagerState.currentPage.coerceIn(sequence.indices)]

    // The current item, when it is Iris's.
    val viewModel = (current as? ViewerItem.Server)?.let(viewModelFor)
    val uiState = viewModel?.uiState?.collectAsStateWithLifecycle()?.value
    val record = uiState?.record
    val mediaUrl = record?.let { apiClient.resolveMediaUrl(it.resolvedPath ?: it.caminho) }
    val download = rememberMediaDownload { message -> viewModel?.showNotice(message) }
    val share = rememberMediaShare { message -> viewModel?.showNotice(message) }

    // The current item, when it is only on the phone.
    // Or Iris's with its copy here, when the server does not answer for it.
    val deviceUri = (current as? ViewerItem.Device)?.uri
        ?: (current as? ViewerItem.Server)?.localUri?.takeIf { record == null && uiState?.error != null }
    val deviceDetails by produceState<DeviceMediaDetails?>(initialValue = null, deviceUri) {
        // produceState keeps the previous value when its key changes: without
        // this, swiping to another phone photo showed (and shared with) the
        // previous one's name and type until the new read finished.
        value = null
        value = deviceUri?.let { uri ->
            withContext(Dispatchers.IO) { DeviceMediaDetails.read(context.contentResolver, Uri.parse(uri)) }
        }
    }
    val notInBackup = deviceUri?.let { rememberNotInBackupNotice(application, it) }
    // What the text reader opens: the phone's copy when there is one, so nothing is downloaded.
    val textSource: Any? = when {
        record != null && mediaUrl != null && !record.isVideo && !record.isAudio ->
            (current as? ViewerItem.Server)?.localUri?.let(Uri::parse) ?: mediaUrl
        deviceUri != null && deviceDetails?.mimeType?.startsWith("image/") == true -> Uri.parse(deviceUri)
        else -> null
    }
    // The current photo's text, read on the phone when asked: by the button or a long press.
    val photoText = remember(current.key, textSource) {
        textSource?.let { PhotoTextState(context, it, scope) }
    }
    val textActive = photoText?.active == true
    BackHandler(enabled = textActive) { photoText?.close() }
    val readText = photoText?.let { text ->
        ViewerAction(Icons.Outlined.TextFields, stringResource(R.string.photo_text_action)) { text.show() }
    }
    val backupLookup = deviceBackupLookup(deviceUri, accountIdentity, showDetails, detailPanelRevision)
    val backupSnapshot by produceState<DeviceBackupSnapshot?>(initialValue = null, backupLookup) {
        value = null
        val lookup = backupLookup ?: return@produceState
        val state = runCatching {
            withContext(Dispatchers.IO) {
                application.irisRepository.getDeviceBackupState(lookup.accountIdentity, lookup.uri)
            }
        }.getOrNull() ?: return@produceState
        if (application.credentialsStore.accountIdentity.value == lookup.accountIdentity) {
            value = DeviceBackupSnapshot(lookup, state)
        }
    }
    val deviceBackup = visibleDeviceBackupState(
        backupLookup,
        backupSnapshot,
        accountIdentity,
    )

    uiState?.notice?.let { notice ->
        LaunchedEffect(notice) {
            android.widget.Toast.makeText(context, notice, android.widget.Toast.LENGTH_SHORT).show()
            viewModel.clearNotice()
        }
    }
    if (showDetails && record != null) {
        LaunchedEffect(record.index) {
            viewModel.loadSimilars()
            viewModel.loadBackupState()
        }
        DisposableEffect(viewModel) { onDispose { viewModel.stopLoadingSimilars() } }
    }

    ViewerScaffold(
        panelOpen = showDetails && (record != null || deviceDetails != null),
        onClosePanel = { showDetails = false },
        chromeVisible = chromeVisible || textActive,
        topBar = {
            val details = deviceDetails
            val title = when {
                record != null -> ViewerTitle.of(
                    capturedAt = uiState.metadata?.curated?.textOf("captured_at"),
                    fileMtime = record.fileMtime,
                    place = uiState.metadata?.curated?.textOf("location_label"),
                    fileName = record.cleanFilename,
                )
                details != null -> ViewerTitle.of(
                    capturedAt = null,
                    fileMtime = details.takenAtMillis?.let { it / 1000.0 },
                    place = null,
                    fileName = details.name,
                )
                else -> ViewerTitle("", null)
            }
            ViewerTopBar(
                title = title,
                onBack = onBack,
                onTitleClick = if (record != null || details != null) ({ openDetails() }) else null,
                menu = when {
                    record != null && mediaUrl != null -> listOf(
                        ViewerAction(Icons.Outlined.Info, stringResource(R.string.viewer_about)) { openDetails() },
                        ViewerAction(Icons.Outlined.DriveFileRenameOutline, stringResource(R.string.viewer_rename)) { renaming = true },
                        ViewerAction(Icons.Outlined.FileDownload, stringResource(R.string.viewer_save_to_phone)) {
                            download(mediaUrl, record.cleanFilename)
                        },
                    )
                    details != null -> listOf(ViewerAction(Icons.Outlined.Info, stringResource(R.string.viewer_about)) { openDetails() })
                    else -> emptyList()
                },
            )
        },
        bottomBar = {
            when {
                photoText != null && textActive -> PhotoTextBar(photoText)
                record != null && mediaUrl != null -> ViewerActionBar(
                    listOf(
                        ViewerAction(Icons.Outlined.Share, stringResource(R.string.viewer_share)) { share(mediaUrl, record.cleanFilename) },
                        if (record.favorite) {
                            ViewerAction(Icons.Filled.Favorite, stringResource(R.string.viewer_favorite_on)) { viewModel?.toggleFavorite() }
                        } else {
                            ViewerAction(Icons.Outlined.FavoriteBorder, stringResource(R.string.viewer_favorite_off)) { viewModel?.toggleFavorite() }
                        },
                        ViewerAction(Icons.Default.Add, stringResource(R.string.viewer_add_to)) { pickingSpace = true },
                        readText,
                        ViewerAction(Icons.Outlined.Delete, stringResource(R.string.viewer_trash_action)) { confirmingTrash = true },
                    ).filterNotNull()
                )
                deviceUri != null -> Column {
                    // Why it will not reach Iris, where it can be fixed at once.
                    if (shouldShowNotInBackupCard(deviceBackup, notInBackup)) {
                        notInBackup?.let { NotInBackupBanner(it) }
                    }
                    ViewerActionBar(
                        listOf(
                            ViewerAction(Icons.Outlined.Share, stringResource(R.string.viewer_share)) {
                                shareDeviceMedia(context, Uri.parse(deviceUri), deviceDetails?.mimeType)
                            },
                            readText,
                            ViewerAction(Icons.Outlined.Info, stringResource(R.string.viewer_info)) { openDetails() },
                        ).filterNotNull()
                    )
                }
            }
        },
        panel = {
            val details = deviceDetails
            when {
                record != null && uiState != null -> MediaDetailsSheet(
                    state = uiState,
                    onPersonClick = onPersonClick,
                    onAlbumClick = onAlbumClick,
                    onSubjectClick = onSubjectClick,
                    onFaceClick = onFaceClick,
                    onMediaClick = { index ->
                        showDetails = false
                        ViewerSequence.setRecords(uiState.similarRecords)
                        val dbId = uiState.similarRecords
                            .firstOrNull { it.index == index && it.deviceUri == null }
                            ?.dbId
                        onMediaClick(index, dbId)
                    },
                    onSearchText = onSearchText,
                    onPeopleChanged = { viewModel?.loadDetail() },
                )
                details != null -> DeviceMediaSheet(details, deviceBackup, notInBackup)
            }
        },
        photo = { photoModifier ->
            HorizontalPager(
                state = pagerState,
                userScrollEnabled = !zoomed && !textActive,
                key = { sequence[it].key },
                beyondViewportPageCount = 1,
                modifier = photoModifier
            ) { page ->
                val isCurrent = page == pagerState.currentPage
                val gestures = PageGestures(
                    onTap = { if (showDetails) showDetails = false else chromeVisible = !chromeVisible },
                    onZoomChanged = { if (isCurrent) zoomed = it },
                    onSwipe = { swipe ->
                        when (swipe) {
                            // With the panel up, dragging the photo down lowers the panel first.
                            ViewerGestures.Swipe.CLOSE -> if (showDetails) showDetails = false else onBack()
                            ViewerGestures.Swipe.SHOW_INFO -> openDetails()
                            ViewerGestures.Swipe.NONE -> Unit
                        }
                    },
                    onTurnPage = { step ->
                        val target = (pagerState.currentPage + step).coerceIn(0, sequence.size - 1)
                        scope.launch { pagerState.animateScrollToPage(target) }
                    },
                    onPlayerControls = { shown -> if (isCurrent && !showDetails) chromeVisible = shown },
                )
                when (val item = sequence[page]) {
                    is ViewerItem.Server -> {
                        val pageViewModel = viewModelFor(item)
                        val pageState by pageViewModel.uiState.collectAsStateWithLifecycle()
                        ServerPage(
                            item, pageState, apiClient, isCurrent, gestures,
                            text = photoText.takeIf { isCurrent },
                            onRetry = { pageViewModel.loadDetail() },
                        )
                    }
                    is ViewerItem.Device -> DevicePage(item, isCurrent, gestures, text = photoText.takeIf { isCurrent })
                }
            }
        },
    )

    if (pickingSpace && record != null) {
        SpacePickerDialog(
            repository = application.irisRepository,
            onDismiss = { pickingSpace = false },
            onPick = { space ->
                pickingSpace = false
                val dbId = record.dbId
                if (dbId == null) {
                    viewModel.showNotice(appString(R.string.viewer_notice_cannot_send))
                } else {
                    scope.launch {
                        application.irisRepository.addToSpace(space.id, dbId)
                            .onSuccess { added ->
                                viewModel.showNotice(
                                    if (added.created) appString(R.string.viewer_notice_sent_to, space.name)
                                    else appString(R.string.viewer_notice_already_in, space.name)
                                )
                            }
                            .onFailure { e ->
                                viewModel.showNotice(e.localizedMessage ?: appString(R.string.viewer_error_send))
                            }
                    }
                }
            }
        )
    }

    if (confirmingTrash && record != null && uiState != null) {
        androidx.compose.material3.AlertDialog(
            onDismissRequest = { confirmingTrash = false },
            containerColor = IrisBackground,
            title = { Text(stringResource(R.string.viewer_trash_title), color = MaterialTheme.colorScheme.onSurface) },
            text = {
                Text(
                    stringResource(R.string.viewer_trash_message),
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
            },
            confirmButton = {
                TextButton(
                    onClick = {
                        confirmingTrash = false
                        viewModel?.moveToTrash(onMoved = onBack)
                    },
                    enabled = !uiState.isTrashing
                ) { Text(stringResource(R.string.gallery_trash_confirm), color = IrisDanger) }
            },
            dismissButton = {
                TextButton(onClick = { confirmingTrash = false }) { Text(stringResource(R.string.common_cancel)) }
            }
        )
    }

    if (renaming && record != null && uiState != null) {
        RenameDialog(
            currentName = record.cleanFilename,
            isWorking = uiState.isRenaming,
            onDismiss = { renaming = false },
            onConfirm = { novo ->
                renaming = false
                viewModel.rename(novo)
            }
        )
    }
}

/** What every page reports up to the viewer. */
private class PageGestures(
    val onTap: () -> Unit,
    val onZoomChanged: (Boolean) -> Unit,
    val onSwipe: (ViewerGestures.Swipe) -> Unit,
    val onTurnPage: (Int) -> Unit,
    /** The player showed or hid its controls; the viewer's bars follow. */
    val onPlayerControls: (Boolean) -> Unit,
)

/** An item of Iris: its loading and error states, and the media itself. */
@Composable
private fun ServerPage(
    item: ViewerItem.Server,
    state: MediaDetailUiState,
    apiClient: IrisApiClient,
    isCurrent: Boolean,
    gestures: PageGestures,
    text: PhotoTextState?,
    onRetry: () -> Unit,
) {
    val record = state.record
    val context = LocalContext.current
    val localUri = remember(item.localUri) { item.localUri?.let(Uri::parse) }
    val localIsVideo = remember(item.localUri) { localUri?.let { isVideo(context, it) } }
    val localIsAudio = remember(item.localUri) { localUri?.let { isAudio(context, it) } }
    val metered = remember(item.key, isCurrent) { isActiveNetworkMetered(context) }
    val loadOriginal = MediaContent.shouldLoadOriginal(isCurrent = isCurrent, metered = metered)
    // What the grid knows of the item shows its preview before the server answers.
    val listed = remember(item.key) { ViewerSequence.record(item) }
    val content = remember(record, listed, state.isLoading, loadOriginal) {
        MediaContent.of(
            item.key,
            record,
            listed.takeIf { state.isLoading },
            apiClient::resolveThumbnailUrl,
            apiClient::resolveMediaUrl,
            loadOriginal = loadOriginal,
        )?.copy(placeholder = decodeThumbHash((record ?: listed)?.thumbHash))
    }
    when {
        // The phone's own copy: shown at once, also before or without the server.
        localUri != null -> ZoomableMedia(
            content = MediaContent(
                key = item.key,
                image = localUri,
                preview = item.localUri,
                isVideo = record?.isVideo ?: localIsVideo ?: false,
                isAudio = record?.isAudio ?: localIsAudio ?: false,
                description = record?.cleanFilename ?: stringResource(R.string.viewer_device_media),
            ),
            isCurrent = isCurrent,
            onTap = gestures.onTap,
            onZoomChanged = gestures.onZoomChanged,
            onSwipe = gestures.onSwipe,
            onTurnPage = gestures.onTurnPage,
            text = text,
            video = { LocalVideoPlayer(localUri, audio = record?.isAudio ?: localIsAudio ?: false, onControlsShown = gestures.onPlayerControls) },
        )
        content != null -> ZoomableMedia(
            content = content,
            isCurrent = isCurrent,
            onTap = gestures.onTap,
            onZoomChanged = gestures.onZoomChanged,
            onSwipe = gestures.onSwipe,
            onTurnPage = gestures.onTurnPage,
            text = text,
            video = {
                if (record != null) {
                    VideoStage(
                        mediaUrl = apiClient.resolveMediaUrl(record.resolvedPath ?: record.caminho),
                        okHttpClient = apiClient.authenticatedOkHttpClient,
                        audio = record.isAudio,
                        onControlsShown = gestures.onPlayerControls,
                    )
                } else {
                    // Played before the server said where the file is.
                    CircularProgressIndicator(color = IrisAccent)
                }
            },
        )
        state.error != null -> EmptyState(
            title = stringResource(R.string.viewer_error_load),
            message = state.error,
            actionLabel = stringResource(R.string.common_retry),
            onAction = onRetry
        )
        else -> Box(Modifier.fillMaxSize(), Alignment.Center) {
            CircularProgressIndicator(color = IrisAccent)
        }
    }
}

/** An item only on the phone, read straight from its media store URI. */
@Composable
private fun DevicePage(item: ViewerItem.Device, isCurrent: Boolean, gestures: PageGestures, text: PhotoTextState?) {
    val context = LocalContext.current
    val uri = remember(item.uri) { Uri.parse(item.uri) }
    val video = remember(item.uri) { isVideo(context, uri) }
    val audio = remember(item.uri) { isAudio(context, uri) }
    ZoomableMedia(
        // Coil draws a video's frame from its content URI.
        content = MediaContent(key = item.key, image = uri, preview = item.uri, isVideo = video, isAudio = audio, description = stringResource(R.string.viewer_device_media)),
        isCurrent = isCurrent,
        onTap = gestures.onTap,
        onZoomChanged = gestures.onZoomChanged,
        onSwipe = gestures.onSwipe,
        onTurnPage = gestures.onTurnPage,
        text = text,
        video = { LocalVideoPlayer(uri, audio = audio, onControlsShown = gestures.onPlayerControls) },
    )
}

// Custom data source and shutter colour are Media3 APIs marked unstable.
@androidx.annotation.OptIn(markerClass = [androidx.media3.common.util.UnstableApi::class])
@Composable
internal fun VideoStage(
    mediaUrl: String,
    okHttpClient: okhttp3.OkHttpClient,
    audio: Boolean = false,
    onControlsShown: (Boolean) -> Unit = {},
) {
    val context = LocalContext.current
    val lifecycleOwner = LocalLifecycleOwner.current
    val controlsBottomPx = playerControlsBottomPx()

    val exoPlayer = remember(mediaUrl) {
        ExoPlayer.Builder(context)
            .setMediaSourceFactory(
                DefaultMediaSourceFactory(IrisMediaDataSourceFactory(okHttpClient))
            )
            .setAudioAttributes(AudioAttributes.DEFAULT, /* handleAudioFocus = */ true)
            .setHandleAudioBecomingNoisy(true)
            .build()
            .apply {
                setMediaItem(MediaItem.fromUri(mediaUrl))
                prepare()
                // Shown only after the play button was pressed.
                playWhenReady = true
            }
    }

    DisposableEffect(lifecycleOwner, exoPlayer) {
        val observer = LifecycleEventObserver { _, event ->
            when (event) {
                Lifecycle.Event.ON_PAUSE -> exoPlayer.pause()
                else -> Unit
            }
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose {
            lifecycleOwner.lifecycle.removeObserver(observer)
            exoPlayer.release()
        }
    }

    AndroidView(
        factory = { ctx ->
            PlayerView(ctx).apply {
                player = exoPlayer
                useController = true
                setShutterBackgroundColor(AndroidColor.TRANSPARENT)
                followViewerChrome(audio, controlsBottomPx, onControlsShown)
            }
        },
        modifier = Modifier.fillMaxSize()
    )
}

@Composable
private fun RenameDialog(
    currentName: String,
    isWorking: Boolean,
    onDismiss: () -> Unit,
    onConfirm: (String) -> Unit,
) {
    // The server keeps the extension, so editing it here would be a lie.
    var value by remember(currentName) {
        mutableStateOf(currentName.substringBeforeLast('.', currentName))
    }
    androidx.compose.material3.AlertDialog(
        onDismissRequest = onDismiss,
        containerColor = IrisBackground,
        title = { Text(stringResource(R.string.viewer_rename), color = MaterialTheme.colorScheme.onSurface) },
        text = {
            Column {
                OutlinedTextField(
                    value = value,
                    onValueChange = { value = it },
                    singleLine = true,
                    keyboardOptions = KeyboardOptions(imeAction = ImeAction.Done),
                    label = { Text(stringResource(R.string.viewer_rename_label)) }
                )
                Spacer(Modifier.height(8.dp))
                Text(
                    stringResource(R.string.viewer_rename_hint),
                    fontSize = 12.sp,
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
            }
        },
        confirmButton = {
            TextButton(
                onClick = { onConfirm(value.trim()) },
                enabled = !isWorking && value.isNotBlank()
            ) { Text(stringResource(R.string.viewer_rename), color = IrisAccent) }
        },
        dismissButton = {
            TextButton(onClick = onDismiss) { Text(stringResource(R.string.common_cancel)) }
        }
    )
}

/**
 * Light status bar icons while the viewer, black in every theme, is shown, and
 * navigation bar icons that suit what lies under them; the app's own come back
 * when it closes.
 */
@Composable
private fun ViewerSystemBarIcons(darkNavigationIcons: Boolean) {
    val view = LocalView.current
    val controller = remember(view) {
        (view.context as? Activity)?.window?.let { WindowCompat.getInsetsController(it, view) }
    }
    DisposableEffect(controller) {
        val status = controller?.isAppearanceLightStatusBars
        val navigation = controller?.isAppearanceLightNavigationBars
        controller?.isAppearanceLightStatusBars = false
        onDispose {
            status?.let { controller.isAppearanceLightStatusBars = it }
            navigation?.let { controller.isAppearanceLightNavigationBars = it }
        }
    }
    SideEffect { controller?.isAppearanceLightNavigationBars = darkNavigationIcons }
}
