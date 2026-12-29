package com.iris.app.data.sync

import android.app.Application
import android.net.Uri
import androidx.test.core.app.ApplicationProvider
import com.iris.app.data.local.UploadDatabaseHelper
import com.iris.app.data.model.UploadJobState
import com.iris.app.data.remote.IrisApiClient
import kotlinx.coroutines.runBlocking
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import java.io.File

/** A photo the backup gave up on, or counted as sent, is offered again when the reason is over. */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34], application = Application::class)
class UploadRecoveryTest {
    private val context: Application = ApplicationProvider.getApplicationContext()
    private lateinit var db: UploadDatabaseHelper
    private lateinit var server: MockWebServer
    private lateinit var client: IrisApiClient
    private lateinit var uploads: SyncUploadManager

    @Before
    fun open() {
        db = UploadDatabaseHelper(context, "upload-recovery-test.db")
        server = MockWebServer().apply { start() }
        client = IrisApiClient(server.url("/").toString())
        uploads = SyncUploadManager(
            contentResolver = context.contentResolver,
            dbHelper = db,
            apiServiceProvider = { client.apiService },
        )
    }

    @After
    fun close() {
        db.close()
        context.deleteDatabase("upload-recovery-test.db")
        server.shutdown()
    }

    private suspend fun job(uri: String, state: UploadJobState, error: String? = null): Long {
        val id = db.insertOrIgnoreJob(ACCOUNT, uri, "IMG_0001.jpg", 4L, "hash-of-$uri", "2026-01-01T00:00:00Z")
        db.updateJobState(ACCOUNT, id, state, error)
        return id
    }

    private suspend fun stateOf(id: Long) = db.getAllJobs(ACCOUNT).single { it.id == id }.state

    @Test
    fun `a photo that can be read again goes back to the queue`() = runBlocking {
        val file = File(context.cacheDir, "IMG_0001.jpg").apply { delete() }
        val id = job(Uri.fromFile(file).toString(), UploadJobState.FAILED, UploadFailure.SOURCE_MISSING.stored())

        assertEquals(0, uploads.requeueRecoveredFailures(ACCOUNT))
        assertEquals(UploadJobState.FAILED, stateOf(id))

        file.writeText("data")
        assertEquals(1, uploads.requeueRecoveredFailures(ACCOUNT))
        assertEquals(UploadJobState.QUEUED, stateOf(id))
    }

    @Test
    fun `photos failed by a refused request go back to the queue, refused photos do not`() = runBlocking {
        val request = job("content://media/1", UploadJobState.FAILED, "HTTP 403 Forbidden")
        val photo = job("content://media/2", UploadJobState.FAILED, UploadFailure.HTTP_ERROR.stored(415))

        assertEquals(1, uploads.requeueRecoveredFailures(ACCOUNT))
        assertEquals(UploadJobState.QUEUED, stateOf(request))
        assertEquals(UploadJobState.FAILED, stateOf(photo))
    }

    @Test
    fun `the user can send again every photo that failed and is still on the phone`() = runBlocking {
        val refused = job("content://media/1", UploadJobState.FAILED, UploadFailure.HTTP_ERROR.stored(415))
        val noReason = job("content://media/2", UploadJobState.FAILED)
        val gone = job("content://media/3", UploadJobState.FAILED, UploadFailure.SOURCE_MISSING.stored())
        val unprocessed = job("content://media/4", UploadJobState.FAILED_PROCESSING)
        val sent = job("content://media/5", UploadJobState.READY)

        assertEquals(listOf(unprocessed, gone, noReason, refused), db.getFailedJobs(ACCOUNT, 10).map { it.id })
        assertEquals(2, db.countRetryableFailures(ACCOUNT))
        assertEquals(2, db.requeueFailures(ACCOUNT))

        assertEquals(UploadJobState.QUEUED, stateOf(refused))
        assertEquals(UploadJobState.QUEUED, stateOf(noReason))
        assertEquals(UploadJobState.FAILED, stateOf(gone))
        assertEquals(UploadJobState.FAILED_PROCESSING, stateOf(unprocessed))
        assertEquals(UploadJobState.READY, stateOf(sent))
        assertEquals(0, db.countRetryableFailures(ACCOUNT))
    }

    @Test
    fun `only photos still on the phone count as not backed up`() = runBlocking {
        job("content://media/1", UploadJobState.FAILED, UploadFailure.SOURCE_MISSING.stored())
        job("content://media/2", UploadJobState.READY)
        assertEquals(0, db.countItemsNotBackedUp(ACCOUNT))

        job("content://media/3", UploadJobState.FAILED, UploadFailure.UNREADABLE.stored())
        job("content://media/4", UploadJobState.FAILED_PROCESSING)
        assertEquals(2, db.countItemsNotBackedUp(ACCOUNT))
    }

    @Test
    fun `a restored server is offered again what was already sent`() = runBlocking {
        val id = job("content://media/1", UploadJobState.READY)
        db.saveSyncCursor(ACCOUNT, 1050L)
        server.enqueue(json("""{"changes":[],"next_cursor":40,"has_more":false,"reset":true}"""))
        server.enqueue(json("""{"changes":[],"next_cursor":40,"has_more":false}"""))

        changes { uploads.requeueAfterServerRestore(it) }

        assertEquals(UploadJobState.QUEUED, stateOf(id))
        assertEquals(40L, db.getLastSyncCursor(ACCOUNT))
    }

    @Test
    fun `while photos are being sent the server is asked again later`() = runBlocking {
        val id = job("content://media/1", UploadJobState.READY)
        db.saveSyncCursor(ACCOUNT, 1050L)
        server.enqueue(json("""{"changes":[],"next_cursor":40,"has_more":false,"reset":true}"""))

        changes { false }

        assertEquals(UploadJobState.READY, stateOf(id))
        assertEquals(1050L, db.getLastSyncCursor(ACCOUNT))
    }

    private fun json(body: String) =
        MockResponse().setHeader("Content-Type", "application/json").setBody(body)

    private suspend fun changes(onServerWentBack: suspend (String) -> Boolean) {
        ChangeFeedSyncManager(db, { client.apiService }, onServerWentBack).syncChanges(ACCOUNT, "session")
    }

    private companion object {
        const val ACCOUNT = "https://exemplo.local|user:1"
    }
}
