package com.iris.app

import android.app.LocaleManager
import android.content.Context
import android.os.Build
import android.os.LocaleList
import android.os.SystemClock
import androidx.test.platform.app.InstrumentationRegistry
import org.junit.rules.ExternalResource

/**
 * Shows the app in Portuguese, its default language, whatever the emulator's
 * is, for a class that finds views by their text: a new emulator speaks
 * English and the app follows it. The app's own language exists since API 33;
 * on an older emulator the system language has to be changed by hand.
 */
class PortugueseUiRule : ExternalResource() {
    private val context: Context
        get() = InstrumentationRegistry.getInstrumentation().targetContext.applicationContext

    private val language: String
        get() = context.resources.configuration.locales[0].language

    private var previous: LocaleList? = null

    override fun before() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val locales = context.getSystemService(LocaleManager::class.java)
            previous = locales.applicationLocales
            locales.applicationLocales = LocaleList.forLanguageTags("pt-BR")
            // The system hands the new configuration to the process a moment later.
            val deadline = SystemClock.uptimeMillis() + 10_000
            while (language != "pt" && SystemClock.uptimeMillis() < deadline) SystemClock.sleep(50)
        }
        check(language != "en") { "These tests look for Portuguese text: set the emulator to Portuguese." }
    }

    override fun after() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            previous?.let { context.getSystemService(LocaleManager::class.java).applicationLocales = it }
        }
    }
}
