package com.iris.app.data.model

/**
 * The identity of a MediaStore item, whichever collection URI names it.
 *
 * The same photo has several URIs: the sync scanner reads the typed
 * collections (`content://media/external/images/media/42`), while the device
 * gallery pages through the files collection (`content://media/external/file/42`).
 * Comparing the URIs as strings never matched, so every device cell looked
 * "only on this device" even after it had been uploaded.
 */
object MediaStoreKey {
    private val mediaStoreUri = Regex(
        "^content://media/([^/]+)/(?:file|images/media|video/media|audio/media|downloads)/(\\d+)$"
    )
    private val collections = listOf("file", "images/media", "video/media", "audio/media", "downloads")

    /** `volume/id` for a MediaStore URI; any other URI is its own key. */
    fun of(uri: String): String {
        val match = mediaStoreUri.find(uri) ?: return uri
        val volume = match.groupValues[1].let { if (it == "external_primary") "external" else it }
        return "$volume/${match.groupValues[2]}"
    }

    /**
     * All equivalent MediaStore URI spellings that normalize to the same [of] key,
     * so indexed SQLite lookups by `local_uri` match whether the row was stored via
     * `MediaStore.Files` (`external/file/<id>`) or a typed table (`images/media/<id>`,
     * `external_primary/...`).
     */
    fun candidateUris(uri: String): List<String> {
        val match = mediaStoreUri.find(uri) ?: return listOf(uri)
        val rawVolume = match.groupValues[1]
        val id = match.groupValues[2]
        val volumes = when (rawVolume) {
            "external", "external_primary" -> listOf("external", "external_primary")
            else -> listOf(rawVolume)
        }
        return buildList(volumes.size * collections.size + 1) {
            add(uri)
            for (vol in volumes) {
                for (col in collections) {
                    val candidate = "content://media/$vol/$col/$id"
                    if (candidate != uri) add(candidate)
                }
            }
        }
    }
}
