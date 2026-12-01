package io.github.tvlyricviz

/** One frame that was released to the screen, or that the device reported as rendered. */
data class DisplayedFrame(
    val epoch: Int,
    val mediaUs: Long,
    val showUs: Long,
    val atUs: Long,
    val source: String,
    val width: Int,
    val height: Int,
    val codec: String,
)

/**
 * The frame a proof reply should describe. When the device has reported a frame as rendered,
 * that report is used; otherwise the last frame released for rendering.
 */
fun chooseDisplayed(rendered: DisplayedFrame?, released: DisplayedFrame?): DisplayedFrame? = rendered ?: released
