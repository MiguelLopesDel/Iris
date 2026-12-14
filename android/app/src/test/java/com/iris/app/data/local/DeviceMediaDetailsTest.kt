package com.iris.app.data.local

import com.iris.app.data.model.LocalUploadJob
import com.iris.app.data.model.MediaStoreKey
import com.iris.app.data.model.RecognizedMedia
import com.iris.app.data.model.UploadJobState
import com.iris.app.data.sync.MediaFingerprint
import com.iris.app.ui.screens.detail.formatDuration
import com.iris.app.ui.screens.detail.shouldShowNotInBackupCard
import com.iris.app.ui.screens.gallery.NotInBackupNotice
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class DeviceMediaDetailsTest {

    private fun job(uri: String, state: UploadJobState) = LocalUploadJob(
        localUri = uri, filename = "IMG_0001.jpg", byteSize = 1L, sha256 = "a", capturedAt = "", state = state,
    )

    @Test
    fun `an item never queued is not in Iris yet`() {
        assertEquals(DeviceBackupState.NOT_QUEUED, DeviceBackupState.of("content://media/external/images/media/7", emptyList()))
    }

    @Test
    fun `the queue state names where the item stands`() {
        val uri = "content://media/external/images/media/7"
        assertEquals(DeviceBackupState.QUEUED, DeviceBackupState.of(uri, listOf(job(uri, UploadJobState.QUEUED))))
        assertEquals(DeviceBackupState.SENDING, DeviceBackupState.of(uri, listOf(job(uri, UploadJobState.UPLOADING))))
        assertEquals(DeviceBackupState.SAVED, DeviceBackupState.of(uri, listOf(job(uri, UploadJobState.PROCESSING))))
        assertEquals(DeviceBackupState.FAILED, DeviceBackupState.of(uri, listOf(job(uri, UploadJobState.FAILED))))
        assertEquals(
            DeviceBackupState.FAILED_PROCESSING,
            DeviceBackupState.of(uri, listOf(job(uri, UploadJobState.FAILED_PROCESSING)))
        )
    }

    @Test
    fun `the same item matches across media store volume names`() {
        val queued = job("content://media/external_primary/images/media/7", UploadJobState.QUEUED)

        assertEquals(DeviceBackupState.QUEUED, DeviceBackupState.of("content://media/external/images/media/7", listOf(queued)))
    }

    @Test
    fun `an old file path gives the folder people see`() {
        assertEquals("DCIM/Screenshots", DeviceMediaDetails.folderOfPath("/storage/emulated/0/DCIM/Screenshots/a.png"))
        assertEquals("Pictures", DeviceMediaDetails.folderOfPath("/storage/1A2B-3C4D/Pictures/b.jpg"))
        assertNull(DeviceMediaDetails.folderOfPath("c.jpg"))
    }

    @Test
    fun `a video length reads like a player's`() {
        assertEquals("1:05", formatDuration(65_000))
        assertEquals("1:02:03", formatDuration(3_723_000))
    }

    @Test
    fun `a media item recognized on the server without an upload job is reported as SAVED`() {
        val recognized = RecognizedMedia(
            localUri = "content://media/external_primary/images/media/42",
            sha256 = "abc123",
            fingerprint = MediaFingerprint(size = 100L, dateModifiedSeconds = 1000L, generation = 1L),
            onServer = true,
            checkedAt = 2000L,
        )
        assertEquals(
            DeviceBackupState.SAVED,
            DeviceBackupState.of(
                uri = "content://media/external/file/42",
                jobs = emptyList(),
                recognized = listOf(recognized),
            ),
        )
        assertEquals(
            DeviceBackupState.NOT_QUEUED,
            DeviceBackupState.of(
                uri = "content://media/external/file/42",
                jobs = emptyList(),
                recognized = listOf(recognized.copy(onServer = false)),
            ),
        )
    }

    @Test
    fun `a completed upload outranks a later failed retry for the same media item`() {
        val uri = "content://media/external/file/99"
        val jobs = listOf(
            job("content://media/external/images/media/99", UploadJobState.READY),
            job("content://media/external_primary/file/99", UploadJobState.FAILED),
        )
        assertEquals(DeviceBackupState.SAVED, DeviceBackupState.of(uri, jobs))
    }

    @Test
    fun `MediaStoreKey candidateUris covers equivalent MediaStore table and volume spellings`() {
        val candidates = MediaStoreKey.candidateUris("content://media/external/file/123")
        assertTrue("content://media/external/file/123" in candidates)
        assertTrue("content://media/external/images/media/123" in candidates)
        assertTrue("content://media/external_primary/images/media/123" in candidates)
        assertTrue("content://media/external/video/media/123" in candidates)
        assertEquals(listOf("content://other/provider/9"), MediaStoreKey.candidateUris("content://other/provider/9"))
    }

    @Test
    fun `a saved item does not show the not-in-backup warning in Info`() {
        val notice = NotInBackupNotice("Folder not in backup") {}
        assertFalse(shouldShowNotInBackupCard(DeviceBackupState.SAVED, notice))
        assertFalse(shouldShowNotInBackupCard(DeviceBackupState.SENDING, notice))
        assertFalse(shouldShowNotInBackupCard(DeviceBackupState.QUEUED, notice))
        assertTrue(shouldShowNotInBackupCard(DeviceBackupState.NOT_QUEUED, notice))
        assertTrue(shouldShowNotInBackupCard(null, notice))
        assertFalse(shouldShowNotInBackupCard(DeviceBackupState.NOT_QUEUED, null))
    }
}
