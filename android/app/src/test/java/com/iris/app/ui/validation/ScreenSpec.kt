package com.iris.app.ui.validation

/**
 * Viewport, density, font-scale, and theme profiles used by the Android UI
 * layout matrix. The default subset covers compact phones, large accessibility
 * text, landscape orientation, and tablets; pass `-Diris.uiMatrixFull=true`
 * to exercise every profile including light theme variants.
 */
data class ScreenSpec(
    val name: String,
    val widthDp: Int,
    val heightDp: Int,
    val density: Float = 2.0f,
    val fontScale: Float = 1.0f,
    val darkTheme: Boolean = true,
    val fullOnly: Boolean = false,
) {
    val label: String
        get() = "$name (${widthDp}x${heightDp}dp)"

    val themeName: String
        get() = if (darkTheme) "dark" else "light"

    val widthPx: Int
        get() = (widthDp * density).toInt()

    val heightPx: Int
        get() = (heightDp * density).toInt()

    companion object {
        val CompactPhone = ScreenSpec(
            name = "compact_phone",
            widthDp = 320,
            heightDp = 568,
            density = 2.0f,
            fontScale = 1.0f,
            darkTheme = true,
        )
        val StandardPhone = ScreenSpec(
            name = "standard_phone",
            widthDp = 411,
            heightDp = 915,
            density = 2.0f,
            fontScale = 1.0f,
            darkTheme = true,
            fullOnly = true,
        )
        val LargeFontPhone = ScreenSpec(
            name = "large_font_phone",
            widthDp = 360,
            heightDp = 780,
            density = 2.0f,
            fontScale = 1.5f,
            darkTheme = true,
        )
        val LandscapePhone = ScreenSpec(
            name = "landscape_phone",
            widthDp = 800,
            heightDp = 360,
            density = 2.0f,
            fontScale = 1.0f,
            darkTheme = true,
        )
        val TabletPortrait = ScreenSpec(
            name = "tablet_portrait",
            widthDp = 840,
            heightDp = 1180,
            density = 1.5f,
            fontScale = 1.0f,
            darkTheme = true,
        )
        val CompactLight = ScreenSpec(
            name = "compact_phone_light",
            widthDp = 360,
            heightDp = 640,
            density = 2.0f,
            fontScale = 1.0f,
            darkTheme = false,
            fullOnly = true,
        )

        val All: List<ScreenSpec> = listOf(
            CompactPhone,
            StandardPhone,
            LargeFontPhone,
            LandscapePhone,
            TabletPortrait,
            CompactLight,
        )

        fun active(): List<ScreenSpec> {
            val full = System.getProperty("iris.uiMatrixFull").equals("true", ignoreCase = true) ||
                System.getenv("IRIS_UI_MATRIX_FULL") == "1"
            return All.filter { full || !it.fullOnly }
        }
    }
}
