package com.iris.app.ui.components

import androidx.compose.material3.AlertDialog
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.res.stringResource
import com.iris.app.R
import com.iris.app.ui.text.appString
import retrofit2.HttpException

/** Asks for an album's name, for a new album or to rename one ([current]). */
@Composable
fun AlbumNameDialog(title: String, current: String = "", onDismiss: () -> Unit, onConfirm: (String) -> Unit) {
    var name by remember { mutableStateOf(current) }
    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text(title) },
        text = {
            OutlinedTextField(
                value = name,
                onValueChange = { name = it },
                singleLine = true,
                label = { Text(stringResource(R.string.album_name_label)) },
            )
        },
        confirmButton = {
            TextButton(
                enabled = name.isNotBlank() && name.trim() != current,
                onClick = { onConfirm(name.trim()) },
            ) { Text(stringResource(R.string.common_ok)) }
        },
        dismissButton = { TextButton(onClick = onDismiss) { Text(stringResource(R.string.common_cancel)) } },
    )
}

/** Why an album could not be made or renamed. */
fun albumError(cause: Throwable): String =
    appString(if ((cause as? HttpException)?.code() == 409) R.string.album_name_taken else R.string.album_error_change)
