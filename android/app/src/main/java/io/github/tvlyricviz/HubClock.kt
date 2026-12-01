package io.github.tvlyricviz

import java.util.ArrayDeque
import kotlin.math.abs
import kotlin.math.roundToLong

/**
 * Smooth mapping between the hub's Unix-microsecond clock and [System.nanoTime].
 *
 * Each sample estimates `k = hub_us - nano_us` from the midpoint of the ping exchange. The
 * minimum-RTT sample in the last 16 is the target, while the value used for scheduling slews
 * toward it. This keeps a better ping from moving every queued frame by several milliseconds.
 */
class HubClock {
    data class Sample(val rttUs: Long, val kUs: Long)

    private val samples = ArrayDeque<Sample>(WINDOW)
    private var targetKUs: Long? = null
    private var usedKUs: Double? = null
    private var lastAdvanceNano = 0L
    private var steps = 0

    /** Adds a pong using monotonic local send/receive times. Negative-RTT samples are rejected. */
    @Synchronized
    fun add(t1Us: Long, t2Us: Long, sendNano: Long, receiveNano: Long): Sample? {
        val localRoundTripUs = (receiveNano - sendNano) / 1_000L
        val rttUs = localRoundTripUs - (t2Us - t1Us)
        if (receiveNano < sendNano || rttUs < 0L) return null
        val hubMidUs = t1Us + (t2Us - t1Us) / 2L
        val localMidNano = sendNano + (receiveNano - sendNano) / 2L
        val sample = Sample(rttUs, hubMidUs - localMidNano / 1_000L)
        if (samples.size == WINDOW) samples.removeFirst()
        samples.addLast(sample)
        targetKUs = selectBest()?.kUs
        advance(receiveNano)
        return sample
    }

    /** Converts a hub wall-clock timestamp to the local monotonic clock. */
    @Synchronized
    fun hubToNano(hubUs: Long, nowNano: Long): Long? {
        advance(nowNano)
        val used = usedKUs ?: return null
        return ((hubUs - used) * 1_000.0).roundToLong()
    }

    @Synchronized
    fun stepCount(): Int = steps

    /** Current target minus used mapping, in microseconds. */
    @Synchronized
    fun slewUs(): Long {
        val target = targetKUs ?: return 0L
        val used = usedKUs ?: return 0L
        return (target - used).roundToLong()
    }

    @Synchronized
    fun clear() {
        samples.clear()
        targetKUs = null
        usedKUs = null
        lastAdvanceNano = 0L
        steps = 0
    }

    private fun selectBest(): Sample? {
        var good: Sample? = null
        var any: Sample? = null
        for (sample in samples) {
            if (any == null || sample.rttUs < any.rttUs) any = sample
            if (sample.rttUs <= RTT_LIMIT_US && (good == null || sample.rttUs < good.rttUs)) good = sample
        }
        return good ?: any
    }

    private fun advance(nowNano: Long) {
        val target = targetKUs ?: return
        val used = usedKUs
        if (used == null) {
            usedKUs = target.toDouble()
            lastAdvanceNano = nowNano
            return
        }
        val delta = target - used
        if (abs(delta) > SNAP_US) {
            usedKUs = target.toDouble()
            lastAdvanceNano = nowNano
            steps++
            return
        }
        if (nowNano <= lastAdvanceNano) return
        if (delta == 0.0) {
            lastAdvanceNano = nowNano
            return
        }
        val maxMoveUs = (nowNano - lastAdvanceNano).toDouble() * SLEW_FRACTION / 1_000.0
        usedKUs = used + delta.coerceIn(-maxMoveUs, maxMoveUs)
        lastAdvanceNano = nowNano
    }

    companion object {
        const val WINDOW = 16
        const val RTT_LIMIT_US = 200_000L
        const val SNAP_US = 40_000L
        private const val SLEW_FRACTION = 0.005
    }
}
