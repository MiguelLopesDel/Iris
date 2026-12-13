package com.iris.app.ui.screens.gallery

import com.iris.app.data.model.MediaRecord

/** Composes the local and remote pages shown together in the device gallery. */
class GalleryRecordMerger {

    /**
     * The server's items [loaded] so far, continued by [page], read after them.
     * When the library changed in between, an item may come again, with another
     * index: the later answer is kept, its index being the valid one.
     */
    fun joined(loaded: List<MediaRecord>, page: List<MediaRecord>): List<MediaRecord> {
        val again = page.mapTo(HashSet()) { it.gridKey }
        return loaded.filterNot { it.gridKey in again } + page
    }

    /**
     * Keeps local-only records visible until their matching server row has
     * actually been loaded, then orders both sources by their media timestamp.
     * A server row whose file is also on the phone carries the phone's copy
     * ([MediaRecord.localCopyUri]), so it is drawn from the phone and shown once.
     *
     * The content hash says two rows are the same file. A phone file not
     * hashed yet (recognition has not reached it) is matched provisionally by
     * name and size, so it does not show twice meanwhile; once hashed, only
     * the hash counts, and a file that only shares its name shows on its own.
     *
     * Each item comes once, whatever was passed: the grid cannot show two with
     * the same [gridKey].
     */
    fun merge(serverRecords: List<MediaRecord>, deviceRecords: List<MediaRecord>): List<MediaRecord> {
        val localByHash = deviceRecords
            .filter { it.deviceUri != null && !it.contentHash.isNullOrBlank() }
            .associateBy { it.contentHash!!.lowercase() }
        val serverHashes = serverRecords.mapNotNull { record ->
            record.contentHash
                ?.takeIf(String::isNotBlank)
                ?.lowercase()
        }.toSet()

        // Unhashed phone files, by name and size; a pair seen twice is ambiguous and left alone.
        val unhashed = deviceRecords.filter { it.deviceUri != null && it.contentHash.isNullOrBlank() }
        val localByNameAndSize = unhashed
            .mapNotNull { record -> nameAndSize(record)?.let { it to record } }
            .groupBy({ it.first }, { it.second })
            .filterValues { it.size == 1 }
            .mapValues { it.value.single() }
        val matchedProvisionally = mutableSetOf<String>()

        val withLocalCopies = serverRecords.map { record ->
            val local = record.contentHash?.lowercase()?.let(localByHash::get)
                ?: nameAndSize(record)
                    ?.let(localByNameAndSize::get)
                    ?.takeIf { it.deviceUri !in matchedProvisionally }
                    ?.also { matchedProvisionally += it.deviceUri!! }
            if (local != null) record.copy(localCopyUri = local.deviceUri) else record
        }
        val localOnlyRecords = deviceRecords.filter { record ->
            val hash = record.contentHash?.lowercase()
            if (record.deviceUri in matchedProvisionally) return@filter false
            hash.isNullOrBlank() || hash !in serverHashes
        }

        return (withLocalCopies + localOnlyRecords)
            .distinctBy { it.gridKey }
            .sortedByDescending { it.fileMtime ?: 0.0 }
    }

    private fun nameAndSize(record: MediaRecord): Pair<String, Long>? {
        val size = record.fileSize?.takeIf { it > 0 } ?: return null
        val name = record.arquivo.trim().lowercase().takeIf { it.isNotEmpty() } ?: return null
        return name to size
    }
}
