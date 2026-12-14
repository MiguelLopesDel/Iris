package com.iris.app.ui.validation

import android.graphics.Bitmap
import java.io.File
import java.io.FileOutputStream
import java.time.Instant
import java.util.concurrent.CopyOnWriteArrayList
import kotlinx.serialization.Serializable
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json

@Serializable
data class InvariantEntry(
    val name: String,
    val passed: Boolean,
    val detail: String,
)

@Serializable
data class CheckEntry(
    val id: String,
    val platform: String,
    val category: String,
    val screen: String,
    val state: String,
    val viewport: String,
    val width: Int,
    val height: Int,
    val theme: String,
    val font_scale: Float,
    val passed: Boolean,
    val duration_ms: Long,
    val screenshot: String? = null,
    val invariants: List<InvariantEntry> = emptyList(),
    val transitions: List<String> = emptyList(),
    val error: String? = null,
)

@Serializable
data class SuiteManifest(
    val suite: String,
    val generated_at: String,
    val checks: List<CheckEntry>,
)

/**
 * Collects Android JVM validation entries and persists them in the shared JSON
 * manifest schema consumed by ``scripts/ui_report.py``.
 */
object UiReportRecorder {
    private val entries = CopyOnWriteArrayList<CheckEntry>()
    private val json = Json { prettyPrint = true; encodeDefaults = true }

    fun reportDir(): File? {
        val raw = System.getProperty("iris.uiReportDir")?.trim().orEmpty()
            .ifEmpty { System.getenv("IRIS_UI_REPORT_DIR")?.trim().orEmpty() }
        if (raw.isEmpty()) return null
        return File(raw).also { it.mkdirs() }
    }

    fun saveScreenshot(screen: String, state: String, specName: String, bitmap: Bitmap): String? {
        val root = reportDir() ?: return null
        val shotsDir = File(root, "screenshots/android-jvm").also { it.mkdirs() }
        val safeName = "${screen}__${state}__${specName}.png".replace(Regex("[^a-zA-Z0-9._-]"), "_")
        val outFile = File(shotsDir, safeName)
        FileOutputStream(outFile).use { stream ->
            bitmap.compress(Bitmap.CompressFormat.PNG, 100, stream)
        }
        return "screenshots/android-jvm/$safeName"
    }

    fun record(entry: CheckEntry, suiteName: String = "android-jvm") {
        entries.removeIf { it.id == entry.id }
        entries.add(entry)
        flush(suiteName)
    }

    @Synchronized
    fun flush(suiteName: String = "android-jvm") {
        val root = reportDir() ?: return
        val manifestsDir = File(root, "manifests").also { it.mkdirs() }
        val target = File(manifestsDir, "$suiteName.json")
        val merged = linkedMapOf<String, CheckEntry>()
        if (target.isFile) {
            runCatching {
                json.decodeFromString(SuiteManifest.serializer(), target.readText(Charsets.UTF_8))
                    .checks.forEach { merged[it.id] = it }
            }
        }
        entries.forEach { merged[it.id] = it }
        val manifest = SuiteManifest(
            suite = suiteName,
            generated_at = Instant.now().toString(),
            checks = merged.values.sortedBy { it.id },
        )
        target.writeText(json.encodeToString(manifest), Charsets.UTF_8)
    }
}
