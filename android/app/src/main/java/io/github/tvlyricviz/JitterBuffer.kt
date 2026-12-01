package io.github.tvlyricviz

/** One compressed frame. Slots are reused; the payload ByteArray is the only per-frame allocation. */
class FrameSlot {
    var seq: Long = 0
    var mediaUs: Long = 0
    var showUs: Long = 0
    var keyframe: Boolean = false
    var discontinuity: Boolean = false
    /** Full config epoch this frame belongs to. -1 until the frame is accepted. */
    var epoch: Int = -1
    var bytes: ByteArray? = null
    var offset: Int = 0
    var length: Int = 0

    fun clear() {
        bytes = null
        length = 0
        keyframe = false
        discontinuity = false
        epoch = -1
    }
}

/**
 * Bounded compressed-frame queue: 90 frames or about 1.5 s, whichever comes first.
 * Overflow drops everything and waits for the next keyframe.
 */
class JitterBuffer(
    capacity: Int = 90,
    private val maxSpanUs: Long = 1_500_000L,
) {
    private val slots = Array(capacity) { FrameSlot() }
    private var start = 0
    private var count = 0
    var waitKey: Boolean = false

    fun count(): Int = count

    fun freeSlot(): FrameSlot? {
        if (waitKey || count == slots.size) return null
        return slots[(start + count) % slots.size]
    }

    /**
     * Call after filling [freeSlot]. False means the new frame blew the span limit:
     * the buffer was cleared and [waitKey] is set.
     */
    fun commit(): Boolean {
        count++
        if (spanUs() > maxSpanUs) {
            clear()
            waitKey = true
            return false
        }
        return true
    }

    fun peek(): FrameSlot? = if (count == 0) null else slots[start]

    fun pop() {
        if (count == 0) return
        slots[start].clear()
        start = (start + 1) % slots.size
        count--
    }

    fun clear() {
        for (s in slots) s.clear()
        start = 0
        count = 0
    }

    fun armWaitKey() {
        clear()
        waitKey = true
    }

    fun spanUs(): Long {
        if (count < 2) return 0
        var first = 0L
        var last = 0L
        var any = false
        for (i in 0 until count) {
            val show = slots[(start + i) % slots.size].showUs
            if (show == 0L) continue
            if (!any) {
                first = show
                any = true
            }
            last = show
        }
        if (!any || last < first) return 0
        return last - first
    }
}
