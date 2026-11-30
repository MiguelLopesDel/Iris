package com.iris.app.data.sync

import android.content.Context
import android.os.BatteryManager
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkInfo
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import androidx.work.workDataOf
import com.iris.app.IrisApplication
import com.iris.app.data.local.DeviceGalleryReader
import com.iris.app.data.model.KnownHashesRequest
import com.iris.app.data.model.KnownSizesRequest
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.map

/**
 * Runs [MediaRecognizer] in the background, whether the backup is on or not,
 * so the gallery shows one cell per photo after a new install or for folders
 * left out of the backup. It reports how far it is (see [progress]).
 */
class MediaRecognitionWorker(
    context: Context,
    params: WorkerParameters,
) : CoroutineWorker(context, params) {

    override suspend fun doWork(): Result {
        val app = applicationContext as? IrisApplication ?: return Result.failure()
        val session = app.credentialsStore.sessionIdentity.value
        val accountKey = app.credentialsStore.accountIdentity.value
        if (session == null || accountKey == null || !app.credentialsStore.hasValidCredentials()) return Result.success()
        if (!DeviceGalleryReader(app).hasMediaPermission()) return Result.success()

        val api = app.apiClient.apiServiceForSession(session)
        // A server without this route cannot answer: hashing every file would be wasted.
        try {
            api.knownHashes(KnownHashesRequest(emptyList()))
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (old: retrofit2.HttpException) {
            return if (old.code() == 404 || old.code() == 405) Result.success() else Result.retry()
        } catch (_: Exception) {
            return Result.retry()
        }
        val recognizer = MediaRecognizer(
            contentResolver = app.contentResolver,
            dbHelper = app.dbHelper,
            payloadSource = MediaPayloadSource(app.contentResolver) { MediaLocationAccess.granted(app) },
            lookup = { hashes -> api.knownHashes(KnownHashesRequest(hashes)).known.map(String::lowercase).toSet() },
            knownSizes = { sizes ->
                // A server without the route, or one that cannot tell, rules nothing out.
                try {
                    api.knownSizes(KnownSizesRequest(sizes)).takeIf { it.complete }?.known?.toSet()
                } catch (old: retrofit2.HttpException) {
                    if (old.code() == 404 || old.code() == 405) null else throw old
                }
            },
            parallelism = if (isCharging(app)) MediaRecognizer.HASH_PARALLELISM_CHARGING else MediaRecognizer.HASH_PARALLELISM,
        )
        return try {
            recognizer.run(
                accountKey = accountKey,
                isSessionCurrent = { app.credentialsStore.sessionIdentity.value == session },
                onProgress = { done, total -> setProgress(workDataOf(KEY_DONE to done, KEY_TOTAL to total)) },
            )
            Result.success()
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            // Offline or the server refused: what was recognized is kept, the rest waits.
            Result.retry()
        }
    }

    private fun isCharging(context: Context): Boolean =
        context.getSystemService(BatteryManager::class.java)?.isCharging == true

    /** How far a run is: items hashed out of those to hash. */
    data class Progress(val done: Int, val total: Int)

    companion object {
        private const val WORK_NAME = "recognize_media"
        private const val KEY_DONE = "done"
        private const val KEY_TOTAL = "total"
        private const val PREFERENCES = "media_recognition"
        private const val LAST_STARTED = "last_started"

        /** Recognizing again sooner adds nothing: files rarely change, and new ones come with the next visit. */
        private const val MIN_INTERVAL_MILLIS = 60L * 60 * 1000

        /**
         * Starts a run unless one is going or one started within the hour.
         * [force] skips that wait, for a change the user just made (granting
         * access to the photos).
         */
        fun schedule(context: Context, force: Boolean = false) {
            val preferences = context.getSharedPreferences(PREFERENCES, Context.MODE_PRIVATE)
            val now = System.currentTimeMillis()
            if (!force && now - preferences.getLong(LAST_STARTED, 0L) < MIN_INTERVAL_MILLIS) return
            preferences.edit().putLong(LAST_STARTED, now).apply()
            val request = OneTimeWorkRequestBuilder<MediaRecognitionWorker>()
                .setConstraints(
                    Constraints.Builder()
                        .setRequiredNetworkType(NetworkType.CONNECTED)
                        .setRequiresBatteryNotLow(true)
                        .build()
                )
                .build()
            WorkManager.getInstance(context).enqueueUniqueWork(WORK_NAME, ExistingWorkPolicy.KEEP, request)
        }

        /** The running recognition's progress, or null when none runs. */
        fun progress(context: Context): Flow<Progress?> =
            WorkManager.getInstance(context).getWorkInfosForUniqueWorkFlow(WORK_NAME).map { infos ->
                infos.firstOrNull { it.state == WorkInfo.State.RUNNING }?.progress?.let { data ->
                    val total = data.getInt(KEY_TOTAL, 0)
                    if (total > 0) Progress(data.getInt(KEY_DONE, 0), total) else null
                }
            }

        /** Whether a run is going or waiting to, so the gallery knows to read the results again when it ends. */
        fun active(context: Context): Flow<Boolean> =
            WorkManager.getInstance(context).getWorkInfosForUniqueWorkFlow(WORK_NAME).map { infos ->
                infos.any { it.state == WorkInfo.State.RUNNING || it.state == WorkInfo.State.ENQUEUED }
            }
    }
}
