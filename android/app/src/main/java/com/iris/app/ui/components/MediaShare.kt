package com.iris.app.ui.components

import androidx.compose.runtime.Composable
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.ui.platform.LocalContext
import com.iris.app.IrisApplication
import com.iris.app.R
import com.iris.app.data.MediaSharer
import com.iris.app.data.model.MediaRecord
import kotlinx.coroutines.launch

/**
 * "Compartilhar", shared by every viewer: fetches the item and opens the
 * system share sheet with the file itself. Returns `share(url, fileName)`,
 * where `url` is absolute.
 */
@Composable
fun rememberMediaShare(onNotice: (String) -> Unit): (String, String) -> Unit {
    val context = LocalContext.current
    val apiClient = (context.applicationContext as IrisApplication).apiClient
    val scope = rememberCoroutineScope()
    return { url, fileName ->
        onNotice(context.getString(R.string.share_preparing))
        scope.launch {
            when (val result = MediaSharer(context, apiClient).prepare(url, fileName)) {
                is MediaSharer.Result.Ready -> context.startActivity(result.intent)
                is MediaSharer.Result.Failed -> onNotice(context.getString(R.string.share_failed, result.reason))
            }
        }
    }
}

/** Shares several library items in one go, as a list gave them. */
@Composable
fun rememberMediaShareAll(onNotice: (String) -> Unit): (List<MediaRecord>) -> Unit {
    val context = LocalContext.current
    val application = context.applicationContext as IrisApplication
    val apiClient = application.apiClient
    val scope = rememberCoroutineScope()
    return { records ->
        onNotice(context.getString(R.string.share_preparing))
        scope.launch {
            val items = filesToShare(records, application.irisRepository::getRecordDetail).getOrElse { error ->
                val reason = error.localizedMessage ?: context.getString(R.string.share_error_prepare)
                onNotice(context.getString(R.string.share_failed, reason))
                return@launch
            }
            val urls = items.map { (path, name) -> apiClient.resolveMediaUrl(path) to name }
            when (val result = MediaSharer(context, apiClient).prepareAll(urls)) {
                is MediaSharer.Result.Ready -> context.startActivity(result.intent)
                is MediaSharer.Result.Failed -> onNotice(context.getString(R.string.share_failed, result.reason))
            }
        }
    }
}

/**
 * The (server path, file name) of each record. A list may carry no path (the
 * server then looks for no file), so it is asked of the item itself; the first
 * item that cannot be read fails the whole share. The stable id goes with the
 * position, which moves when the library changes and would share another photo.
 */
internal suspend fun filesToShare(
    records: List<MediaRecord>,
    detail: suspend (index: Int, dbId: Int?) -> Result<MediaRecord>,
): Result<List<Pair<String?, String>>> = Result.success(
    records.map { record ->
        val full = if (record.filePath != null) record else detail(record.index, record.dbId).getOrElse { return Result.failure(it) }
        full.filePath to record.cleanFilename
    }
)

private val MediaRecord.filePath: String?
    get() = (resolvedPath ?: caminho)?.takeIf { it.isNotBlank() }
