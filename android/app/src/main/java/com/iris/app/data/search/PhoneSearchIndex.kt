package com.iris.app.data.search

import android.content.ContentValues
import android.content.Context
import android.database.Cursor
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper
import com.iris.app.data.model.MediaRecord
import com.iris.app.data.sync.MediaFingerprint
import java.text.Normalizer
import java.util.Locale

/** How much of the phone's photos had their written text read. */
data class PhoneTextCoverage(val read: Int, val total: Int) {
    val complete: Boolean get() = read >= total
}

/**
 * The words of the photos and videos on this phone: file name, folder and the
 * text written in them. It belongs to the phone, not to an Iris account, and
 * needs no server. All of it can be rebuilt from the media store.
 */
class PhoneSearchIndex(
    context: Context,
    name: String? = DATABASE_NAME,
) : SQLiteOpenHelper(context, name, null, DATABASE_VERSION) {

    /** A photo whose text was not read yet. */
    data class Unread(val id: Long, val uri: String, val fingerprint: MediaFingerprint?)

    override fun onConfigure(db: SQLiteDatabase) {
        super.onConfigure(db)
        db.enableWriteAheadLogging()
    }

    override fun onCreate(db: SQLiteDatabase) {
        db.execSQL(
            """
            CREATE TABLE phone_media (
                id INTEGER PRIMARY KEY,
                uri TEXT NOT NULL UNIQUE,
                record_index INTEGER NOT NULL,
                name TEXT NOT NULL,
                folded_name TEXT NOT NULL,
                folder TEXT,
                source_id TEXT,
                media_type TEXT NOT NULL,
                mime_type TEXT,
                taken REAL NOT NULL,
                size INTEGER,
                modified INTEGER,
                generation INTEGER,
                text_read INTEGER NOT NULL DEFAULT 0
            )
            """.trimIndent()
        )
        db.execSQL("CREATE INDEX idx_phone_media_taken ON phone_media(taken DESC, id DESC)")
        db.execSQL("CREATE INDEX idx_phone_media_unread ON phone_media(taken DESC) WHERE text_read = 0 AND media_type = 'image'")
        // Already folded by foldForSearch, so the index and the query agree on accents.
        db.execSQL("CREATE VIRTUAL TABLE phone_words USING fts4(name, folder, written, tokenize=unicode61)")
    }

    override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) {
        db.execSQL("DROP TABLE IF EXISTS phone_media")
        db.execSQL("DROP TABLE IF EXISTS phone_words")
        onCreate(db)
    }

    /**
     * Makes the index hold exactly [present], the phone's media now. Only what
     * is new, gone or changed is written; a changed file has its text read again.
     */
    fun update(present: List<MediaRecord>) {
        val stored = HashMap<String, Stored>()
        readableDatabase.rawQuery(
            "SELECT uri, id, name, folder, taken, size, modified, generation FROM phone_media", null
        ).use { cursor ->
            while (cursor.moveToNext()) {
                stored[cursor.getString(0)] = Stored(
                    cursor.getLong(1), cursor.getString(2), cursor.textOrNull(3), cursor.getDouble(4),
                    cursor.fingerprint(5),
                )
            }
        }
        val uris = present.mapNotNullTo(HashSet()) { it.deviceUri }
        val gone = stored.filterKeys { it !in uris }.values
        val changed = present.filter { record ->
            val known = record.deviceUri?.let(stored::get)
            record.deviceUri != null && (known == null || !known.matches(record))
        }
        if (gone.isEmpty() && changed.isEmpty()) return
        inTransaction { db ->
            for (item in gone) remove(db, item.id)
            for (record in changed) {
                val known = stored[record.deviceUri]
                // Renamed or moved: the pixels are the same, so the text read stays.
                if (known != null && known.sameContent(record)) rename(db, known.id, record)
                else {
                    known?.let { remove(db, it.id) }
                    add(db, record)
                }
            }
        }
    }

    /** The newest photos whose text was not read, at most [limit]. */
    fun unread(limit: Int): List<Unread> = readableDatabase.rawQuery(
        "SELECT id, uri, size, modified, generation FROM phone_media " +
            "WHERE text_read = 0 AND media_type = 'image' ORDER BY taken DESC LIMIT ?",
        arrayOf(limit.toString()),
    ).use { cursor ->
        buildList { while (cursor.moveToNext()) add(Unread(cursor.getLong(0), cursor.getString(1), cursor.fingerprint(2))) }
    }

    /** Records the text read from each photo; blank when it has none or could not be opened. */
    fun saveText(read: Map<Unread, String>) {
        if (read.isEmpty()) return
        inTransaction { db ->
            for ((item, text) in read) {
                // Gone or changed while it was read: this text is of the old file.
                val current = db.rawQuery(
                    "SELECT size, modified, generation FROM phone_media WHERE id = ? AND uri = ?",
                    arrayOf(item.id.toString(), item.uri),
                ).use { if (it.moveToFirst()) it.fingerprint(0) else return@use null }
                if (current != item.fingerprint) continue
                val id = arrayOf(item.id.toString())
                db.update("phone_words", ContentValues().apply { put("written", writtenForSearch(text)) }, "rowid = ?", id)
                db.update("phone_media", ContentValues().apply { put("text_read", 1) }, "id = ?", id)
            }
        }
    }

    fun coverage(): PhoneTextCoverage = readableDatabase.rawQuery(
        "SELECT COALESCE(SUM(text_read), 0), COUNT(*) FROM phone_media WHERE media_type = 'image'", null
    ).use { cursor ->
        cursor.moveToFirst()
        PhoneTextCoverage(read = cursor.getInt(0), total = cursor.getInt(1))
    }

    /**
     * Media holding every word of [query] (each may be the start of a longer
     * one), newest first; a blank query answers everything the rest keeps.
     * [nameOnly] looks for the query anywhere in the file name instead.
     * [from] and [until] are seconds, the second one excluded.
     */
    fun search(
        query: String,
        mediaType: String = "all",
        nameOnly: Boolean = false,
        from: Double? = null,
        until: Double? = null,
        limit: Int,
    ): Page {
        val where = mutableListOf<String>()
        val args = mutableListOf<String>()
        val folded = foldForSearch(query).trim()
        if (folded.isNotEmpty()) {
            if (nameOnly) {
                where += "instr(folded_name, ?) > 0"
                args += folded
            } else {
                val words = WORD.findAll(folded).map { it.value }.toList()
                if (words.isEmpty()) return Page(emptyList(), 0)
                val meaningful = words.filterNot { it in STOP_WORDS }.ifEmpty { words }
                where += "id IN (SELECT rowid FROM phone_words WHERE phone_words MATCH ?)"
                args += meaningful.joinToString(" ") { "$it*" }
            }
        }
        if (mediaType != "all") {
            where += "media_type = ?"
            args += mediaType
        }
        // Inlined numbers: a bound argument is text, which SQLite orders after any number.
        from?.let { where += "taken >= $it" }
        until?.let { where += "taken < $it" }
        val condition = if (where.isEmpty()) "" else "WHERE " + where.joinToString(" AND ")
        val arguments = args.toTypedArray()
        val total = readableDatabase.rawQuery("SELECT COUNT(*) FROM phone_media $condition", arguments)
            .use { if (it.moveToFirst()) it.getInt(0) else 0 }
        val records = readableDatabase.rawQuery(
            "SELECT uri, record_index, name, folder, source_id, media_type, mime_type, taken, size, modified, generation " +
                "FROM phone_media $condition ORDER BY taken DESC, id DESC LIMIT $limit",
            arguments,
        ).use { cursor -> buildList { while (cursor.moveToNext()) add(cursor.toRecord()) } }
        return Page(records, total)
    }

    data class Page(val records: List<MediaRecord>, val total: Int)

    private class Stored(
        val id: Long,
        val name: String,
        val folder: String?,
        val taken: Double,
        val fingerprint: MediaFingerprint?,
    ) {
        fun matches(record: MediaRecord) = name == record.arquivo && folder == record.deviceFolder &&
            taken == (record.fileMtime ?: 0.0) && fingerprint == record.deviceFingerprint

        fun sameContent(record: MediaRecord) = fingerprint != null && record.deviceFingerprint != null &&
            fingerprint.size == record.deviceFingerprint.size &&
            fingerprint.dateModifiedSeconds == record.deviceFingerprint.dateModifiedSeconds
    }

    private fun add(db: SQLiteDatabase, record: MediaRecord) {
        val id = db.insertOrThrow("phone_media", null, values(record).apply { put("uri", record.deviceUri) })
        db.insertOrThrow("phone_words", null, words(record).apply {
            put("rowid", id)
            put("written", "")
        })
    }

    private fun rename(db: SQLiteDatabase, id: Long, record: MediaRecord) {
        db.update("phone_media", values(record), "id = ?", arrayOf(id.toString()))
        db.update("phone_words", words(record), "rowid = ?", arrayOf(id.toString()))
    }

    private fun remove(db: SQLiteDatabase, id: Long) {
        db.delete("phone_words", "rowid = ?", arrayOf(id.toString()))
        db.delete("phone_media", "id = ?", arrayOf(id.toString()))
    }

    private fun words(record: MediaRecord) = ContentValues().apply {
        put("name", foldForSearch(record.arquivo))
        put("folder", foldForSearch(record.deviceFolder.orEmpty()))
    }

    private fun values(record: MediaRecord) = ContentValues().apply {
        put("record_index", record.index)
        put("name", record.arquivo)
        put("folded_name", foldForSearch(record.arquivo))
        put("folder", record.deviceFolder)
        put("source_id", record.deviceSourceId)
        put("media_type", record.mediaType)
        put("mime_type", record.mimeType)
        put("taken", record.fileMtime ?: 0.0)
        put("size", record.deviceFingerprint?.size)
        put("modified", record.deviceFingerprint?.dateModifiedSeconds)
        put("generation", record.deviceFingerprint?.generation)
    }

    private fun Cursor.toRecord() = MediaRecord(
        index = getInt(1),
        arquivo = getString(2),
        fileSize = if (isNull(8)) null else getLong(8),
        fileMtime = getDouble(7),
        mediaType = getString(5),
        deviceUri = getString(0),
        mimeType = textOrNull(6),
        deviceSourceId = textOrNull(4),
        deviceFolder = textOrNull(3),
        deviceFingerprint = fingerprint(8),
    )

    private fun Cursor.textOrNull(column: Int): String? = if (isNull(column)) null else getString(column)

    /** The fingerprint in [first] and the two columns after it: size, date changed, generation. */
    private fun Cursor.fingerprint(first: Int): MediaFingerprint? = if (isNull(first)) null else MediaFingerprint(
        size = getLong(first),
        dateModifiedSeconds = if (isNull(first + 1)) null else getLong(first + 1),
        generation = getLong(first + 2),
    )

    private inline fun inTransaction(block: (SQLiteDatabase) -> Unit) {
        val db = writableDatabase
        db.beginTransactionNonExclusive()
        try {
            block(db)
            db.setTransactionSuccessful()
        } finally {
            db.endTransaction()
        }
    }

    companion object {
        const val DATABASE_NAME = "iris_phone_search.db"
        const val DATABASE_VERSION = 1
        private val WORD = Regex("[\\p{L}\\p{N}]+")

        /** The words the server's search also leaves out (core/search/search_types.py). */
        private val STOP_WORDS = setOf(
            "a", "an", "and", "are", "as", "at", "da", "de", "do", "dos", "das", "e", "em", "for", "in", "is",
            "na", "no", "of", "on", "or", "para", "the", "to", "um", "uma", "with",
            "pra", "pras", "pro", "pros", "num", "numa", "com", "por", "que",
        )
    }
}

private val MARKS = Regex("\\p{Mn}+")

/** Lower case and without accents, so "Cafe" finds "café". */
internal fun foldForSearch(text: String): String =
    Normalizer.normalize(text.lowercase(Locale.ROOT), Normalizer.Form.NFD).replace(MARKS, "")

private val WORD = Regex("[\\p{L}\\p{Nd}]+")

/**
 * [text] read from a photo, folded, with the likely spelling beside each word
 * that mixes letters and digits: the reader takes O for 0 and l or I for 1
 * ("RECIB0"), and the word as the person types it found nothing. The word as
 * read stays, since codes and plates do mix them.
 */
internal fun writtenForSearch(text: String): String {
    val folded = foldForSearch(text)
    val likely = WORD.findAll(folded).map { it.value }
        .filter { word -> word.any(Char::isLetter) && word.any { it in "015" } }
        .flatMap { word ->
            val letters = word.replace('0', 'o').replace('5', 's')
            listOf(letters.replace('1', 'l'), letters.replace('1', 'i'))
        }
        .distinct()
        .joinToString(" ")
    return if (likely.isEmpty()) folded else "$folded\n$likely"
}
