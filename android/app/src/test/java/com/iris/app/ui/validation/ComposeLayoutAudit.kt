package com.iris.app.ui.validation

import android.graphics.Bitmap
import android.graphics.Canvas
import android.view.View
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.size
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Rect
import androidx.compose.ui.graphics.asAndroidBitmap
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.SemanticsActions
import androidx.compose.ui.semantics.SemanticsNode
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.semantics.getOrNull
import androidx.compose.ui.test.captureToImage
import androidx.compose.ui.test.isRoot
import androidx.compose.ui.test.junit4.ComposeContentTestRule
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.unit.Density
import androidx.compose.ui.unit.dp
import com.iris.app.ui.theme.IrisTheme
import kotlin.math.max
import kotlin.math.min
import org.junit.Assert.assertTrue

const val MATRIX_VIEWPORT_TAG = "iris-ui-matrix-viewport"

/**
 * Renders [content] inside a deterministic viewport defined by [spec], audits
 * Compose layout and semantics invariants, optionally captures a PNG screenshot
 * into the shared report directory, and fails the test if any invariant breaks.
 */
fun ComposeContentTestRule.auditScreen(
    screen: String,
    state: String,
    spec: ScreenSpec,
    expectedTexts: List<String> = emptyList(),
    forbiddenTexts: List<String> = emptyList(),
    content: @Composable () -> Unit,
) {
    val startedAt = System.currentTimeMillis()
    var hostView: View? = null
    setContent {
        hostView = LocalView.current
        CompositionLocalProvider(
            LocalDensity provides Density(density = spec.density, fontScale = spec.fontScale)
        ) {
            IrisTheme(darkTheme = spec.darkTheme) {
                Surface(
                    color = MaterialTheme.colorScheme.background,
                    modifier = Modifier
                        .size(spec.widthDp.dp, spec.heightDp.dp)
                        .background(MaterialTheme.colorScheme.background)
                        .testTag(MATRIX_VIEWPORT_TAG),
                ) {
                    Box(modifier = Modifier.size(spec.widthDp.dp, spec.heightDp.dp)) {
                        content()
                    }
                }
            }
        }
    }
    waitForIdle()

    val viewportNode = onNodeWithTag(MATRIX_VIEWPORT_TAG, useUnmergedTree = false)
        .fetchSemanticsNode("Viewport root not found for $screen/$state/${spec.name}")
    val rootBounds = viewportNode.boundsInRoot

    // Walk every Compose semantics root (including ModalBottomSheet / Dialog popups).
    val allRoots = onAllNodes(isRoot(), useUnmergedTree = false).fetchSemanticsNodes()
    val allNodes = allRoots.flatMap(::collectNodes).ifEmpty { collectNodes(viewportNode) }
    val rootIds = allRoots.mapTo(mutableSetOf()) { it.id }.apply { add(viewportNode.id) }
    val clickableNodes = allNodes.filter { node ->
        node.id !in rootIds &&
            node.config.getOrNull(SemanticsActions.OnClick) != null &&
            node.boundsInRoot.width > 0.5f &&
            node.boundsInRoot.height > 0.5f
    }

    val clippedControls = mutableListOf<String>()
    val horizontalScrollers = allNodes
        .filter { it.config.getOrNull(SemanticsProperties.HorizontalScrollAxisRange) != null }
        .map { it.boundsInRoot }

    for (node in clickableNodes) {
        val nodeRootBounds = node.root?.let { root ->
            allRoots.firstOrNull { it.root == root }?.boundsInRoot
        } ?: rootBounds
        val bounds = node.boundsInRoot
        val insideVerticalViewport = bounds.bottom > nodeRootBounds.top && bounds.top < nodeRootBounds.bottom
        if (!insideVerticalViewport) continue
        val insideHorizontalScroller = horizontalScrollers.any { scroller ->
            bounds.top >= scroller.top - 2f && bounds.bottom <= scroller.bottom + 2f
        }
        if (insideHorizontalScroller) continue
        if (bounds.left < nodeRootBounds.left - 2f || bounds.right > nodeRootBounds.right + 2f) {
            clippedControls += "${describeNode(node)} (left=${bounds.left.toInt()}, right=${bounds.right.toInt()}, rootRight=${nodeRootBounds.right.toInt()})"
        }
    }

    // Check overlapping sibling clickable nodes (same parent) within the viewport.
    val overlappingSiblings = mutableListOf<String>()
    val byParent = clickableNodes.groupBy { it.parent?.id }
    for ((_, siblings) in byParent) {
        if (siblings.size < 2) continue
        for (i in siblings.indices) {
            val a = siblings[i].boundsInRoot
            if (a.bottom <= rootBounds.top || a.top >= rootBounds.bottom) continue
            for (j in i + 1 until siblings.size) {
                val b = siblings[j].boundsInRoot
                if (b.bottom <= rootBounds.top || b.top >= rootBounds.bottom) continue
                val area = intersectionArea(a, b)
                if (area > 25f) {
                    overlappingSiblings += "${describeNode(siblings[i])} <-> ${describeNode(siblings[j])} (${area.toInt()}px2)"
                }
            }
        }
    }

    val allTexts = collectAllText(allNodes)
    val missingTexts = expectedTexts.filter { wanted -> allTexts.none { it.contains(wanted, ignoreCase = true) } }
    val leakedForbidden = forbiddenTexts.filter { unwanted -> allTexts.any { it.contains(unwanted, ignoreCase = true) } }

    val invariants = listOf(
        InvariantEntry(
            name = "root_bounds_positive",
            passed = rootBounds.width > 0f && rootBounds.height > 0f,
            detail = "root=${rootBounds.width.toInt()}x${rootBounds.height.toInt()}px",
        ),
        InvariantEntry(
            name = "clickable_controls_in_viewport",
            passed = clippedControls.isEmpty(),
            detail = if (clippedControls.isEmpty()) {
                "${clickableNodes.size} clickable controls inside viewport"
            } else {
                "clipped: ${clippedControls.take(4).joinToString("; ")}"
            },
        ),
        InvariantEntry(
            name = "no_overlapping_sibling_controls",
            passed = overlappingSiblings.isEmpty(),
            detail = if (overlappingSiblings.isEmpty()) {
                "no overlapping sibling clickable controls"
            } else {
                overlappingSiblings.take(3).joinToString("; ")
            },
        ),
        InvariantEntry(
            name = "expected_state_visible",
            passed = missingTexts.isEmpty() && leakedForbidden.isEmpty(),
            detail = buildString {
                if (missingTexts.isEmpty() && leakedForbidden.isEmpty()) {
                    append("matched ${expectedTexts.size} expected marker(s), 0 forbidden")
                } else {
                    if (missingTexts.isNotEmpty()) append("missing=${missingTexts.joinToString(", ")} ")
                    if (leakedForbidden.isNotEmpty()) append("forbidden=${leakedForbidden.joinToString(", ")}")
                }
            }.trim(),
        ),
    )

    val screenshotRel = if (UiReportRecorder.reportDir() != null) {
        captureBitmapSafe(hostView, spec)?.let { bmp ->
            UiReportRecorder.saveScreenshot(screen, state, spec.name, bmp)
        }
    } else {
        null
    }

    val passed = invariants.all { it.passed }
    val errorSummary = invariants.filterNot { it.passed }.joinToString("\n") { "${it.name}: ${it.detail}" }
        .ifBlank { null }

    UiReportRecorder.record(
        CheckEntry(
            id = "android-jvm/$screen/$state/${spec.name}",
            platform = "android-jvm",
            category = "screen",
            screen = screen,
            state = state,
            viewport = spec.label,
            width = spec.widthDp,
            height = spec.heightDp,
            theme = spec.themeName,
            font_scale = spec.fontScale,
            passed = passed,
            duration_ms = System.currentTimeMillis() - startedAt,
            screenshot = screenshotRel,
            invariants = invariants,
            error = errorSummary,
        )
    )

    assertTrue("Layout invariant failed for $screen/$state/${spec.name}:\n$errorSummary", passed)
}

private fun ComposeContentTestRule.captureBitmapSafe(hostView: View?, spec: ScreenSpec): Bitmap? {
    runCatching {
        val roots = onAllNodes(isRoot())
        val count = roots.fetchSemanticsNodes().size
        return if (count > 1) {
            roots[count - 1].captureToImage().asAndroidBitmap()
        } else {
            onNodeWithTag(MATRIX_VIEWPORT_TAG).captureToImage().asAndroidBitmap()
        }
    }
    // Robolectric JVM fallback: render the Compose host view into a native bitmap.
    val view = hostView ?: return null
    return runCatching {
        runOnIdle {
            val width = max(1, min(view.width.takeIf { it > 0 } ?: spec.widthPx, spec.widthPx))
            val height = max(1, min(view.height.takeIf { it > 0 } ?: spec.heightPx, spec.heightPx))
            val bitmap = Bitmap.createBitmap(width, height, Bitmap.Config.ARGB_8888)
            val canvas = Canvas(bitmap)
            view.draw(canvas)
            bitmap
        }
    }.getOrNull()
}

private fun collectNodes(root: SemanticsNode): List<SemanticsNode> {
    val result = mutableListOf<SemanticsNode>()
    fun walk(node: SemanticsNode) {
        result += node
        node.children.forEach(::walk)
    }
    walk(root)
    return result
}

private fun collectAllText(nodes: List<SemanticsNode>): List<String> = buildList {
    for (node in nodes) {
        node.config.getOrNull(SemanticsProperties.Text)?.forEach { add(it.text) }
        node.config.getOrNull(SemanticsProperties.EditableText)?.let { add(it.text) }
        node.config.getOrNull(SemanticsProperties.ContentDescription)?.forEach { add(it) }
    }
}

private fun describeNode(node: SemanticsNode): String {
    val tag = node.config.getOrNull(SemanticsProperties.TestTag)
    val text = node.config.getOrNull(SemanticsProperties.Text)?.joinToString(" ") { it.text }
    val desc = node.config.getOrNull(SemanticsProperties.ContentDescription)?.joinToString(" ")
    return listOfNotNull(tag?.let { "#$it" }, text?.take(28), desc?.take(28))
        .firstOrNull()
        ?: "node#${node.id}"
}

private fun intersectionArea(a: Rect, b: Rect): Float {
    val ox = max(0f, min(a.right, b.right) - max(a.left, b.left))
    val oy = max(0f, min(a.bottom, b.bottom) - max(a.top, b.top))
    return ox * oy
}
