package com.iris.app.data.search

import android.content.Context
import android.os.Build
import android.provider.MediaStore
import com.iris.app.data.local.DeviceGalleryReader
import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.SearchFilters
import java.time.ZoneId
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext

/** What the phone found by itself. */
data class PhoneSearchResult(
    val records: List<MediaRecord>,
    val total: Int,
    val coverage: PhoneTextCoverage,
)

/** Searches the photos and videos on this phone, with no server and no account. */
interface PhoneSearch {
    /** Null when the app may not see the phone's photos. */
    suspend fun search(query: String, mediaType: String, nameOnly: Boolean, filters: SearchFilters): PhoneSearchResult?
}

class DevicePhoneSearch(
    private val context: Context,
    private val index: PhoneSearchIndex,
    private val reader: DeviceGalleryReader,
) : PhoneSearch {
    private val refreshMutex = Mutex()
    private var indexedState: String? = null

    override suspend fun search(
        query: String,
        mediaType: String,
        nameOnly: Boolean,
        filters: SearchFilters,
    ): PhoneSearchResult? = withContext(Dispatchers.IO) {
        if (!refresh()) return@withContext null
        val zone = ZoneId.systemDefault()
        val page = index.search(
            query = query,
            mediaType = mediaType,
            nameOnly = nameOnly,
            from = filters.dateFrom?.atStartOfDay(zone)?.toEpochSecond()?.toDouble(),
            until = filters.dateTo?.plusDays(1)?.atStartOfDay(zone)?.toEpochSecond()?.toDouble(),
            limit = RESULTS_SHOWN,
        )
        PhoneSearchResult(page.records, page.total, index.coverage())
    }

    /**
     * Brings the names and folders up to date, unless the media store says
     * nothing changed. False without access to the photos: what is indexed is
     * kept, since reading the text again would take long, but not shown.
     */
    suspend fun refresh(): Boolean = withContext(Dispatchers.IO) {
        if (!reader.hasMediaPermission()) return@withContext false
        refreshMutex.withLock {
            val state = mediaStoreState()
            if (state == null || state != indexedState) {
                index.update(reader.slice(offset = 0, limit = Int.MAX_VALUE, mediaType = "all"))
                indexedState = state
            }
        }
        true
    }

    /** Changes with every change to the phone's media; null where Android cannot tell. */
    private fun mediaStoreState(): String? {
        if (Build.VERSION.SDK_INT < 30) return null
        return runCatching {
            val volumes = MediaStore.getExternalVolumeNames(context).sorted()
            volumes.joinToString { "$it:${MediaStore.getVersion(context, it)}:${MediaStore.getGeneration(context, it)}" } +
                ":${reader.grantedPermissions()}"
        }.getOrNull()
    }

    private companion object {
        /** As many as the library's own list without text shows. */
        const val RESULTS_SHOWN = 200
    }
}
