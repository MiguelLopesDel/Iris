package com.iris.app.ui.validation

import android.app.Application
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performScrollTo
import androidx.compose.ui.unit.dp
import androidx.test.core.app.ApplicationProvider
import com.iris.app.R
import com.iris.app.data.model.DeviceMediaSource
import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.OnThisDayYear
import com.iris.app.data.model.SyncRun
import com.iris.app.data.model.SyncRunOutcome
import com.iris.app.data.model.SyncRunTrigger
import com.iris.app.data.remote.ServerCompat
import com.iris.app.data.sync.UploadSpeedSnapshot
import com.iris.app.ui.components.EmptyState
import com.iris.app.ui.screens.detail.ChipRow
import com.iris.app.ui.screens.gallery.BackupState
import com.iris.app.ui.screens.gallery.BackupStatusButton
import com.iris.app.ui.screens.gallery.CompatBanner
import com.iris.app.ui.screens.gallery.GalleryTitle
import com.iris.app.ui.screens.gallery.GalleryTypeChips
import com.iris.app.ui.screens.gallery.OnThisDaySection
import com.iris.app.ui.screens.settings.AppearanceSettings
import com.iris.app.ui.screens.sync.BackgroundSyncAccess
import com.iris.app.ui.screens.sync.BackgroundSyncAccessCard
import com.iris.app.ui.screens.sync.BackupFolders
import com.iris.app.ui.screens.sync.DeviceMediaSourcePicker
import com.iris.app.ui.screens.sync.ServerSpeedTestPanel
import com.iris.app.ui.screens.sync.SyncRunCard
import com.iris.app.ui.screens.sync.UploadSpeedPanel
import com.iris.app.ui.screens.sync.backupFolderSections
import com.iris.app.ui.theme.ThemeColors
import com.iris.app.ui.theme.ThemeMode
import org.junit.Assert.assertEquals
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.ParameterizedRobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode

/**
 * JVM Compose UI matrix powered by Robolectric.
 *
 * Exercises production Iris Compose screens and interactive surfaces across
 * compact phones, large accessibility fonts (1.5x), landscape orientation, and
 * tablets — verifying viewport bounds, non-overlapping controls, and visible
 * state markers without requiring a running emulator.
 */
@RunWith(ParameterizedRobolectricTestRunner::class)
@GraphicsMode(GraphicsMode.Mode.NATIVE)
@Config(sdk = [34], application = Application::class)
class ComposeScreenMatrixTest(private val spec: ScreenSpec) {

    @get:Rule
    val compose = createComposeRule()

    private fun res(id: Int): String =
        ApplicationProvider.getApplicationContext<Application>().getString(id)

    private val syntheticSources = listOf(
        DeviceMediaSource("camera", "Camera", "DCIM/Camera/", "external", "image", 128),
        DeviceMediaSource("screenshots", "Screenshots", "Pictures/Screenshots/", "external", "image", 24),
        DeviceMediaSource("whatsapp", "WhatsApp Images", "Pictures/WhatsApp/", "external", "image", 41),
        DeviceMediaSource("movies", "Movies", "Movies/", "external", "video", 7),
    )

    @Test
    fun folderPicker_populated_fitsViewportWithoutOverlap() {
        compose.auditScreen(
            screen = "sync_folder_picker",
            state = "populated_sheet",
            spec = spec,
            expectedTexts = listOf(res(R.string.sync_source_picker_title), res(R.string.sync_source_picker_clear)),
            forbiddenTexts = listOf(res(R.string.sync_source_picker_loading)),
        ) {
            var selected by remember { mutableStateOf(setOf("camera")) }
            DeviceMediaSourcePicker(
                sources = syntheticSources,
                selectedIds = selected,
                isLoading = false,
                hasLimitedMediaAccess = false,
                errorMessage = null,
                onToggleSource = { id, on -> selected = if (on) selected + id else selected - id },
                onClearSelection = { selected = emptySet() },
                onRefresh = {},
                onRequestMediaAccess = {},
                onDismiss = {},
            )
        }
    }

    @Test
    fun folderList_groupedRows_fitViewportWithoutOverlap() {
        val sections = BackupFolders.sections(syntheticSources, query = "")
        compose.auditScreen(
            screen = "sync_folder_list",
            state = "grouped_rows",
            spec = spec,
            expectedTexts = listOf("WhatsApp"),
        ) {
            LazyColumn(
                modifier = Modifier
                    .fillMaxSize()
                    .padding(horizontal = 16.dp, vertical = 8.dp),
            ) {
                backupFolderSections(
                    sections = sections,
                    selectedIds = setOf("camera"),
                    expandedGroups = emptySet(),
                    othersExpanded = false,
                    onToggleGroupExpanded = {},
                    onToggleOthers = {},
                    onSetSources = { _, _ -> },
                )
            }
        }
    }

    @Test
    fun folderPicker_loading_empty_and_error_states() {
        compose.auditScreen(
            screen = "sync_folder_picker",
            state = "loading",
            spec = spec,
            expectedTexts = listOf(res(R.string.sync_source_picker_loading)),
            forbiddenTexts = listOf(res(R.string.sync_source_picker_no_sources)),
        ) {
            DeviceMediaSourcePicker(
                sources = emptyList(),
                selectedIds = emptySet(),
                isLoading = true,
                hasLimitedMediaAccess = false,
                errorMessage = null,
                onToggleSource = { _, _ -> },
                onClearSelection = {},
                onRefresh = {},
                onRequestMediaAccess = {},
                onDismiss = {},
            )
        }
    }

    @Test
    fun folderPicker_errorState_showsErrorMessage() {
        val errorText = "Media access unavailable"
        compose.auditScreen(
            screen = "sync_folder_picker",
            state = "error",
            spec = spec,
            expectedTexts = listOf(errorText),
            forbiddenTexts = listOf(res(R.string.sync_source_picker_loading)),
        ) {
            DeviceMediaSourcePicker(
                sources = emptyList(),
                selectedIds = emptySet(),
                isLoading = false,
                hasLimitedMediaAccess = false,
                errorMessage = errorText,
                onToggleSource = { _, _ -> },
                onClearSelection = {},
                onRefresh = {},
                onRequestMediaAccess = {},
                onDismiss = {},
            )
        }
    }

    @Test
    fun galleryHeader_andBanners_fitViewport() {
        compose.auditScreen(
            screen = "gallery_header",
            state = "populated_with_compat_notice",
            spec = spec,
            expectedTexts = listOf(res(R.string.gallery_title)),
        ) {
            Column(
                modifier = Modifier
                    .fillMaxSize()
                    .verticalScroll(rememberScrollState())
                    .padding(12.dp),
                verticalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    GalleryTitle(
                        typeCounts = mapOf("image" to 1240, "video" to 38, "audio" to 6),
                        totalItems = 1284,
                    )
                    BackupStatusButton(state = BackupState.OK, onClick = {})
                }
                GalleryTypeChips(selected = "all", onSelect = {}, onJumpToMonth = {})
                CompatBanner(state = ServerCompat.State(serverProtocol = 0))
            }
        }
    }

    @Test
    fun onThisDayCards_fitViewport_andOpenTheirYear() {
        val years = listOf(3, 1, 2).mapIndexed { i, covers ->
            OnThisDayYear(
                year = 2025 - i, yearsAgo = i + 1, total = 78 - i,
                records = List(covers) { MediaRecord(index = i * 10 + it) },
            )
        }
        val opened = mutableListOf<Int>()
        compose.auditScreen(
            screen = "gallery_on_this_day",
            state = "three_years",
            spec = spec,
            expectedTexts = listOf(res(R.string.on_this_day_title)),
        ) {
            OnThisDaySection(years, imageOf = { android.graphics.drawable.ColorDrawable(0xFF557799.toInt()) }) {
                opened += it.year
            }
        }
        compose.onNodeWithText("2025", substring = true).performClick()
        assertEquals(listOf(2025), opened)
    }

    @Test
    fun detailChips_eachOpensWhatItNames() {
        val opened = mutableListOf<String>()
        compose.auditScreen(
            screen = "detail_chips",
            state = "subjects",
            spec = spec,
            expectedTexts = listOf("human face", "poster"),
        ) {
            ChipRow(listOf("human face", "poster"), label = { it }, onClick = { subject, _ -> opened += subject })
        }
        compose.onNodeWithText("poster").performScrollTo().performClick()
        assertEquals(listOf("poster"), opened)
    }

    @Test
    fun syncDashboardCards_activeUploadAndAccessPrompts_fitViewport() {
        val activeSpeed = UploadSpeedSnapshot(
            running = true,
            currentBytesPerSecond = 8_500_000.0,
            averageBytesPerSecond = 6_200_000.0,
            runBytes = 42_000_000L,
            runItems = 12L,
            runElapsedMillis = 7_000L,
            runNumber = 1L,
        )
        val completedRun = SyncRun(
            id = 1L,
            startedAtMillis = 1_700_000_000_000L,
            endedAtMillis = 1_700_000_120_000L,
            trigger = SyncRunTrigger.MANUAL,
            startedInForeground = true,
            bytes = 42_000_000L,
            items = 12L,
            uploadMillis = 6_800L,
            outcome = SyncRunOutcome.COMPLETED,
            stopReason = null,
            detail = null,
            foregroundService = true,
        )

        compose.auditScreen(
            screen = "sync_dashboard",
            state = "active_upload_and_permissions",
            spec = spec,
            expectedTexts = listOf(res(R.string.sync_background_title)),
        ) {
            Column(
                modifier = Modifier
                    .fillMaxSize()
                    .verticalScroll(rememberScrollState())
                    .padding(16.dp),
                verticalArrangement = Arrangement.spacedBy(12.dp),
            ) {
                BackgroundSyncAccessCard(
                    access = BackgroundSyncAccess(
                        batteryUnrestricted = false,
                        notificationsAllowed = false,
                    ),
                    onAllowBattery = {},
                    onAllowNotifications = {},
                )
                UploadSpeedPanel(speed = activeSpeed, remainingBytes = 120_000_000L)
                SyncRunCard(run = completedRun, activeRunIds = emptySet())
                ServerSpeedTestPanel(
                    running = false,
                    results = emptyList(),
                    error = null,
                    enabled = true,
                    onRun = {},
                )
            }
        }
    }

    @Test
    fun appearanceSettings_fitsViewport() {
        compose.auditScreen(
            screen = "settings_appearance",
            state = if (spec.darkTheme) "dark_iris" else "light_system",
            spec = spec,
            expectedTexts = listOf(res(R.string.appearance_title), res(R.string.appearance_dark)),
        ) {
            Column(
                modifier = Modifier
                    .fillMaxSize()
                    .verticalScroll(rememberScrollState())
                    .padding(16.dp),
            ) {
                AppearanceSettings(
                    mode = if (spec.darkTheme) ThemeMode.DARK else ThemeMode.LIGHT,
                    colors = ThemeColors.IRIS,
                    onMode = {},
                    onColors = {},
                )
            }
        }
    }

    @Test
    fun emptyState_withActionButton_fitsViewport() {
        compose.auditScreen(
            screen = "empty_state",
            state = "retryable_error",
            spec = spec,
            expectedTexts = listOf("Connection lost", res(R.string.common_retry)),
        ) {
            EmptyState(
                title = "Connection lost",
                message = "Could not reach the server. Check your network and try again.",
                actionLabel = res(R.string.common_retry),
                onAction = {},
            )
        }
    }

    companion object {
        @JvmStatic
        @ParameterizedRobolectricTestRunner.Parameters(name = "{0}")
        fun specs(): List<Array<Any>> = ScreenSpec.active().map { arrayOf(it) }
    }
}
