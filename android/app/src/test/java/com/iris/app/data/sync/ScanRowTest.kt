package com.iris.app.data.sync

import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.test.runTest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Test
import java.io.FileNotFoundException

class ScanRowTest {

    @Test
    fun `a file that is gone is deferred instead of failing the scan`() = runTest {
        val outcome = ScanRow.readOrDefer { throw FileNotFoundException("content://media/external/images/media/1") }

        assertEquals(SyncUploadManager.ScanOutcome.DEFERRED, outcome)
    }

    @Test
    fun `an item the app may no longer read is deferred too`() = runTest {
        assertEquals(SyncUploadManager.ScanOutcome.DEFERRED, ScanRow.readOrDefer { throw SecurityException("no grant") })
    }

    @Test
    fun `only a row that could not be read is reported as unreadable`() = runTest {
        var unreadable = 0
        ScanRow.readOrDefer({ unreadable++ }) { SyncUploadManager.ScanOutcome.DEFERRED }
        assertEquals(0, unreadable)
        ScanRow.readOrDefer({ unreadable++ }) { throw SecurityException("no grant") }
        ScanRow.readOrDefer({ unreadable++ }) { throw java.io.IOException("bad sector") }
        assertEquals(2, unreadable)
    }

    @Test
    fun `a readable row keeps its own outcome`() = runTest {
        assertEquals(
            SyncUploadManager.ScanOutcome.QUEUED_NEW,
            ScanRow.readOrDefer { SyncUploadManager.ScanOutcome.QUEUED_NEW },
        )
    }

    @Test
    fun `cancellation still stops the scan`() {
        assertThrows(CancellationException::class.java) {
            kotlinx.coroutines.runBlocking { ScanRow.readOrDefer { throw CancellationException("stopped") } }
        }
    }
}
