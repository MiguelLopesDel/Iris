package com.iris.app.data.sync

import android.content.ContentResolver
import android.content.ContentUris
import android.net.Uri
import android.provider.MediaStore
import com.iris.app.data.local.UploadDatabaseHelper
import com.iris.app.data.model.MediaStoreKey
import com.iris.app.data.model.RecognizedMedia
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.withContext

/**
 * Finds which photos and videos of the phone Iris already holds, apart from
 * the backup.
 *
 * The gallery joins the phone's copy of a photo to the server's by content
 * hash, and only the backup used to hash: a folder left out of it, or a phone
 * that never ran it (a new install, a new phone), showed every photo twice,
 * its copy here beside the one in Iris. This hashes what the backup has not,
 * asks the server which contents it holds ([lookup]) and records the answer;
 * nothing is reserved or sent.
 *
 * Hashing reads every file once, so a run is long the first time and short
 * after: unchanged files keep their hash, and only those the server did not
 * hold are asked about again, since another device may have sent them since.
 */
internal class MediaRecognizer(
    private val contentResolver: ContentResolver,
    private val dbHelper: UploadDatabaseHelper,
    private val payloadSource: MediaPayloadSource,
    /** The hashes, among those given, the account's library holds. */
    private val lookup: suspend (List<String>) -> Set<String>,
    private val now: () -> Long = System::currentTimeMillis,
) {

    /** One media store item: where it is and what its file looks like now. */
    private data class Item(val uri: Uri, val key: String, val fingerprint: MediaFingerprint)

    /**
     * Recognizes the phone's media for [accountKey]. [onProgress] gets items
     * hashed out of those to hash; [isSessionCurrent] stops the run when the
     * account changed. Returns how many were hashed.
     */
    suspend fun run(
        accountKey: String,
        isSessionCurrent: () -> Boolean = { true },
        onProgress: suspend (done: Int, total: Int) -> Unit = { _, _ -> },
    ): Int = withContext(Dispatchers.IO) {
        require(accountKey.isNotBlank()) { "An account key is required to recognize media" }
        val items = readMediaStore()
        val known = dbHelper.getRecognizedMedia(accountKey).associateBy { it.localUri }
        val queued = dbHelper.getAllJobs(accountKey).associateBy { MediaStoreKey.of(it.localUri) }

        dbHelper.forgetRecognizedMedia(accountKey, known.keys - items.map { it.key }.toSet())

        val toHash = mutableListOf<Item>()
        val askAgain = mutableListOf<RecognizedMedia>()
        for (item in items) {
            val job = queued[item.key]
            // The backup hashed it and the server answered for it: nothing to add.
            if (job != null && job.sha256.isNotBlank() && unchanged(job.sha256, job.sourceFingerprint(), item)) continue
            val row = known[item.key]
            when {
                row == null || !unchanged(row.sha256, row.fingerprint, item) -> toHash += item
                !row.onServer -> askAgain += row
            }
        }

        askAgain.chunked(LOOKUP_BATCH).forEach { batch ->
            ensureCurrent(isSessionCurrent)
            val found = lookup(batch.map { it.sha256 })
            val nowOnServer = batch.filter { it.sha256 in found }
            dbHelper.saveRecognizedMedia(accountKey, nowOnServer.map { it.copy(onServer = true, checkedAt = now()) })
        }

        var done = 0
        onProgress(0, toHash.size)
        for (batch in toHash.chunked(LOOKUP_BATCH)) {
            ensureCurrent(isSessionCurrent)
            val hashed = coroutineScope {
                batch.chunked((batch.size + HASH_PARALLELISM - 1) / HASH_PARALLELISM).map { slice ->
                    async { slice.mapNotNull { item -> hash(item) } }
                }.awaitAll().flatten()
            }
            if (hashed.isNotEmpty()) {
                val found = lookup(hashed.map { it.second }.distinct())
                ensureCurrent(isSessionCurrent)
                dbHelper.saveRecognizedMedia(accountKey, hashed.map { (item, sha256) ->
                    RecognizedMedia(item.key, sha256, item.fingerprint, onServer = sha256 in found, checkedAt = now())
                })
            }
            done += batch.size
            onProgress(done, toHash.size)
        }
        toHash.size
    }

    private fun unchanged(sha256: String, stored: MediaFingerprint?, item: Item): Boolean {
        if (stored == null) return false
        val verdict = MediaChangePolicy.decide(KnownMedia(0L, sha256, stored, null), item.fingerprint, null)
        return verdict == MediaChangePolicy.Verdict.UNCHANGED || verdict == MediaChangePolicy.Verdict.ADOPT_FINGERPRINT
    }

    /** The hash the backup would send for [item], or null when the file cannot be read now. */
    private suspend fun hash(item: Item): Pair<Item, String>? = try {
        currentCoroutineContextEnsureActive()
        item to payloadSource.computeContent(item.uri).sha256.lowercase()
    } catch (cancelled: CancellationException) {
        throw cancelled
    } catch (_: Exception) {
        null
    }

    private suspend fun currentCoroutineContextEnsureActive() {
        kotlin.coroutines.coroutineContext.ensureActive()
    }

    private fun ensureCurrent(isSessionCurrent: () -> Boolean) {
        if (!isSessionCurrent()) throw CancellationException("The account changed while recognizing media")
    }

    /** Every photo and video, newest first, so what the gallery opens on is recognized first. */
    private fun readMediaStore(): List<Item> = buildList {
        for (collection in listOf(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, MediaStore.Video.Media.EXTERNAL_CONTENT_URI)) {
            val projection = arrayOf(
                MediaStore.MediaColumns._ID,
                MediaStore.MediaColumns.SIZE,
                MediaStore.MediaColumns.DATE_MODIFIED,
                MediaStore.MediaColumns.GENERATION_MODIFIED,
            )
            contentResolver.query(
                collection, projection, "${MediaStore.MediaColumns.SIZE} > 0", null,
                "${MediaStore.MediaColumns.DATE_ADDED} DESC"
            )?.use { cursor ->
                val id = cursor.getColumnIndexOrThrow(MediaStore.MediaColumns._ID)
                val size = cursor.getColumnIndexOrThrow(MediaStore.MediaColumns.SIZE)
                val modified = cursor.getColumnIndex(MediaStore.MediaColumns.DATE_MODIFIED)
                val generation = cursor.getColumnIndex(MediaStore.MediaColumns.GENERATION_MODIFIED)
                while (cursor.moveToNext()) {
                    val uri = ContentUris.withAppendedId(collection, cursor.getLong(id))
                    add(
                        Item(
                            uri = uri,
                            key = MediaStoreKey.of(uri.toString()),
                            fingerprint = MediaFingerprint(
                                size = cursor.getLong(size),
                                dateModifiedSeconds = if (modified >= 0 && !cursor.isNull(modified)) cursor.getLong(modified) else null,
                                generation = if (generation >= 0) cursor.getLong(generation) else 0L,
                            ),
                        )
                    )
                }
            }
        }
    }

    private fun com.iris.app.data.model.LocalUploadJob.sourceFingerprint(): MediaFingerprint? {
        val size = sourceSize ?: byteSize
        return MediaFingerprint(size = size, dateModifiedSeconds = sourceDateModified, generation = source?.generation ?: 0L)
    }

    companion object {
        /** Hashes per question to the server, and per write. */
        const val LOOKUP_BATCH = 200

        /** Files read side by side: fewer than the backup, as this runs on its own. */
        const val HASH_PARALLELISM = 2
    }
}
