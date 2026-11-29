package com.iris.app.data.sync

import androidx.annotation.StringRes
import com.iris.app.R
import com.iris.app.ui.text.appString

/**
 * Why the app failed an upload, as it is stored in `upload_jobs.error_message`.
 *
 * The row keeps a code ("iris:server_state:blocked"), not a sentence, and the
 * text is chosen when it is shown, in the language the app runs in then. A
 * stored sentence stayed in the language it was written in: Portuguese, on a
 * phone set to English. A message the server sent is stored as it came and
 * shown as it is.
 */
enum class UploadFailure(val code: String, @StringRes val text: Int) {
    UNREADABLE("unreadable", R.string.upload_failure_unreadable),
    SOURCE_MISSING("source_missing", R.string.upload_failure_source_missing),
    /** Detail: the state the server reported. */
    SERVER_STATE("server_state", R.string.upload_failure_server_state),
    BYTES_MISMATCH("bytes_mismatch", R.string.upload_failure_bytes_mismatch),
    PROCESSING_FAILED("processing_failed", R.string.upload_failure_processing_failed),
    COMPLETE_FAILED("complete_failed", R.string.upload_failure_complete_failed),
    RESERVE_FAILED("reserve_failed", R.string.upload_failure_reserve_failed),
    OFFSET_CONFLICT("offset_conflict", R.string.upload_failure_offset_conflict),
    /** Detail: the HTTP status. */
    HTTP_ERROR("http_error", R.string.upload_failure_http_error),
    UNKNOWN("unknown", R.string.upload_failure_unknown),
    INCOMPLETE_BATCH("incomplete_batch", R.string.upload_failure_incomplete_batch),
    MISSING_UPLOAD_ID("missing_upload_id", R.string.upload_failure_missing_upload_id),
    ;

    /** The value to store; [detail] fills the text's placeholder. */
    fun stored(detail: Any? = null): String =
        if (detail == null) "$PREFIX$code" else "$PREFIX$code:$detail"

    companion object {
        const val PREFIX = "iris:"

        private val byCode = entries.associateBy { it.code }

        /** The text to show for a stored error: a code translated now, anything else as it is. */
        fun describe(stored: String?): String? {
            if (stored.isNullOrBlank()) return stored
            val decoded = decode(stored) ?: return stored
            val (failure, detail) = decoded
            return appString(failure.text, detail.orEmpty()).ifEmpty { stored }
        }

        internal fun decode(stored: String): Pair<UploadFailure, String?>? {
            if (!stored.startsWith(PREFIX)) return null
            val body = stored.removePrefix(PREFIX)
            val code = body.substringBefore(':')
            val failure = byCode[code] ?: return null
            return failure to body.substringAfter(':', "").ifEmpty { null }
        }

        private val legacyHttp = Regex("""^Erro HTTP (\d{3})(?: durante envio)?$""")
        private const val LEGACY_STATE = "O servidor informa que este envio está em estado "

        /**
         * The code for a sentence an earlier version stored, or null for any other text
         * (a server message stays as it is). Used once, by the database upgrade.
         */
        fun fromLegacy(text: String): String? {
            legacyHttp.matchEntire(text)?.let { return HTTP_ERROR.stored(it.groupValues[1]) }
            if (text.startsWith(LEGACY_STATE)) return SERVER_STATE.stored(text.removePrefix(LEGACY_STATE))
            return when (text) {
                "O Android não deixa o Iris ler este arquivo. Libere o acesso às fotos e tente de novo." -> UNREADABLE
                "O arquivo não existe mais no aparelho" -> SOURCE_MISSING
                "O servidor recebeu bytes diferentes do arquivo" -> BYTES_MISMATCH
                "O servidor não conseguiu processar a mídia enviada" -> PROCESSING_FAILED
                "Falha ao concluir o envio" -> COMPLETE_FAILED
                "Falha ao reservar envio" -> RESERVE_FAILED
                "Conflito persistente de offset no upload (409)" -> OFFSET_CONFLICT
                "Erro desconhecido durante envio" -> UNKNOWN
                "O servidor retornou um lote de inicialização incompleto ou incompatível",
                "O servidor retornou um lote de conclusão incompleto ou incompatível" -> INCOMPLETE_BATCH
                "Resposta do servidor sem upload_id" -> MISSING_UPLOAD_ID
                else -> null
            }?.stored()
        }
    }
}
