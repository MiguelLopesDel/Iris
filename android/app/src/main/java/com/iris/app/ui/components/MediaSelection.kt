package com.iris.app.ui.components

import androidx.compose.runtime.rememberCoroutineScope
import android.widget.Toast
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.RowScope
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Add
import androidx.compose.material.icons.filled.CheckCircle
import androidx.compose.material.icons.filled.Close
import androidx.compose.material.icons.filled.MoreVert
import androidx.compose.material.icons.filled.Person
import androidx.compose.material.icons.outlined.Circle
import androidx.compose.material.icons.outlined.Delete
import androidx.compose.material.icons.outlined.PhotoAlbum
import androidx.compose.material.icons.outlined.Share
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.runtime.Composable
import androidx.compose.runtime.Stable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.produceState
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.iris.app.IrisApplication
import com.iris.app.R
import com.iris.app.data.LibraryChanges
import com.iris.app.data.model.IrisCollection
import com.iris.app.data.model.MediaRecord
import com.iris.app.ui.screens.gallery.GallerySelection
import com.iris.app.ui.screens.spaces.SpacePickerDialog
import com.iris.app.ui.text.appPlural
import com.iris.app.ui.text.appString
import com.iris.app.ui.text.countPluralResource
import com.iris.app.ui.theme.IrisAccent
import com.iris.app.ui.theme.IrisBackground
import com.iris.app.ui.theme.IrisDanger
import kotlinx.coroutines.launch

/**
 * Several items chosen on a screen, the same way everywhere: a long press
 * starts, each tap adds or removes, Back or the close button cancels.
 * [K] is whatever the screen keys its items by (a record index, an item id).
 */
@Stable
class Selection<K> {
    var keys by mutableStateOf(emptySet<K>())
        private set

    val active: Boolean get() = keys.isNotEmpty()

    fun toggle(key: K) {
        keys = if (key in keys) keys - key else keys + key
    }

    fun clear() {
        keys = emptySet()
    }
}

@Composable
fun <K> rememberSelection(): Selection<K> {
    val selection = remember { Selection<K>() }
    BackHandler(enabled = selection.active) { selection.clear() }
    return selection
}

/** The top bar while choosing: how many are chosen, a way out, and what can be done with them. */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun SelectionTopBar(count: Int, onCancel: () -> Unit, actions: @Composable RowScope.() -> Unit) {
    TopAppBar(
        navigationIcon = {
            IconButton(onClick = onCancel) {
                Icon(Icons.Default.Close, contentDescription = stringResource(R.string.gallery_cancel_selection))
            }
        },
        title = { Text(countPluralResource(R.plurals.gallery_selected_count, count, count)) },
        actions = actions,
        colors = TopAppBarDefaults.topAppBarColors(containerColor = IrisBackground),
    )
}

/** The round mark in a chosen or choosable cell's corner, for grids that do not use [MediaCard]. */
@Composable
fun SelectionMark(selected: Boolean, modifier: Modifier = Modifier) {
    Icon(
        imageVector = if (selected) Icons.Filled.CheckCircle else Icons.Outlined.Circle,
        contentDescription = stringResource(if (selected) R.string.viewer_selected else R.string.viewer_not_selected),
        tint = if (selected) IrisAccent else Color.White,
        modifier = modifier
            .padding(6.dp)
            .size(24.dp)
            .background(if (selected) Color.White else Color.Black.copy(alpha = 0.3f), CircleShape),
    )
}

/**
 * What can be done with chosen items of one's own library, on any screen that
 * shows them: share, send to a group, add to an album, move to the trash.
 * Items only on the phone take no part. [onFinished] ends the selection;
 * [onLibraryChanged] runs after the library itself changed (the trash), so
 * the screen reloads.
 *
 * A screen adds its own: [primary] buttons come first (an album's "remove
 * from album"), [menu] items go in the overflow menu with "add to an album",
 * so the bar keeps room for the count on a phone.
 */
@Composable
fun RowScope.LibrarySelectionActions(
    records: List<MediaRecord>,
    onFinished: () -> Unit,
    onLibraryChanged: () -> Unit = {},
    primary: @Composable RowScope.() -> Unit = {},
    menu: @Composable (dismiss: () -> Unit) -> Unit = {},
) {
    val context = LocalContext.current
    val application = context.applicationContext as IrisApplication
    val repository = application.irisRepository
    // Not the bar's own scope: finishing the selection removes the bar, which
    // cancelled the request it had just started.
    val scope = application.userActionScope
    val toast: (String) -> Unit = { Toast.makeText(application, it, Toast.LENGTH_SHORT).show() }
    val shareAll = rememberMediaShareAll(toast)
    val dbIds = records.mapNotNull { record -> record.dbId.takeIf { record.deviceUri == null } }
    var pickingSpace by remember { mutableStateOf(false) }
    var pickingAlbum by remember { mutableStateOf(false) }
    var pickingPerson by remember { mutableStateOf(false) }
    var confirmingTrash by remember { mutableStateOf(false) }
    var menuOpen by remember { mutableStateOf(false) }

    primary()
    IconButton(onClick = { shareAll(records.filter { it.deviceUri == null }) }) {
        Icon(Icons.Outlined.Share, contentDescription = stringResource(R.string.gallery_share))
    }
    IconButton(onClick = { pickingSpace = true }) {
        Icon(Icons.Default.Add, contentDescription = stringResource(R.string.gallery_add_to_group))
    }
    IconButton(onClick = { confirmingTrash = true }) {
        Icon(Icons.Outlined.Delete, contentDescription = stringResource(R.string.gallery_trash_confirm))
    }
    Box {
        IconButton(onClick = { menuOpen = true }) {
            Icon(Icons.Default.MoreVert, contentDescription = stringResource(R.string.selection_more))
        }
        DropdownMenu(expanded = menuOpen, onDismissRequest = { menuOpen = false }) {
            DropdownMenuItem(
                text = { Text(stringResource(R.string.selection_add_to_album)) },
                leadingIcon = { Icon(Icons.Outlined.PhotoAlbum, contentDescription = null) },
                onClick = { menuOpen = false; pickingAlbum = true },
            )
            DropdownMenuItem(
                text = { Text(stringResource(R.string.people_mark)) },
                leadingIcon = { Icon(Icons.Default.Person, contentDescription = null) },
                onClick = { menuOpen = false; pickingPerson = true },
            )
            menu { menuOpen = false }
        }
    }

    if (pickingSpace) {
        SpacePickerDialog(
            repository = repository,
            onDismiss = { pickingSpace = false },
            onPick = { space ->
                pickingSpace = false
                onFinished()
                scope.launch {
                    var created = 0
                    var already = 0
                    var failed = 0
                    for (dbId in dbIds) {
                        repository.addToSpace(space.id, dbId)
                            .onSuccess { if (it.created) created++ else already++ }
                            .onFailure { failed++ }
                    }
                    toast(GallerySelection.addedSummary(space.name, created, already, failed))
                }
            },
        )
    }

    if (pickingAlbum) {
        AlbumPickerDialog(
            onDismiss = { pickingAlbum = false },
            onPick = { album ->
                pickingAlbum = false
                onFinished()
                scope.launch {
                    repository.addToCollection(album.id, dbIds)
                        .onSuccess { toast(appPlural(R.plurals.selection_added_to_album, dbIds.size, dbIds.size, album.name)) }
                        .onFailure { toast(appString(R.string.selection_error_album)) }
                }
            },
        )
    }

    if (pickingPerson) {
        // Who appears in these: also where the AI found no face of theirs.
        PersonPickerDialog(
            title = stringResource(R.string.people_who_appears),
            onDismiss = { pickingPerson = false },
            onPicked = { personId ->
                pickingPerson = false
                onFinished()
                scope.launch {
                    repository.addPersonMedia(personId, dbIds)
                        .onSuccess { toast(appString(R.string.people_marked_count, it)) }
                        .onFailure { toast(appString(R.string.people_error)) }
                }
            },
        )
    }

    if (confirmingTrash) {
        AlertDialog(
            onDismissRequest = { confirmingTrash = false },
            title = { Text(countPluralResource(R.plurals.gallery_trash_title, dbIds.size, dbIds.size)) },
            text = { Text(stringResource(R.string.gallery_trash_message)) },
            confirmButton = {
                TextButton(onClick = {
                    confirmingTrash = false
                    onFinished()
                    scope.launch {
                        repository.moveToTrash(dbIds)
                            .onSuccess { moved ->
                                LibraryChanges.movedToTrash(dbIds)
                                onLibraryChanged()
                                toast(appPlural(R.plurals.gallery_trashed_count, moved, moved))
                            }
                            .onFailure { toast(appString(R.string.gallery_error_trash)) }
                    }
                }) { Text(stringResource(R.string.gallery_trash_confirm), color = IrisDanger) }
            },
            dismissButton = {
                TextButton(onClick = { confirmingTrash = false }) { Text(stringResource(R.string.common_cancel)) }
            },
        )
    }
}

/** One of the person's own albums to add items to. */
@Composable
private fun AlbumPickerDialog(onDismiss: () -> Unit, onPick: (IrisCollection) -> Unit) {
    val repository = (LocalContext.current.applicationContext as IrisApplication).irisRepository
    val loaded by produceState<Result<List<IrisCollection>>?>(initialValue = null) {
        value = repository.getCollections()
    }
    val scope = rememberCoroutineScope()
    val context = LocalContext.current
    var naming by remember { mutableStateOf(false) }
    if (naming) {
        AlbumNameDialog(
            title = stringResource(R.string.album_new),
            onDismiss = { naming = false },
            onConfirm = { name ->
                naming = false
                scope.launch {
                    repository.createCollection(name)
                        .onSuccess { onPick(IrisCollection(id = it, name = name)) }
                        .onFailure { Toast.makeText(context, albumError(it), Toast.LENGTH_SHORT).show() }
                }
            },
        )
        return
    }
    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text(stringResource(R.string.selection_album_picker_title)) },
        text = {
            val result = loaded
            when {
                result == null -> CircularProgressIndicator(color = IrisAccent)
                result.isFailure -> Text(stringResource(R.string.collections_error_load_server))
                result.getOrDefault(emptyList()).isEmpty() -> Text(stringResource(R.string.selection_album_none))
                else -> Column(Modifier.heightIn(max = 360.dp).verticalScroll(rememberScrollState())) {
                    result.getOrDefault(emptyList()).forEach { album ->
                        Row(
                            Modifier.fillMaxWidth().clickable { onPick(album) }.padding(vertical = 12.dp),
                            verticalAlignment = Alignment.CenterVertically,
                        ) {
                            Icon(Icons.Outlined.PhotoAlbum, contentDescription = null, tint = IrisAccent)
                            Spacer(Modifier.size(12.dp))
                            Text(album.name, fontWeight = FontWeight.SemiBold)
                        }
                    }
                }
            }
        },
        confirmButton = {
            TextButton(onClick = { naming = true }) { Text(stringResource(R.string.album_new)) }
        },
        dismissButton = { TextButton(onClick = onDismiss) { Text(stringResource(R.string.common_cancel)) } },
    )
}
