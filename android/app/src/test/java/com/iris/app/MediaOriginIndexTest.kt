package com.iris.app

import com.iris.app.data.model.LocalUploadJob
import com.iris.app.data.model.MediaOrigin
import com.iris.app.data.model.MediaOriginIndex
import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.MediaScanPolicy
import com.iris.app.data.model.RecognizedMedia
import com.iris.app.data.model.UploadJobState
import com.iris.app.data.sync.MediaFingerprint
import org.junit.Assert.assertEquals
import org.junit.Test

class MediaOriginIndexTest {

    private fun job(sha256: String, state: UploadJobState, id: Long = 1L) = LocalUploadJob(
        id = id,
        localUri = "content://media/external/images/media/$id",
        filename = "IMG_$id.jpg",
        byteSize = 1_024L,
        sha256 = sha256,
        capturedAt = "2026-09-10T12:00:00Z",
        state = state
    )

    @Test
    fun `an item this device never uploaded is reported as server only`() {
        val index = MediaOriginIndex.from(listOf(job("aaa", UploadJobState.READY)))

        assertEquals(MediaOrigin.IRIS_ONLY, index.originOf("bbb"))
    }

    @Test
    fun `a record without a content hash cannot be claimed as local`() {
        val index = MediaOriginIndex.from(listOf(job("aaa", UploadJobState.READY)))

        assertEquals(MediaOrigin.IRIS_ONLY, index.originOf(null))
        assertEquals(MediaOrigin.IRIS_ONLY, index.originOf(""))
    }

    @Test
    fun `hash comparison ignores case so the server spelling does not matter`() {
        val index = MediaOriginIndex.from(listOf(job("ABCDEF", UploadJobState.READY)))

        assertEquals(MediaOrigin.ON_DEVICE, index.originOf("abcdef"))
    }

    @Test
    fun `queued and uploading rows both read as uploading`() {
        val index = MediaOriginIndex.from(
            listOf(job("aaa", UploadJobState.QUEUED), job("bbb", UploadJobState.UPLOADING, id = 2L))
        )

        assertEquals(MediaOrigin.UPLOADING, index.originOf("aaa"))
        assertEquals(MediaOrigin.UPLOADING, index.originOf("bbb"))
    }

    @Test
    fun `an accepted upload still being indexed reads as processing`() {
        val index = MediaOriginIndex.from(listOf(job("aaa", UploadJobState.PENDING_PROCESSING)))

        assertEquals(MediaOrigin.PROCESSING, index.originOf("aaa"))
    }

    @Test
    fun `a duplicate counts as present on the device`() {
        // The server rejected the bytes because it already had them, which still
        // means this phone holds a copy.
        val index = MediaOriginIndex.from(listOf(job("aaa", UploadJobState.DUPLICATE)))

        assertEquals(MediaOrigin.ON_DEVICE, index.originOf("aaa"))
    }

    @Test
    fun `a failed retry does not overwrite an upload that already succeeded`() {
        // Rescans enqueue the same file again, so one hash can own several rows.
        // Reporting the later failure would tell the user their photo is not in
        // Iris when it demonstrably is.
        val index = MediaOriginIndex.from(
            listOf(
                job("aaa", UploadJobState.READY, id = 1L),
                job("aaa", UploadJobState.FAILED, id = 2L)
            )
        )

        assertEquals(MediaOrigin.ON_DEVICE, index.originOf("aaa"))
    }

    @Test
    fun `a failure stands when nothing better ever happened to that file`() {
        val index = MediaOriginIndex.from(
            listOf(
                job("aaa", UploadJobState.FAILED, id = 1L),
                job("aaa", UploadJobState.FAILED_PROCESSING, id = 2L)
            )
        )

        assertEquals(MediaOrigin.FAILED, index.originOf("aaa"))
    }

    @Test
    fun `an empty queue leaves every item server only`() {
        assertEquals(MediaOrigin.IRIS_ONLY, MediaOriginIndex.EMPTY.originOf("aaa"))
        assertEquals(MediaOrigin.IRIS_ONLY, MediaOriginIndex.from(emptyList()).originOf("aaa"))
    }

    @Test
    fun `device gallery media defaults to device only`() {
        val record = MediaRecord(index = -42, arquivo = "photo.jpg", deviceUri = "content://media/photo/42")

        assertEquals(MediaOrigin.DEVICE_ONLY, MediaOriginIndex.EMPTY.originOf(record))
    }

    @Test
    fun `device gallery origin follows the upload row for the exact local URI`() {
        val queued = job("", UploadJobState.UPLOADING, id = 42L)
            .copy(localUri = "content://media/photo/42")
        val record = MediaRecord(index = -42, arquivo = "photo.jpg", deviceUri = queued.localUri)

        assertEquals(MediaOrigin.UPLOADING, MediaOriginIndex.from(listOf(queued)).originOf(record))
    }

    @Test
    fun `a gallery cell matches its upload although the two name the photo with different URIs`() {
        // The scanner queues the typed URI; the device gallery pages the files collection.
        val uploaded = job("abc", UploadJobState.DUPLICATE, id = 1000208078L)
        val record = MediaRecord(
            index = -42,
            arquivo = "Screenshot.jpg",
            deviceUri = "content://media/external/file/1000208078",
        )

        assertEquals(MediaOrigin.ON_DEVICE, MediaOriginIndex.from(listOf(uploaded)).originOf(record))
    }

    @Test
    fun `a device file changed since it was hashed reads as checking`() {
        val uploaded = job("abc", UploadJobState.READY, id = 7L).copy(sourceDateModified = 1_700_000_000L)
        val index = MediaOriginIndex.from(listOf(uploaded))
        fun record(size: Long, modified: Long) = MediaRecord(
            index = -7,
            arquivo = "IMG_7.jpg",
            deviceUri = "content://media/external/file/7",
            deviceFingerprint = MediaFingerprint(size = size, dateModifiedSeconds = modified, generation = 0L),
        )

        assertEquals(MediaOrigin.ON_DEVICE, index.originOf(record(uploaded.byteSize, 1_700_000_000L)))
        assertEquals(MediaOrigin.CHECKING, index.originOf(record(uploaded.byteSize + 1, 1_700_000_000L)))
        assertEquals(MediaOrigin.CHECKING, index.originOf(record(uploaded.byteSize, 1_700_000_500L)))
    }

    @Test
    fun `a changed device file does not lend its old hash to the gallery merge`() {
        val uploaded = job("abc", UploadJobState.READY, id = 7L).copy(sourceDateModified = 1_700_000_000L)
        val index = MediaOriginIndex.from(listOf(uploaded))
        fun record(size: Long) = MediaRecord(
            index = -7,
            arquivo = "IMG_7.jpg",
            deviceUri = "content://media/external/file/7",
            deviceFingerprint = MediaFingerprint(size = size, dateModifiedSeconds = 1_700_000_000L, generation = 0L),
        )

        assertEquals("abc", index.verifiedHashOf(record(uploaded.byteSize)))
        // Edited: no hash, so it is not merged away and shows as checking.
        assertEquals(null, index.verifiedHashOf(record(uploaded.byteSize + 1)))
        assertEquals(MediaOrigin.CHECKING, index.originOf(record(uploaded.byteSize + 1)))
    }

    @Test
    fun `an edited local photo stays in the gallery next to the old server copy`() {
        val uploaded = job("abc", UploadJobState.READY, id = 7L).copy(sourceDateModified = 1_700_000_000L)
        val index = MediaOriginIndex.from(listOf(uploaded))
        val edited = MediaRecord(
            index = -7,
            arquivo = "IMG_7.jpg",
            deviceUri = "content://media/external/file/7",
            deviceFingerprint = MediaFingerprint(size = uploaded.byteSize + 1, dateModifiedSeconds = 1_700_000_000L, generation = 0L),
        )
        val serverCopy = MediaRecord(index = 3, arquivo = "IMG_7.jpg", contentHash = "abc")

        val merged = com.iris.app.ui.screens.gallery.GalleryRecordMerger().merge(
            listOf(serverCopy),
            listOf(edited.copy(contentHash = index.verifiedHashOf(edited))),
        )

        assertEquals(2, merged.size)
    }

    @Test
    fun `device media outside the backup folders is told apart from media not sent yet`() {
        val selected = "external_primary:111:image"
        val policy = MediaScanPolicy(mode = "selected", selectedSourceIds = setOf(selected))
        fun record(sourceId: String?, video: Boolean = false) = MediaRecord(
            index = -9,
            arquivo = "x.jpg",
            mediaType = if (video) "video" else "image",
            deviceUri = "content://media/external/file/9",
            deviceSourceId = sourceId,
        )

        assertEquals(MediaOrigin.DEVICE_ONLY, MediaOriginIndex.EMPTY.originOf(record(selected), policy))
        assertEquals(MediaOrigin.NOT_IN_BACKUP, MediaOriginIndex.EMPTY.originOf(record("external_primary:222:image"), policy))
        // A video from a selected bucket is left out when videos are off.
        val noVideos = policy.copy(includeVideos = false)
        assertEquals(MediaOrigin.NOT_IN_BACKUP, MediaOriginIndex.EMPTY.originOf(record("external_primary:111:video", video = true), noVideos))
        assertEquals(MediaOrigin.DEVICE_ONLY, MediaOriginIndex.EMPTY.originOf(record("external_primary:222:image"), policy.copy(mode = "all")))
        // Without the selection loaded, or without a known folder, nothing is claimed.
        assertEquals(MediaOrigin.DEVICE_ONLY, MediaOriginIndex.EMPTY.originOf(record("external_primary:222:image"), null))
        assertEquals(MediaOrigin.DEVICE_ONLY, MediaOriginIndex.EMPTY.originOf(record(null), policy))
    }

    @Test
    fun `processing and finished hashes indicate that Iris has a copy`() {
        val processing = MediaOriginIndex.from(listOf(job("abc", UploadJobState.PROCESSING)))
        val finished = MediaOriginIndex.from(listOf(job("def", UploadJobState.READY)))

        assertEquals(true, processing.hasServerCopy("abc"))
        assertEquals(true, finished.hasServerCopy("def"))
        assertEquals(false, MediaOriginIndex.EMPTY.hasServerCopy("abc"))
    }

    // ── Recognized apart from the backup ────────────────────────────────────

    private val phoneUri = "content://media/external/images/media/77"
    private val fingerprint = MediaFingerprint(size = 2_048L, dateModifiedSeconds = 1_700L, generation = 3L)

    private fun recognized(sha256: String, onServer: Boolean) =
        RecognizedMedia(phoneUri, sha256, fingerprint, onServer, checkedAt = 1L)

    private fun phoneRecord(current: MediaFingerprint = fingerprint) = MediaRecord(
        index = -77,
        deviceUri = phoneUri,
        deviceSourceId = "external:camera:image",
        deviceFingerprint = current,
    )

    @Test
    fun `a photo outside the backup that Iris holds reads as on both and joins the server's copy`() {
        val index = MediaOriginIndex.from(emptyList(), listOf(recognized("ABC", onServer = true)))
        val outsideBackup = MediaScanPolicy(mode = "selected", selectedSourceIds = emptySet())

        assertEquals(MediaOrigin.ON_DEVICE, index.originOf("abc"))
        assertEquals(MediaOrigin.ON_DEVICE, index.originOf(phoneRecord(), outsideBackup))
        assertEquals("abc", index.verifiedHashOf(phoneRecord()))
    }

    @Test
    fun `a recognized photo Iris does not hold keeps its backup state`() {
        val index = MediaOriginIndex.from(emptyList(), listOf(recognized("abc", onServer = false)))

        assertEquals(MediaOrigin.IRIS_ONLY, index.originOf("abc"))
        assertEquals(MediaOrigin.DEVICE_ONLY, index.originOf(phoneRecord()))
    }

    @Test
    fun `a file changed since it was recognized is not joined by its old hash`() {
        val index = MediaOriginIndex.from(emptyList(), listOf(recognized("abc", onServer = true)))
        val edited = phoneRecord(fingerprint.copy(size = 4_096L))

        assertEquals(null, index.verifiedHashOf(edited))
        assertEquals(MediaOrigin.DEVICE_ONLY, index.originOf(edited))
    }
}
