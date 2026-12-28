package com.iris.app.ui.screens.detail

import androidx.media3.common.AudioAttributes
import android.content.ClipData
import android.content.Context
import android.content.Intent
import android.graphics.Color as AndroidColor
import android.net.Uri
import android.view.View
import androidx.compose.foundation.ScrollState
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.navigationBars
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.CloudDone
import androidx.compose.material.icons.outlined.CloudOff
import androidx.compose.material.icons.outlined.CloudUpload
import androidx.compose.material.icons.outlined.ErrorOutline
import androidx.compose.material.icons.outlined.ExpandLess
import androidx.compose.material.icons.outlined.ExpandMore
import androidx.compose.material.icons.outlined.Image
import androidx.compose.material.icons.outlined.SyncDisabled
import androidx.compose.material.icons.outlined.Movie
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.media3.common.MediaItem
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.ui.PlayerView
import com.iris.app.R
import com.iris.app.data.local.DeviceBackupState
import com.iris.app.data.local.DeviceMediaDetails
import com.iris.app.ui.screens.gallery.NotInBackupNotice

/** The panel for a device item: the date, where it stands with the backup, the copy on the phone and the file. */
@Composable
internal fun DeviceMediaSheet(
    details: DeviceMediaDetails,
    backup: DeviceBackupState?,
    notInBackup: NotInBackupNotice?,
) {
    val scroll = remember(details) { ScrollState(0) }
    var fileExpanded by remember(details) { mutableStateOf(false) }
    Column(
        modifier = Modifier
            .fillMaxWidth()
            .verticalScroll(scroll)
            .padding(horizontal = 20.dp)
            .navigationBarsPadding()
            .padding(bottom = 24.dp)
    ) {
        Text(
            text = ViewerTitle.fullDate(null, details.takenAtMillis?.let { it / 1000.0 }) ?: stringResource(R.string.detail_unknown_date),
            fontSize = 19.sp,
            color = MaterialTheme.colorScheme.onSurface,
            modifier = Modifier.padding(top = 4.dp, bottom = 4.dp)
        )

        Spacer(Modifier.height(20.dp))
        Text(
            stringResource(R.string.detail_title),
            fontSize = 19.sp,
            color = MaterialTheme.colorScheme.onSurface,
            modifier = Modifier.padding(bottom = 10.dp)
        )

        BackupCard(backup, notInBackup)
        Spacer(Modifier.height(4.dp))
        DeviceCopyCard(details)
        Spacer(Modifier.height(4.dp))

        DetailCard(
            icon = if (details.isVideo) Icons.Outlined.Movie else Icons.Outlined.Image,
            onClick = { fileExpanded = !fileExpanded },
            trailing = {
                Icon(
                    if (fileExpanded) Icons.Outlined.ExpandLess else Icons.Outlined.ExpandMore,
                    contentDescription = stringResource(if (fileExpanded) R.string.detail_show_less else R.string.detail_show_more),
                    tint = MaterialTheme.colorScheme.onSurfaceVariant
                )
            }
        ) {
            Text(
                details.name,
                fontSize = 16.sp,
                color = MaterialTheme.colorScheme.onSurface,
                maxLines = if (fileExpanded) Int.MAX_VALUE else 2,
                overflow = TextOverflow.Ellipsis
            )
            val width = details.width
            val height = details.height
            val facts = listOfNotNull(
                if (width != null && height != null) megapixels(width, height) else null,
                if (width != null && height != null) "$width × $height" else null,
                details.durationMillis?.let(::formatDuration),
            )
            if (facts.isNotEmpty()) {
                Spacer(Modifier.height(6.dp))
                Row { facts.forEach { SmallChip(it); Spacer(Modifier.width(8.dp)) } }
            }
            if (fileExpanded) {
                Spacer(Modifier.height(8.dp))
                details.mimeType?.let { DetailLine(stringResource(R.string.detail_type), it) }
                details.ownerPackage?.let { DetailLine(stringResource(R.string.detail_created_by), appLabel(it)) }
            }
        }
    }
}

internal fun shouldShowNotInBackupCard(
    backup: DeviceBackupState?,
    notInBackup: NotInBackupNotice?,
): Boolean = notInBackup != null && (backup == null || backup == DeviceBackupState.NOT_QUEUED)

@Composable
internal fun BackupCard(backup: DeviceBackupState?, notInBackup: NotInBackupNotice?) {
    val showNotInBackup = shouldShowNotInBackupCard(backup, notInBackup)
    val (icon, title, note) = when {
        backup == DeviceBackupState.SAVED -> Triple(Icons.Outlined.CloudDone, stringResource(R.string.backup_card_saved), stringResource(R.string.backup_card_saved_note))
        backup == DeviceBackupState.SENDING -> Triple(Icons.Outlined.CloudUpload, stringResource(R.string.backup_card_sending), null)
        backup == DeviceBackupState.QUEUED -> Triple(Icons.Outlined.CloudUpload, stringResource(R.string.backup_card_queued), stringResource(R.string.backup_card_queued_note))
        backup == DeviceBackupState.FAILED_PROCESSING ->
            Triple(Icons.Outlined.ErrorOutline, stringResource(R.string.backup_card_processing_failed), stringResource(R.string.backup_card_processing_failed_note))
        backup == DeviceBackupState.FAILED ->
            Triple(Icons.Outlined.ErrorOutline, stringResource(R.string.backup_card_failed), stringResource(R.string.backup_card_failed_note))
        showNotInBackup -> Triple(Icons.Outlined.CloudOff, stringResource(R.string.backup_card_not_in_backup), notInBackup!!.message)
        else -> Triple(Icons.Outlined.CloudOff, stringResource(R.string.backup_card_not_yet), stringResource(R.string.backup_card_not_yet_note))
    }
    DetailCard(icon = icon) {
        Text(title, fontSize = 16.sp, color = MaterialTheme.colorScheme.onSurface)
        note?.let { Text(it, fontSize = 14.sp, color = MaterialTheme.colorScheme.onSurfaceVariant) }
        if (showNotInBackup) {
            TextButton(onClick = notInBackup!!.onInclude, modifier = Modifier.padding(top = 2.dp)) {
                Text(stringResource(R.string.local_media_include_folder), fontSize = 15.sp)
            }
        }
    }
}

@Composable
internal fun NotInBackupBanner(notice: NotInBackupNotice) {
    Surface(
        color = MaterialTheme.colorScheme.surfaceVariant,
        shape = RoundedCornerShape(12.dp),
        modifier = Modifier
            .fillMaxWidth()
            .padding(horizontal = 16.dp, vertical = 8.dp)
    ) {
        Row(
            modifier = Modifier.padding(horizontal = 14.dp, vertical = 10.dp),
            verticalAlignment = Alignment.CenterVertically
        ) {
            Icon(
                Icons.Outlined.SyncDisabled,
                contentDescription = null,
                tint = MaterialTheme.colorScheme.onSurfaceVariant
            )
            Text(
                text = notice.message,
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
                modifier = Modifier
                    .weight(1f)
                    .padding(horizontal = 10.dp)
            )
            TextButton(onClick = notice.onInclude) {
                Text(stringResource(R.string.local_media_include_folder))
            }
        }
    }
}

/** "1:05", the way a player shows a length. */
internal fun formatDuration(millis: Long): String {
    val seconds = millis / 1000
    val hours = seconds / 3600
    return if (hours > 0) {
        "%d:%02d:%02d".format(hours, (seconds % 3600) / 60, seconds % 60)
    } else {
        "%d:%02d".format(seconds / 60, seconds % 60)
    }
}

/** Shares the phone's own file: it is already here, nothing to fetch. */
internal fun shareDeviceMedia(context: Context, uri: Uri, mimeType: String?) {
    val send = Intent(Intent.ACTION_SEND).apply {
        type = mimeType ?: context.contentResolver.getType(uri) ?: "image/*"
        putExtra(Intent.EXTRA_STREAM, uri)
        clipData = ClipData.newRawUri(null, uri)
        addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
    }
    context.startActivity(
        Intent.createChooser(send, context.getString(R.string.viewer_share)).addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
    )
}

internal fun isVideo(context: Context, uri: Uri): Boolean = runCatching {
    context.contentResolver.getType(uri)?.startsWith("video/") == true
}.getOrDefault(false)

internal fun isAudio(context: Context, uri: Uri): Boolean = runCatching {
    context.contentResolver.getType(uri)?.startsWith("audio/") == true
}.getOrDefault(false)

/** Height of the viewer's action bar above the navigation bar, which the player's controls clear. */
private val VIEWER_ACTION_BAR_HEIGHT = 80.dp

/** How far from the bottom the player's controls sit: above the viewer's action bar. */
@Composable
internal fun playerControlsBottomPx(): Int {
    val density = LocalDensity.current
    return WindowInsets.navigationBars.getBottom(density) + with(density) { VIEWER_ACTION_BAR_HEIGHT.roundToPx() }
}

/**
 * Ties the player's controls to the viewer's bars. A playing player takes every
 * tap, so the viewer never saw one and its bars stayed over the media; now a tap
 * shows or hides both together, and the controls sit above the action bar
 * instead of under it. An audio has no picture to look at, so its controls do
 * not hide on their own, but a tap still hides them.
 */
@androidx.annotation.OptIn(markerClass = [androidx.media3.common.util.UnstableApi::class])
internal fun PlayerView.followViewerChrome(audio: Boolean, controlsBottomPx: Int, onControlsShown: (Boolean) -> Unit) {
    if (audio) controllerShowTimeoutMs = 0
    controllerHideOnTouch = true
    findViewById<View>(androidx.media3.ui.R.id.exo_controller)?.setPadding(0, 0, 0, controlsBottomPx)
    setControllerVisibilityListener(
        PlayerView.ControllerVisibilityListener { visibility -> onControlsShown(visibility == View.VISIBLE) }
    )
    // Playback starts with the bars up, so the controls start shown with them.
    showController()
}

@androidx.annotation.OptIn(markerClass = [androidx.media3.common.util.UnstableApi::class])
@Composable
internal fun LocalVideoPlayer(uri: Uri, audio: Boolean = false, onControlsShown: (Boolean) -> Unit = {}) {
    val controlsBottomPx = playerControlsBottomPx()
    val context = LocalContext.current
    val lifecycleOwner = LocalLifecycleOwner.current
    val exoPlayer = remember(uri) {
        ExoPlayer.Builder(context)
            .setAudioAttributes(AudioAttributes.DEFAULT, /* handleAudioFocus = */ true)
            .setHandleAudioBecomingNoisy(true)
            .build().apply {
            setMediaItem(MediaItem.fromUri(uri))
            playWhenReady = true
            prepare()
        }
    }
    DisposableEffect(lifecycleOwner, exoPlayer) {
        val observer = LifecycleEventObserver { _, event ->
            if (event == Lifecycle.Event.ON_PAUSE) exoPlayer.pause()
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose {
            lifecycleOwner.lifecycle.removeObserver(observer)
            exoPlayer.release()
        }
    }
    AndroidView(
        factory = { viewContext ->
            PlayerView(viewContext).apply {
                player = exoPlayer
                useController = true
                // An audio's music icon stays visible behind the player.
                setShutterBackgroundColor(if (audio) AndroidColor.TRANSPARENT else AndroidColor.BLACK)
                followViewerChrome(audio, controlsBottomPx, onControlsShown)
            }
        },
        modifier = Modifier.fillMaxSize()
    )
}
