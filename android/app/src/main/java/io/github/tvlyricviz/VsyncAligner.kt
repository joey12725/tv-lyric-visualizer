package io.github.tvlyricviz

import android.os.Handler
import android.os.Looper
import android.view.Choreographer
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.math.abs
import kotlin.math.roundToLong

/** Aligns decoder releases to the display's sampled vsync phase. */
class VsyncAligner(private val refreshRate: () -> Float) {
    private val running = AtomicBoolean(false)
    private val main = Handler(Looper.getMainLooper())
    @Volatile private var lastVsyncNs = 0L
    @Volatile private var periodNs = DEFAULT_PERIOD_NS
    private var choreographer: Choreographer? = null

    private val callback = object : Choreographer.FrameCallback {
        override fun doFrame(frameTimeNanos: Long) {
            if (!running.get()) return
            val previous = lastVsyncNs
            if (previous != 0L) refinePeriod(frameTimeNanos - previous)
            lastVsyncNs = frameTimeNanos
            choreographer?.postFrameCallback(this)
        }
    }

    fun start() {
        if (!running.compareAndSet(false, true)) return
        main.post {
            if (!running.get()) return@post
            updateRefreshRate(refreshRate())
            choreographer = Choreographer.getInstance().also { it.postFrameCallback(callback) }
        }
    }

    fun stop() {
        if (!running.compareAndSet(true, false)) return
        main.post {
            choreographer?.removeFrameCallback(callback)
            choreographer = null
            lastVsyncNs = 0L
        }
    }

    fun updateRefreshRate(hz: Float) {
        if (hz > 1f && hz.isFinite()) periodNs = (1_000_000_000.0 / hz).roundToLong()
    }

    fun align(targetNs: Long): Long = snapToVsync(targetNs, lastVsyncNs, periodNs)

    fun periodNs(): Long = periodNs

    private fun refinePeriod(deltaNs: Long) {
        if (deltaNs <= 0L) return
        val current = periodNs.coerceAtLeast(1L)
        val multiples = (deltaNs.toDouble() / current).roundToLong().coerceAtLeast(1L)
        val observed = deltaNs / multiples
        if (abs(observed - current) > current / 4L) return
        periodNs = (current * 7L + observed) / 8L
    }

    companion object {
        private const val DEFAULT_PERIOD_NS = 16_666_667L
    }
}

/** ExoPlayer-style release adjustment: target the nearest vsync and wake 80% of a period early. */
fun snapToVsync(targetNs: Long, lastVsyncNs: Long, periodNs: Long): Long {
    if (lastVsyncNs == 0L || periodNs <= 0L) return targetNs
    val count = ((targetNs - lastVsyncNs).toDouble() / periodNs).roundToLong()
    val nearest = lastVsyncNs + count * periodNs
    return nearest - periodNs * 80L / 100L
}
