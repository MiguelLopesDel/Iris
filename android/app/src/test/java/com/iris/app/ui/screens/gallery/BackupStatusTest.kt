package com.iris.app.ui.screens.gallery

import com.iris.app.data.model.CloudConnectionState
import org.junit.Assert.assertEquals
import org.junit.Test

class BackupStatusTest {
    private val originalLocale = java.util.Locale.getDefault()

    @org.junit.Before
    fun useBrazilianPortuguese() = java.util.Locale.setDefault(java.util.Locale("pt", "BR"))

    @org.junit.After
    fun restoreLocale() = java.util.Locale.setDefault(originalLocale)

    @org.junit.Before
    fun readTextsFromResources() = com.iris.app.ui.text.TestStrings.install()

    @org.junit.After
    fun restoreResolver() = com.iris.app.ui.text.TestStrings.uninstall()

    private fun state(
        signedIn: Boolean = true,
        online: Boolean? = true,
        connection: CloudConnectionState = CloudConnectionState.CONNECTED,
        error: String? = null,
        notBackedUp: Int = 0,
    ) = backupState(signedIn, online, connection, error, notBackedUp)

    @Test
    fun `signed out asks to sign in before anything else`() {
        assertEquals(BackupState.SIGNED_OUT, state(signedIn = false, online = false))
    }

    @Test
    fun `an unreachable server is reported as offline`() {
        assertEquals(BackupState.OFFLINE, state(online = false))
        assertEquals(BackupState.OFFLINE, state(connection = CloudConnectionState.OFFLINE))
    }

    @Test
    fun `a sync error needs attention`() {
        assertEquals(BackupState.ATTENTION, state(error = "timeout"))
    }

    @Test
    fun `photos that could not be sent are not a backup up to date`() {
        assertEquals(BackupState.ATTENTION, state(notBackedUp = 1))
    }

    @Test
    fun `otherwise the backup is up to date`() {
        assertEquals(BackupState.OK, state())
        // Still checking is not a problem worth showing.
        assertEquals(BackupState.OK, state(online = null, connection = CloudConnectionState.CHECKING))
    }
}
