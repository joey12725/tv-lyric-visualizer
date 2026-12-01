package io.github.tvlyricviz

/** The client settings as the visualizer reads them. */
data class VisualizerConfig(
    val hubUrl: String?,
    val room: String,
    val menuHideSeconds: Int,
    val showStats: Boolean,
) {
    companion object {
        fun read(config: ClientConfig): VisualizerConfig = VisualizerConfig(
            hubUrl = config.hubUrl,
            room = config.room,
            menuHideSeconds = config.menuHideSeconds,
            showStats = config.showStats,
        )
    }
}
