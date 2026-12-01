package io.github.tvlyricviz

sealed class VizStatus {
    data object Locating : VizStatus()
    data class Connecting(val hub: String) : VizStatus()
    data class Waiting(val hub: String, val detail: String) : VizStatus()
    data object Playing : VizStatus()
    data class Reconnecting(val reason: String) : VizStatus()
    data class Unreachable(val detail: String) : VizStatus()
    data object UpdateNeeded : VizStatus()
    data class UnknownRoom(val room: String) : VizStatus()
    data class DecoderFailed(val detail: String) : VizStatus()
}

/** Quiet corner line. Null while the picture should be left alone. */
fun statusCaption(status: VizStatus): String? = when (status) {
    VizStatus.Locating -> "Looking for the visualizer…"
    is VizStatus.Connecting -> "Connecting…"
    is VizStatus.Waiting -> when (status.detail) {
        "Nothing playing" -> "Nothing playing"
        "Starting" -> "Starting…"
        "Paused" -> "Paused"
        else -> status.detail.ifBlank { null }
    }
    VizStatus.Playing -> null
    is VizStatus.Reconnecting -> "Reconnecting…"
    is VizStatus.Unreachable -> "Can't reach the visualizer — retrying"
    VizStatus.UpdateNeeded -> "Update the TV app"
    is VizStatus.UnknownRoom -> "This room (${status.room}) isn't set up for the visualizer"
    is VizStatus.DecoderFailed -> "Can't play this stream on this TV"
}

data class VizValues(
    val preset: String? = null,
    val overlay: String? = null,
    val colors: List<String> = emptyList(),
    val brightness: Double? = null,
    val lyricOffsetMs: Int? = null,
    val showing: Boolean? = null,
    val source: String? = null,
)

/** What this room is following, from `state.listening`. */
data class ListeningNow(
    val playerId: String?,
    val name: String,
    val why: String,
    val playing: Boolean,
)

data class VizSource(
    val id: String,
    val name: String,
    val room: Boolean = false,
    val playing: Boolean = false,
)

data class VizPreset(val id: String, val name: String, val flash: String)
data class VizOverlay(val id: String, val name: String)

data class VizOptions(
    val presets: List<VizPreset> = emptyList(),
    val overlays: List<VizOverlay> = emptyList(),
    val swatches: List<List<String>> = emptyList(),
    val brightnessMin: Double = 0.0,
    val brightnessMax: Double = 1.0,
    val brightnessStep: Double = 0.05,
    val lyricMin: Int = -2_000,
    val lyricMax: Int = 2_000,
    val lyricStep: Int = 50,
    val sources: List<VizSource> = emptyList(),
)

data class StreamStats(
    val width: Int = 0,
    val height: Int = 0,
    val codec: String = "",
    val fps: Int = 0,
    val received: Long = 0,
    val decoded: Long = 0,
    val shown: Long = 0,
    val droppedLate: Long = 0,
    val lateP50: Int = 0,
    val lateP95: Int = 0,
    val decodeP50: Int = 0,
    val decodeP95: Int = 0,
    val offsetUs: Long = 0,
    val rttUs: Long = 0,
    val decoder: String = "",
    val queue: Int = 0,
    val seqGapDrops: Long = 0,
    val resets: Int = 0,
    val decoderOpts: String = "",
)

const val LISTENING_HOLD_MS = 5_000L

/** True when a new `state.listening` should flash "Listening to …". */
fun listeningChanged(prev: ListeningNow?, next: ListeningNow?): Boolean {
    if (next == null) return false
    if (prev == null) return true
    return prev.playerId != next.playerId || prev.name != next.name || prev.why != next.why
}

fun listeningAnnouncement(listening: ListeningNow?, ageMs: Long): Boolean =
    listening != null &&
        ageMs in 0 until LISTENING_HOLD_MS &&
        listening.name.isNotBlank() &&
        listening.why != "none"

/** Idle line. `why=none` is the whole house; `why=chosen` names the player the menu picked. */
fun idleListeningCaption(listening: ListeningNow?): String? {
    if (listening == null) return null
    return when (listening.why) {
        "none" -> "Nothing playing in the house"
        "chosen" -> if (listening.name.isBlank()) "Nothing playing" else "Nothing playing on ${listening.name}"
        else -> null
    }
}

/**
 * Corner line. A listening change wins for 5 s while the picture is up. Connection failures
 * keep their own text. Idle replaces the plain "Nothing playing" with the reason.
 */
fun cornerCaption(status: VizStatus, listening: ListeningNow?, listeningAgeMs: Long): String? {
    if (status !is VizStatus.Waiting && status != VizStatus.Playing) return statusCaption(status)
    if (listeningAnnouncement(listening, listeningAgeMs)) return "Listening to ${listening!!.name}"
    if (status is VizStatus.Waiting && status.detail == "Nothing playing") {
        return idleListeningCaption(listening) ?: "Nothing playing"
    }
    return statusCaption(status)
}

/** Auto, then this room's players, then everyone else. Order inside each group is kept. */
fun orderedSources(sources: List<VizSource>): List<VizSource> {
    val auto = ArrayList<VizSource>()
    val room = ArrayList<VizSource>()
    val rest = ArrayList<VizSource>()
    for (source in sources) {
        when {
            source.id == "auto" -> auto.add(source)
            source.room -> room.add(source)
            else -> rest.add(source)
        }
    }
    return auto + room + rest
}

fun cycleSource(sources: List<VizSource>, currentId: String?, direction: Int): VizSource? {
    val list = orderedSources(sources)
    if (list.isEmpty() || direction == 0) return null
    val found = list.indexOfFirst { it.id == currentId }
    val index = if (found >= 0) found else if (direction > 0) -1 else 0
    return list[floorMod(index + direction, list.size)]
}

fun sourceMarkedName(source: VizSource): String = if (source.playing) "● ${source.name}" else source.name

private fun floorMod(value: Int, size: Int): Int = ((value % size) + size) % size

data class SetResult(val id: Int, val ok: Boolean, val error: String?, val localOnly: Boolean)

data class DisplayModeFact(val width: Int, val height: Int, val refreshHz: Float)

data class DisplayFacts(
    val width: Int,
    val height: Int,
    val refreshHz: Float,
    val modes: List<DisplayModeFact>,
)
