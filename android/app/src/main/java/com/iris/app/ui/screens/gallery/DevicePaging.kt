package com.iris.app.ui.screens.gallery

/**
 * Which pages count as loaded after a page of phone media lands. A first page
 * replaces the phone records (a refresh, a change), so the pages after it are
 * gone and must be fetched again: counted as still loaded, the next request
 * skipped them, and their items vanished until the filter changed.
 */
internal object DevicePaging {
    fun devicePageAfter(loadedDevicePage: Int, landed: Int): Int =
        if (landed == 1) 1 else maxOf(loadedDevicePage, landed)

    /**
     * The grid's page. Up to [serverPages] (0 when no server records are loaded)
     * the server's own answer advances it: the phone's page lands first, and
     * counting it alone skipped the server's page for good when that one failed.
     */
    fun pageAfter(loadedPage: Int, landed: Int, serverPages: Int): Int = when {
        landed <= serverPages -> loadedPage
        landed == 1 -> 1
        else -> maxOf(loadedPage, landed)
    }
}
