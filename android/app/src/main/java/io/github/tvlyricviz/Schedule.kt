package io.github.tvlyricviz

import java.util.ArrayDeque
import kotlin.math.abs

/** Reused output-release decision so the decode loop does not allocate per frame. */
class ReleasePlan {
    var kind: Int = NOW
    var renderNs: Long = 0

    companion object {
        const val NOW = 0
        const val AT = 1
        const val DROP = 2
        const val HOLD = 3
    }
}

/**
 * Section 3.5. Late by more than one frame period is dropped, unless the screen has been empty
 * for 250 ms. Due within 1 s is released at [renderNs]. Further out is held.
 * With no clock yet, or show_us == 0, the frame is shown as soon as it is decoded.
 */
fun planRelease(
    out: ReleasePlan,
    showUs: Long,
    offsetUs: Long,
    nowWallUs: Long,
    nowNano: Long,
    anchorWallUs: Long,
    anchorNano: Long,
    framePeriodUs: Long,
    sinceLastShowUs: Long,
    haveClock: Boolean,
) {
    if (showUs == 0L || !haveClock) {
        out.kind = ReleasePlan.NOW
        out.renderNs = nowNano
        return
    }
    val localShow = showUs - offsetUs
    val renderNs = anchorNano + (localShow - anchorWallUs) * 1_000L
    val earlyUs = localShow - nowWallUs
    if (earlyUs < -framePeriodUs) {
        if (sinceLastShowUs >= STARVE_US) {
            out.kind = ReleasePlan.NOW
            out.renderNs = nowNano
        } else {
            out.kind = ReleasePlan.DROP
            out.renderNs = 0
        }
        return
    }
    if (earlyUs > DUE_WINDOW_US) {
        out.kind = ReleasePlan.HOLD
        out.renderNs = renderNs
        return
    }
    out.kind = ReleasePlan.AT
    out.renderNs = renderNs
}

/** Same release policy as [planRelease], with lateness measured entirely on the monotonic clock. */
fun planReleaseNano(
    out: ReleasePlan,
    showUs: Long,
    idealRenderNs: Long?,
    nowNano: Long,
    framePeriodUs: Long,
    sinceLastShowUs: Long,
) {
    if (showUs == 0L || idealRenderNs == null) {
        out.kind = ReleasePlan.NOW
        out.renderNs = nowNano
        return
    }
    val earlyUs = (idealRenderNs - nowNano) / 1_000L
    if (earlyUs < -framePeriodUs) {
        if (sinceLastShowUs >= STARVE_US) {
            out.kind = ReleasePlan.NOW
            out.renderNs = nowNano
        } else {
            out.kind = ReleasePlan.DROP
            out.renderNs = 0L
        }
        return
    }
    if (earlyUs > DUE_WINDOW_US) {
        out.kind = ReleasePlan.HOLD
        out.renderNs = idealRenderNs
        return
    }
    out.kind = ReleasePlan.AT
    out.renderNs = idealRenderNs
}

/** True when a compressed frame should be handed to the decoder now. */
fun shouldFeed(
    showUs: Long,
    offsetUs: Long,
    nowWallUs: Long,
    aheadUs: Long,
    haveClock: Boolean,
): Boolean {
    if (!haveClock || showUs == 0L) return true
    val localShow = showUs - offsetUs
    return localShow <= nowWallUs + aheadUs
}

/** How early the local show time is (negative means late). */
fun earlyUs(showUs: Long, offsetUs: Long, nowWallUs: Long): Long {
    if (showUs == 0L) return 0
    return (showUs - offsetUs) - nowWallUs
}

/** Ten frames more than 5 s off ask for another burst of fast pings. */
class DriftWatch(private val limit: Int = 10, private val thresholdUs: Long = 5_000_000L) {
    private var streak = 0

    fun note(early: Long): Boolean {
        if (abs(early) > thresholdUs) {
            streak++
            if (streak >= limit) {
                streak = 0
                return true
            }
        } else {
            streak = 0
        }
        return false
    }
}

/** decodeAhead starts at 150 ms and follows decode-latency p90 + 60 ms, clamped to 80..400 ms. */
class DecodeAhead(private val samples: PercentileWindow = PercentileWindow(128)) {
    var us: Long = 150_000L
        private set

    fun addLatency(latencyUs: Long) {
        if (latencyUs >= 0) samples.add(latencyUs.toDouble())
    }

    fun adapt() {
        val p90 = samples.percentile(0.90) ?: return
        us = (p90 + 60_000.0).toLong().coerceIn(80_000L, 400_000L)
    }
}

/** Three codec failures inside 30 s block recreate attempts for 10 s. */
class FailureWindow(
    private val limit: Int = 3,
    private val windowMs: Long = 30_000L,
    private val retryMs: Long = 10_000L,
) {
    private val times = ArrayDeque<Long>()
    var blockedUntilMs: Long = 0L
        private set

    /** True when this failure puts the decoder into the failed state. */
    fun record(nowMs: Long): Boolean {
        times.addLast(nowMs)
        while (times.isNotEmpty() && nowMs - times.first() > windowMs) times.removeFirst()
        if (times.size >= limit) {
            blockedUntilMs = nowMs + retryMs
            return true
        }
        return false
    }

    fun allow(nowMs: Long): Boolean = nowMs >= blockedUntilMs

    fun success() {
        times.clear()
        blockedUntilMs = 0L
    }

    fun count(): Int = times.size
}

/** Screensaver fallback: idle or unreachable must hold for 20 s before switching. */
class IdleFallback(private val holdMs: Long = 20_000L) {
    private var sinceMs: Long? = null

    fun observe(bad: Boolean, nowMs: Long, holdMs: Long = this.holdMs): Boolean {
        if (!bad) {
            sinceMs = null
            return false
        }
        val start = sinceMs ?: nowMs.also { sinceMs = it }
        return nowMs - start >= holdMs
    }
}

/**
 * True when the visualizer has no music to show: the hub reports nothing playing or paused, or
 * the hub can't be reached. "starting" counts as music so a slow track start doesn't count down.
 */
fun musicStopped(playback: String, status: VizStatus): Boolean =
    status is VizStatus.Unreachable || status is VizStatus.Reconnecting ||
        (playback != "playing" && playback != "starting")

/** Last picture stays up for 2 s after the socket drops, then the black curtain is allowed. */
class PictureHold(private val holdMs: Long = 2_000L) {
    private var lostAtMs: Long? = null

    fun cover(lost: Boolean, nowMs: Long): Boolean {
        if (!lost) {
            lostAtMs = null
            return false
        }
        val start = lostAtMs ?: nowMs.also { lostAtMs = it }
        return nowMs - start >= holdMs
    }
}

data class Letterbox(val left: Int, val top: Int, val right: Int, val bottom: Int)

/** Aspect-fit rectangle inside the view. The bars stay black. */
fun letterbox(viewW: Int, viewH: Int, videoW: Int, videoH: Int): Letterbox {
    if (viewW <= 0 || viewH <= 0 || videoW <= 0 || videoH <= 0) {
        return Letterbox(0, 0, viewW.coerceAtLeast(0), viewH.coerceAtLeast(0))
    }
    val videoCross = videoW.toLong() * viewH
    val viewCross = viewW.toLong() * videoH
    return if (videoCross > viewCross) {
        val h = (viewW.toLong() * videoH / videoW).toInt().coerceAtLeast(1)
        val top = (viewH - h) / 2
        Letterbox(0, top, viewW, top + h)
    } else {
        val w = (viewH.toLong() * videoW / videoH).toInt().coerceAtLeast(1)
        val left = (viewW - w) / 2
        Letterbox(left, 0, left + w, viewH)
    }
}

/**
 * What the on-screen status becomes when a hub `state` arrives.
 * Terminal statuses stay until the session clears them on purpose.
 */
fun mergeStatus(
    current: VizStatus,
    hubPlayback: String?,
    connected: Boolean,
    shownThisEpoch: Boolean,
    hub: String,
): VizStatus {
    when (current) {
        VizStatus.UpdateNeeded,
        is VizStatus.UnknownRoom,
        is VizStatus.DecoderFailed,
        is VizStatus.Unreachable,
        VizStatus.Locating,
        -> return current
        else -> Unit
    }
    if (!connected) return current
    return when (hubPlayback) {
        "idle" -> VizStatus.Waiting(hub, "Nothing playing")
        "paused" -> VizStatus.Waiting(hub, "Paused")
        "starting" -> VizStatus.Waiting(hub, "Starting")
        "playing" -> if (shownThisEpoch) VizStatus.Playing else VizStatus.Waiting(hub, "Starting")
        else -> if (shownThisEpoch) VizStatus.Playing else current
    }
}

private const val STARVE_US = 250_000L
private const val DUE_WINDOW_US = 1_000_000L
