package io.github.tvlyricviz

import java.util.ArrayDeque

/**
 * Hub clock offset from the ping/pong in tv-protocol.md section 3.4.
 * Keeps 16 samples and uses the offset of the smallest RTT. Samples over 200 ms are ignored
 * while any better sample is in the window. The winning sample's wall-clock and nanoTime are
 * the scheduling anchor, so a later step of the wall clock does not move render times.
 */
class ClockSync {
    data class Sample(val rttUs: Long, val offsetUs: Long, val wallUs: Long, val nano: Long)

    private val samples = ArrayDeque<Sample>(16)
    private var bestCache: Sample? = null

    @Synchronized
    fun size(): Int = samples.size

    /** Returns null when RTT is negative (a stepped clock); that sample is not stored. */
    @Synchronized
    fun add(t0: Long, t1: Long, t2: Long, t3: Long, nano: Long): Sample? {
        val rtt = (t3 - t0) - (t2 - t1)
        if (rtt < 0) return null
        val offset = ((t1 - t0) + (t2 - t3)) / 2
        val sample = Sample(rtt, offset, t3, nano)
        if (samples.size == WINDOW) samples.removeFirst()
        samples.addLast(sample)
        recompute()
        return sample
    }

    @Synchronized
    fun best(): Sample? = bestCache

    /** render_ns for a hub [showUs], from the best sample's anchor. Null until one sample exists. */
    @Synchronized
    fun renderNs(showUs: Long): Long? {
        val b = bestCache ?: return null
        val localShow = showUs - b.offsetUs
        return b.nano + (localShow - b.wallUs) * 1_000L
    }

    @Synchronized
    fun clear() {
        samples.clear()
        bestCache = null
    }

    private fun recompute() {
        var good: Sample? = null
        var any: Sample? = null
        for (s in samples) {
            if (any == null || s.rttUs < any.rttUs) any = s
            if (s.rttUs <= RTT_LIMIT_US && (good == null || s.rttUs < good.rttUs)) good = s
        }
        bestCache = good ?: any
    }

    companion object {
        const val WINDOW = 16
        const val RTT_LIMIT_US = 200_000L
    }
}
