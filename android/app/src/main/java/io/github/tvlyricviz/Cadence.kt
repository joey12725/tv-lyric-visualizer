package io.github.tvlyricviz

import kotlin.math.roundToInt

data class CadenceSnapshot(
    val vsyncPeriodNs: Long,
    val perFrame: Int,
    val n: Long,
    val even: Long,
    val short: Long,
    val long: Long,
    val hitch: Long,
    val totalN: Long,
    val totalUneven: Long,
)

/** Classifies actual presentation intervals in display-vsync units. */
class Cadence {
    private var lastNano = 0L
    private var lastEpoch = -1
    private var lastGeneration = -1
    private var periodNs = 0L
    private var expected = 0
    private var periodEven = 0L
    private var periodShort = 0L
    private var periodLong = 0L
    private var periodHitch = 0L
    private var totalN = 0L
    private var totalUneven = 0L

    @Synchronized
    fun note(systemNano: Long, epoch: Int, generation: Int, contentPeriodNs: Long, vsyncPeriodNs: Long) {
        if (systemNano <= 0L || contentPeriodNs <= 0L || vsyncPeriodNs <= 0L) return
        periodNs = vsyncPeriodNs
        expected = (contentPeriodNs.toDouble() / vsyncPeriodNs).roundToInt().coerceAtLeast(1)
        val interval = systemNano - lastNano
        val comparable = lastNano != 0L && epoch == lastEpoch && generation == lastGeneration &&
            interval in 1..MAX_GAP_NS
        lastNano = systemNano
        lastEpoch = epoch
        lastGeneration = generation
        if (!comparable) return

        val actual = (interval.toDouble() / vsyncPeriodNs).roundToInt().coerceAtLeast(1)
        when {
            actual < expected -> periodShort++
            actual == expected -> periodEven++
            actual == expected + 1 -> periodLong++
            else -> periodHitch++
        }
        totalN++
        if (actual != expected) totalUneven++
    }

    @Synchronized
    fun snapshotAndResetPeriod(): CadenceSnapshot {
        val n = periodEven + periodShort + periodLong + periodHitch
        val result = CadenceSnapshot(
            vsyncPeriodNs = periodNs,
            perFrame = expected,
            n = n,
            even = periodEven,
            short = periodShort,
            long = periodLong,
            hitch = periodHitch,
            totalN = totalN,
            totalUneven = totalUneven,
        )
        periodEven = 0L
        periodShort = 0L
        periodLong = 0L
        periodHitch = 0L
        return result
    }

    companion object {
        private const val MAX_GAP_NS = 500_000_000L
    }
}
