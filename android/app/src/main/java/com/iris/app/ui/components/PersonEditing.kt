package com.iris.app.ui.components

import android.widget.Toast
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.CheckCircle
import androidx.compose.material.icons.filled.Person
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import coil.compose.AsyncImage
import com.iris.app.IrisApplication
import com.iris.app.R
import com.iris.app.data.model.DetectedFace
import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.Person
import com.iris.app.ui.text.appString
import com.iris.app.ui.theme.IrisAccent
import kotlinx.coroutines.launch

/** A person's face, or one of their photos when they are known only by marks. */
@Composable
fun PersonAvatar(person: Person?, faceId: Int? = person?.coverFaceId, size: Int = 44) {
    val apiClient = (LocalContext.current.applicationContext as IrisApplication).apiClient
    val model = when {
        faceId != null -> apiClient.resolveFaceThumbnailUrl(faceId)
        !person?.coverThumbnailUrl.isNullOrBlank() -> apiClient.resolveThumbnailUrl(person?.coverThumbnailUrl)
        else -> null
    }
    Box(
        modifier = Modifier
            .size(size.dp)
            .clip(CircleShape)
            .background(MaterialTheme.colorScheme.surfaceVariant),
        contentAlignment = Alignment.Center,
    ) {
        if (model != null) {
            AsyncImage(
                model = model,
                contentDescription = null,
                contentScale = ContentScale.Crop,
                modifier = Modifier.size(size.dp),
            )
        } else {
            Icon(
                Icons.Default.Person,
                contentDescription = null,
                tint = MaterialTheme.colorScheme.onSurfaceVariant,
                modifier = Modifier.size((size / 2).dp),
            )
        }
    }
}

/**
 * Who it is: one of the people Iris knows, or a new name. [onPicked] gets the
 * person's id (a new name is created first). [exclude] leaves one person out,
 * as when moving a face away from them.
 */
@Composable
fun PersonPickerDialog(
    title: String,
    onDismiss: () -> Unit,
    onPicked: (Int) -> Unit,
    exclude: Int? = null,
) {
    val context = LocalContext.current
    val repository = (context.applicationContext as IrisApplication).irisRepository
    val scope = rememberCoroutineScope()
    var persons by remember { mutableStateOf<Result<List<Person>>?>(null) }
    var newName by remember { mutableStateOf("") }
    var creating by remember { mutableStateOf(false) }
    LaunchedEffect(Unit) { persons = repository.getAllPersons() }

    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text(title) },
        text = {
            Column {
                OutlinedTextField(
                    value = newName,
                    onValueChange = { newName = it },
                    singleLine = true,
                    label = { Text(stringResource(R.string.people_new_person)) },
                    modifier = Modifier.fillMaxWidth(),
                    trailingIcon = {
                        TextButton(
                            enabled = newName.isNotBlank() && !creating,
                            onClick = {
                                creating = true
                                scope.launch {
                                    repository.createPerson(newName)
                                        .onSuccess(onPicked)
                                        .onFailure {
                                            creating = false
                                            Toast.makeText(context, appString(R.string.people_error), Toast.LENGTH_SHORT).show()
                                        }
                                }
                            },
                        ) { Text(stringResource(R.string.people_create)) }
                    },
                )
                Spacer(Modifier.size(8.dp))
                val result = persons
                when {
                    result == null -> CircularProgressIndicator(color = IrisAccent)
                    result.isFailure -> Text(stringResource(R.string.persons_error_load))
                    else -> Column(Modifier.heightIn(max = 320.dp).verticalScroll(rememberScrollState())) {
                        result.getOrDefault(emptyList()).filter { it.id != exclude }.forEach { person ->
                            Row(
                                Modifier
                                    .fillMaxWidth()
                                    .clickable { onPicked(person.id) }
                                    .padding(vertical = 8.dp),
                                verticalAlignment = Alignment.CenterVertically,
                            ) {
                                PersonAvatar(person, size = 40)
                                Spacer(Modifier.width(12.dp))
                                Text(
                                    person.name.ifBlank { stringResource(R.string.person_fallback_name, person.id) },
                                    fontWeight = FontWeight.SemiBold,
                                    maxLines = 1,
                                    overflow = TextOverflow.Ellipsis,
                                )
                            }
                        }
                    }
                }
            }
        },
        confirmButton = {},
        dismissButton = { TextButton(onClick = onDismiss) { Text(stringResource(R.string.common_cancel)) } },
    )
}

/**
 * Who is in this photo, to correct: each face found ("é outra pessoa", "não é
 * fulano"), the people marked by hand, and a way to mark someone the AI did not
 * find. Every correction also teaches the grouping. [onChanged] runs after one.
 */
@Composable
fun MediaPeopleDialog(
    record: MediaRecord,
    onDismiss: () -> Unit,
    onChanged: () -> Unit,
    /** Opens a person's photos. */
    onPersonClick: (Int, String) -> Unit = { _, _ -> },
    /** Opens the photos with a face like this one, of someone not identified. */
    onFaceClick: (Int) -> Unit = {},
) {
    val context = LocalContext.current
    val repository = (context.applicationContext as IrisApplication).irisRepository
    val scope = rememberCoroutineScope()
    var revision by remember { mutableIntStateOf(0) }
    var faces by remember { mutableStateOf<List<DetectedFace>?>(null) }
    var people by remember { mutableStateOf<Map<Int, Person>>(emptyMap()) }
    var marked by remember { mutableStateOf(record.persons.filter { it.marked }) }
    // A face being moved to another person, or -1 to mark someone on the photo.
    var picking by remember { mutableStateOf<Int?>(null) }
    val toast: (Int) -> Unit = { Toast.makeText(context, appString(it), Toast.LENGTH_SHORT).show() }

    LaunchedEffect(revision) {
        faces = repository.getRecordFaces(record.index, record.dbId).getOrDefault(emptyList())
        people = repository.getAllPersons().getOrDefault(emptyList()).associateBy { it.id }
        // The record's list is from when the viewer opened: ask again after a change.
        if (revision > 0) {
            repository.getRecordDetail(record.index, record.dbId).onSuccess { fresh -> marked = fresh.persons.filter { it.marked } }
        }
    }

    fun changed(result: Result<*>, done: Int) {
        result.onSuccess {
            toast(done)
            revision++
            onChanged()
        }.onFailure { toast(R.string.people_error) }
    }

    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text(stringResource(R.string.people_in_photo)) },
        text = {
            val found = faces
            Column(Modifier.heightIn(max = 420.dp).verticalScroll(rememberScrollState())) {
                when {
                    found == null -> CircularProgressIndicator(color = IrisAccent)
                    found.isEmpty() -> Text(
                        stringResource(R.string.people_no_faces),
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                        fontSize = 14.sp,
                    )
                    else -> found.forEach { face ->
                        val person = face.personId?.let { people[it] }
                        val name = when {
                            face.personId == null -> stringResource(R.string.people_nobody)
                            person?.name.isNullOrBlank() -> stringResource(R.string.detail_no_name)
                            else -> person!!.name
                        }
                        val open = {
                            onDismiss()
                            face.personId?.let { onPersonClick(it, person?.name.orEmpty()) } ?: onFaceClick(face.id)
                        }
                        Row(Modifier.fillMaxWidth().padding(vertical = 6.dp), verticalAlignment = Alignment.CenterVertically) {
                            Box(Modifier.clickable(onClick = open)) { PersonAvatar(person, faceId = face.id) }
                            Spacer(Modifier.width(12.dp))
                            Column(Modifier.weight(1f)) {
                                Row(Modifier.clickable(onClick = open), verticalAlignment = Alignment.CenterVertically) {
                                    Text(name, fontWeight = FontWeight.SemiBold, maxLines = 1, overflow = TextOverflow.Ellipsis)
                                    if (face.confirmed) {
                                        Spacer(Modifier.width(4.dp))
                                        Icon(
                                            Icons.Default.CheckCircle,
                                            contentDescription = stringResource(R.string.people_confirmed),
                                            tint = IrisAccent,
                                            modifier = Modifier.size(16.dp),
                                        )
                                    }
                                }
                                Row(horizontalArrangement = Arrangement.spacedBy(4.dp)) {
                                    TextButton(onClick = { picking = face.id }) {
                                        Text(
                                            stringResource(if (face.personId == null) R.string.people_who_is else R.string.people_someone_else),
                                            fontSize = 13.sp,
                                        )
                                    }
                                    if (face.personId == null) {
                                        TextButton(onClick = open) {
                                            Text(stringResource(R.string.people_find_face), fontSize = 13.sp)
                                        }
                                    } else {
                                        TextButton(onClick = {
                                            scope.launch { changed(repository.rejectFace(face.id), R.string.people_rejected) }
                                        }) { Text(stringResource(R.string.people_not_them), fontSize = 13.sp) }
                                    }
                                }
                            }
                        }
                    }
                }
                marked.forEach { mark ->
                    Row(Modifier.fillMaxWidth().padding(vertical = 6.dp), verticalAlignment = Alignment.CenterVertically) {
                        PersonAvatar(people[mark.id])
                        Spacer(Modifier.width(12.dp))
                        Column(Modifier.weight(1f)) {
                            Text(
                                mark.name.ifBlank { stringResource(R.string.detail_no_name) },
                                fontWeight = FontWeight.SemiBold,
                            )
                            Text(
                                stringResource(R.string.people_marked_by_you),
                                fontSize = 12.sp,
                                color = MaterialTheme.colorScheme.onSurfaceVariant,
                            )
                        }
                        TextButton(onClick = {
                            val dbId = record.dbId ?: return@TextButton
                            scope.launch { changed(repository.removePersonMedia(mark.id, listOf(dbId)), R.string.people_unmarked) }
                        }) { Text(stringResource(R.string.people_unmark), fontSize = 13.sp) }
                    }
                }
            }
        },
        confirmButton = {
            if (record.dbId != null) {
                TextButton(onClick = { picking = -1 }) { Text(stringResource(R.string.people_mark)) }
            }
        },
        dismissButton = { TextButton(onClick = onDismiss) { Text(stringResource(R.string.common_close)) } },
    )

    picking?.let { target ->
        val face = faces?.firstOrNull { it.id == target }
        PersonPickerDialog(
            title = stringResource(if (target == -1) R.string.people_who_appears else R.string.people_who_is),
            exclude = face?.personId,
            onDismiss = { picking = null },
            onPicked = { personId ->
                picking = null
                scope.launch {
                    if (target == -1) {
                        val dbId = record.dbId ?: return@launch
                        changed(repository.addPersonMedia(personId, listOf(dbId)), R.string.people_marked)
                    } else {
                        changed(repository.assignFace(target, personId), R.string.people_assigned)
                    }
                }
            },
        )
    }
}
