package com.iris.app.ui.components

import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.ui.ExperimentalComposeUiApi
import androidx.compose.ui.Modifier
import androidx.compose.ui.autofill.AutofillNode
import androidx.compose.ui.autofill.AutofillType
import androidx.compose.ui.composed
import androidx.compose.ui.focus.onFocusChanged
import androidx.compose.ui.layout.boundsInWindow
import androidx.compose.ui.layout.onGloballyPositioned
import androidx.compose.ui.platform.LocalAutofill
import androidx.compose.ui.platform.LocalAutofillTree

/**
 * Declares what a text field holds to Android's autofill service, so password managers
 * (Bitwarden, 1Password, KeePassDX, Google...) recognise it and offer to fill it.
 * Compose fields carry no autofill hint on their own: without this, managers could not
 * tell the username field from any other text field.
 */
@OptIn(ExperimentalComposeUiApi::class)
fun Modifier.usernameAutofill(onFill: (String) -> Unit): Modifier =
    autofill(listOf(AutofillType.Username, AutofillType.EmailAddress), onFill)

/** The password counterpart of [usernameAutofill]. */
@OptIn(ExperimentalComposeUiApi::class)
fun Modifier.passwordAutofill(onFill: (String) -> Unit): Modifier =
    autofill(listOf(AutofillType.Password), onFill)

// The Compose 1.7 autofill API is experimental; it stays behind the two functions above.
@OptIn(ExperimentalComposeUiApi::class)
private fun Modifier.autofill(types: List<AutofillType>, onFill: (String) -> Unit): Modifier = composed {
    val autofill = LocalAutofill.current
    val tree = LocalAutofillTree.current
    val latestOnFill by rememberUpdatedState(onFill)
    val node = remember { AutofillNode(autofillTypes = types, onFill = { latestOnFill(it) }) }
    DisposableEffect(tree, node) {
        tree += node
        onDispose { tree.children.remove(node.id) }
    }
    this
        .onGloballyPositioned { node.boundingBox = it.boundsInWindow() }
        .onFocusChanged { focus ->
            if (focus.isFocused) autofill?.requestAutofillForNode(node) else autofill?.cancelAutofillForNode(node)
        }
}
