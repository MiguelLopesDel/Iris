package com.iris.app.data.search

import android.content.Context
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingWorkPolicy
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import com.iris.app.IrisApplication
import kotlinx.coroutines.CancellationException

/**
 * Reads the text written in the phone's photos while it charges, so they can
 * be searched without a server. Each batch is saved, so a run Android stops
 * goes on from there; it asks for no network and no account.
 */
class PhoneTextWorker(context: Context, params: WorkerParameters) : CoroutineWorker(context, params) {

    override suspend fun doWork(): Result {
        val app = applicationContext as? IrisApplication ?: return Result.failure()
        if (!app.phoneSearch.refresh()) return Result.success()
        PhotoTextReader(app).use { reader ->
            while (true) {
                val batch = app.phoneSearchIndex.unread(BATCH)
                if (batch.isEmpty()) return Result.success()
                val read = LinkedHashMap<PhoneSearchIndex.Unread, String>()
                for (photo in batch) {
                    read[photo] = try {
                        // One that cannot be opened counts as read, or it would be tried forever.
                        reader.read(photo.uri).orEmpty()
                    } catch (cancelled: CancellationException) {
                        app.phoneSearchIndex.saveText(read)
                        throw cancelled
                    } catch (_: Exception) {
                        ""
                    }
                }
                app.phoneSearchIndex.saveText(read)
                // A file changed since it was listed keeps waiting; list it again.
                if (!app.phoneSearch.refresh()) return Result.success()
            }
        }
    }

    companion object {
        private const val WORK_NAME = "read_phone_photo_text"

        /** Photos per write: what a stopped run may have to read again. */
        private const val BATCH = 20

        fun schedule(context: Context) {
            val request = OneTimeWorkRequestBuilder<PhoneTextWorker>()
                .setConstraints(Constraints.Builder().setRequiresCharging(true).build())
                .build()
            WorkManager.getInstance(context).enqueueUniqueWork(WORK_NAME, ExistingWorkPolicy.KEEP, request)
        }
    }
}
