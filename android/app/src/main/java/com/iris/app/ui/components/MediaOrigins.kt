package com.iris.app.ui.components

import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.platform.LocalContext
import androidx.lifecycle.compose.LifecycleResumeEffect
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.iris.app.IrisApplication
import com.iris.app.data.model.MediaOriginIndex
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

/**
 * Where each server item lives, for screens other than the gallery (albums,
 * people, search, similar photos), read from this device's upload history as
 * the gallery does.
 *
 * Null until the history has been read, and for no signed-in account: a card
 * then shows no badge rather than claiming an item is only on Iris. Read again
 * each time the screen comes back, since uploads go on in the background.
 */
@Composable
fun rememberMediaOrigins(): MediaOriginIndex? {
    val application = LocalContext.current.applicationContext as? IrisApplication ?: return null
    val account by application.credentialsStore.accountIdentity.collectAsStateWithLifecycle()
    var origins by remember(account) { mutableStateOf<MediaOriginIndex?>(null) }
    LifecycleResumeEffect(account) {
        val scope = CoroutineScope(Dispatchers.Main)
        val expected = account
        if (expected != null) {
            scope.launch {
                val computed = runCatching {
                    val jobs = application.irisRepository.getUploadQueue(expected)
                    val recognized = application.dbHelper.getRecognizedMedia(expected)
                    withContext(Dispatchers.Default) { MediaOriginIndex.from(jobs, recognized) }
                }.getOrNull()
                if (computed != null) origins = computed
            }
        }
        onPauseOrDispose { scope.cancel() }
    }
    return origins
}
