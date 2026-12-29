package com.iris.app.data

import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow

/**
 * Tells screens that keep a copy of the library (the gallery) that the app
 * itself changed it, for instance by moving a photo to the trash. A counter
 * rather than an event, so a screen that was not listening at that moment
 * still sees it changed when it looks.
 */
object LibraryChanges {
    private val _version = MutableStateFlow(0)
    val version: StateFlow<Int> = _version.asStateFlow()

    private val _trashed = MutableSharedFlow<Set<Int>>(extraBufferCapacity = 64)

    /**
     * Permanent ids of items just moved to the trash. The lists behind the
     * viewer (an album, a person, a search) drop them instead of going on
     * showing what is gone.
     */
    val trashed: SharedFlow<Set<Int>> = _trashed.asSharedFlow()

    fun changed() {
        _version.value += 1
    }

    fun movedToTrash(dbIds: Collection<Int>) {
        _trashed.tryEmit(dbIds.toSet())
        changed()
    }
}
