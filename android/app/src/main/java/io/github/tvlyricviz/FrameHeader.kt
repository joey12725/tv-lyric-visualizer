package io.github.tvlyricviz

/**
 * 24-byte (or longer) big-endian video header from tv-protocol.md section 3.3.
 * One instance is reused on the decode thread so a frame does not allocate a header object.
 */
class FrameHeader {
    var headerLen: Int = 0
    var keyframe: Boolean = false
    var discontinuity: Boolean = false
    var epoch: Int = 0
    var seq: Long = 0
    var mediaUs: Long = 0
    var showUs: Long = 0

    /** False when the packet is shorter than the header it declares, or the header is under 24 bytes. */
    fun parse(b: ByteArray, length: Int = b.size): Boolean {
        if (length < 1 || b.isEmpty()) return false
        val n = b[0].toInt() and 0xff
        if (n < MIN_LEN || length < n) return false
        val flags = b[1].toInt() and 0xff
        keyframe = flags and 0x01 != 0
        discontinuity = flags and 0x02 != 0
        epoch = ((b[2].toInt() and 0xff) shl 8) or (b[3].toInt() and 0xff)
        seq = readU32(b, 4)
        mediaUs = readI64(b, 8)
        showUs = readI64(b, 16)
        headerLen = n
        return true
    }

    companion object {
        const val MIN_LEN = 24

        fun readU32(b: ByteArray, o: Int): Long =
            ((b[o].toLong() and 0xff) shl 24) or
                ((b[o + 1].toLong() and 0xff) shl 16) or
                ((b[o + 2].toLong() and 0xff) shl 8) or
                (b[o + 3].toLong() and 0xff)

        fun readI64(b: ByteArray, o: Int): Long {
            var v = 0L
            for (i in 0 until 8) v = (v shl 8) or (b[o + i].toLong() and 0xff)
            return v
        }
    }
}
