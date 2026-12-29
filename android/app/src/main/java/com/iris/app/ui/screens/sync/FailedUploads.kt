package com.iris.app.ui.screens.sync

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import com.iris.app.R
import com.iris.app.data.model.LocalUploadJob
import com.iris.app.ui.text.countPluralResource

/** What has no copy on the server and will not get one by itself: how many, why, and "try again". */
@Composable
internal fun FailedUploads(
    failed: Int,
    retryable: Int,
    unreadable: Int,
    jobs: List<LocalUploadJob>,
    expanded: Boolean,
    onToggle: () -> Unit,
    onRetry: () -> Unit,
) {
    if (failed == 0 && unreadable == 0) return
    Column(Modifier.fillMaxWidth().padding(top = 8.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        if (unreadable > 0) {
            Text(
                countPluralResource(R.plurals.backup_unreadable_files, unreadable, unreadable),
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.error,
            )
        }
        if (failed > 0) {
            SectionToggle(
                title = stringResource(R.string.backup_counter_failed, failed),
                subtitle = stringResource(R.string.backup_failures_hint),
                expanded = expanded,
                onToggle = onToggle,
            )
            if (retryable > 0) {
                TextButton(onClick = onRetry) { Text(stringResource(R.string.backup_failures_retry, retryable)) }
            }
            if (expanded) jobs.forEach { job -> UploadJobCard(job) }
        }
    }
}
