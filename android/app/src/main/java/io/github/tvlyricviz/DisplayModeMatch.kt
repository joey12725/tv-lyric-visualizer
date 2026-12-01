package io.github.tvlyricviz

import kotlin.math.abs
import kotlin.math.roundToInt

data class DisplayModeChoice(val id: Int, val width: Int, val height: Int, val refreshHz: Float)

data class DisplayModeState(
    val width: Int = 0,
    val height: Int = 0,
    val refreshHz: Float = 0f,
    val switched: Boolean = false,
)

/** Picks an exact content-rate multiple without changing the display's physical dimensions. */
fun chooseDisplayMode(
    current: DisplayModeChoice,
    supported: List<DisplayModeChoice>,
    contentFps: Float,
): DisplayModeChoice {
    if (contentFps <= 0f || exactMultiple(current.refreshHz, contentFps)) return current
    return supported
        .asSequence()
        .filter { it.width == current.width && it.height == current.height }
        .filter { it.refreshHz <= 60f + 0.001f && exactMultiple(it.refreshHz, contentFps) }
        .maxByOrNull { it.refreshHz }
        ?: current
}

private fun exactMultiple(refreshHz: Float, contentFps: Float): Boolean {
    if (refreshHz <= 0f || contentFps <= 0f) return false
    val multiple = (refreshHz / contentFps).roundToInt()
    if (multiple < 1) return false
    val exact = contentFps * multiple
    return abs(refreshHz - exact) / exact <= 0.0005f
}
