package com.iris.app.data.sync

import com.iris.app.ui.text.TestStrings
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class UploadFailureTest {
    @After
    fun restoreResolver() = TestStrings.uninstall()

    @Test
    fun `a stored code is shown in the language the app runs in`() {
        val stored = UploadFailure.SOURCE_MISSING.stored()

        TestStrings.install("values-en")
        assertEquals("The file is no longer on the device", UploadFailure.describe(stored))

        TestStrings.install()
        assertEquals("O arquivo não existe mais no aparelho", UploadFailure.describe(stored))
    }

    @Test
    fun `a detail fills the text`() {
        TestStrings.install("values-en")

        assertEquals("HTTP error 413 during upload", UploadFailure.describe(UploadFailure.HTTP_ERROR.stored(413)))
        assertEquals(
            "The server reports this upload is in state blocked",
            UploadFailure.describe(UploadFailure.SERVER_STATE.stored("blocked")),
        )
    }

    @Test
    fun `text that is not a known code is shown as it is`() {
        TestStrings.install("values-en")

        assertEquals("Arquivo grande demais", UploadFailure.describe("Arquivo grande demais"))
        assertEquals("iris:something_new", UploadFailure.describe("iris:something_new"))
        assertNull(UploadFailure.describe(null))
    }

    @Test
    fun `every code has a text in both languages`() {
        for (values in listOf("values", "values-en")) {
            TestStrings.install(values)
            for (failure in UploadFailure.entries) {
                val shown = UploadFailure.describe(failure.stored("x"))
                assertEquals("$values ${failure.code}", false, shown.isNullOrBlank() || shown.startsWith("iris:"))
            }
        }
    }

    @Test
    fun `sentences an earlier version stored become codes`() {
        assertEquals(UploadFailure.UNREADABLE.stored(), UploadFailure.fromLegacy(
            "O Android não deixa o Iris ler este arquivo. Libere o acesso às fotos e tente de novo.",
        ))
        assertEquals(UploadFailure.SOURCE_MISSING.stored(), UploadFailure.fromLegacy("O arquivo não existe mais no aparelho"))
        assertEquals(UploadFailure.HTTP_ERROR.stored("500"), UploadFailure.fromLegacy("Erro HTTP 500 durante envio"))
        assertEquals(UploadFailure.HTTP_ERROR.stored("413"), UploadFailure.fromLegacy("Erro HTTP 413"))
        assertEquals(
            UploadFailure.SERVER_STATE.stored("blocked"),
            UploadFailure.fromLegacy("O servidor informa que este envio está em estado blocked"),
        )
        assertNull("A server message is not ours to recode", UploadFailure.fromLegacy("Hash do arquivo não confere"))
    }
}
