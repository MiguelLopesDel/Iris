package com.iris.app.data.model

import com.iris.app.data.sync.MediaFingerprint

/**
 * A photo or video on the phone whose content was hashed only to learn
 * whether Iris already holds it, apart from the backup: also for folders the
 * backup leaves out, and before the backup ever ran (a new install, a new
 * phone). The gallery uses it to show one cell per photo.
 */
data class RecognizedMedia(
    /** The media store URI, as [MediaStoreKey.of] writes it. */
    val localUri: String,
    val sha256: String,
    /** The file as it was when hashed; another one means the hash is stale. */
    val fingerprint: MediaFingerprint,
    /** Whether the server said it holds this content, the last time it was asked. */
    val onServer: Boolean,
    val checkedAt: Long,
)
