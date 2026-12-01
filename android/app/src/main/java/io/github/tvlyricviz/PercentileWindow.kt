package io.github.tvlyricviz

import java.util.Arrays

/** Fixed ring of samples. Sorting happens on the snapshot, which the session takes every few seconds. */
class PercentileWindow(private val cap: Int = 256) {
    private val values = DoubleArray(cap)
    private var count = 0
    private var pos = 0

    @Synchronized
    fun add(v: Double) {
        values[pos] = v
        pos = (pos + 1) % cap
        if (count < cap) count++
    }

    @Synchronized
    fun percentile(q: Double): Double? {
        val copy = copyValues() ?: return null
        Arrays.sort(copy)
        val idx = ((count - 1) * q).toInt().coerceIn(0, count - 1)
        return copy[idx]
    }

    /** Percentile of absolute distance from this window's median. */
    @Synchronized
    fun absoluteDeviationPercentile(q: Double): Double? {
        val copy = copyValues() ?: return null
        Arrays.sort(copy)
        val median = copy[((copy.size - 1) * 0.5).toInt()]
        for (i in copy.indices) copy[i] = kotlin.math.abs(copy[i] - median)
        Arrays.sort(copy)
        return copy[((copy.size - 1) * q).toInt().coerceIn(0, copy.lastIndex)]
    }

    @Synchronized
    fun clear() {
        count = 0
        pos = 0
    }

    private fun copyValues(): DoubleArray? {
        if (count == 0) return null
        val copy = DoubleArray(count)
        if (count < cap) {
            values.copyInto(copy, 0, 0, count)
        } else {
            val tail = cap - pos
            values.copyInto(copy, 0, pos, cap)
            values.copyInto(copy, tail, 0, pos)
        }
        return copy
    }
}
