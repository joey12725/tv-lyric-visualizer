package io.github.tvlyricviz

enum class IngressResult { ACCEPT, DROP_EPOCH, DROP_UNTIL_KEY, DROP_GAP }

/**
 * Epoch, sequence-gap and "wait for a keyframe" rules from sections 3.2 and 3.3.
 * A discontinuity resets the expected sequence so the frame itself is not treated as a gap.
 */
class Ingress {
    var epoch: Int = -1
        private set
    var waitKey: Boolean = true
        private set
    private var nextSeq: Long = -1

    fun onConfig(newEpoch: Int) {
        epoch = newEpoch and 0xffff
        nextSeq = -1
        waitKey = true
    }

    fun requireKey() {
        waitKey = true
    }

    fun take(headerEpoch: Int, seq: Long, keyframe: Boolean, discontinuity: Boolean): IngressResult {
        if (epoch < 0 || headerEpoch != epoch) return IngressResult.DROP_EPOCH
        if (discontinuity) nextSeq = seq
        if (nextSeq >= 0 && seq != nextSeq) {
            waitKey = true
            if (!keyframe) return IngressResult.DROP_GAP
        }
        if (waitKey && !keyframe) return IngressResult.DROP_UNTIL_KEY
        waitKey = false
        nextSeq = (seq + 1) and 0xffff_ffffL
        return IngressResult.ACCEPT
    }
}
