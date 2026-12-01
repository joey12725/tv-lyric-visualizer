package io.github.tvlyricviz

/**
 * What to do with a config or a frame, in socket order.
 *
 * A protocol-3 config with a new epoch, on a live decoder, does not reset: frames of the
 * epoch already running stay acceptable, and the new epoch is accepted from its first keyframe.
 * The session switches the decoder only when that epoch reaches the head of the jitter buffer.
 * A v2 config, a reconnect, or a dead decoder still resets, which is what a hub that never
 * switches mid-session already caused.
 */
class EpochConfig(
    val epoch: Int,
    val codec: String,
    val mime: String,
    val width: Int,
    val height: Int,
    val fps: Int,
    val protocol: Int,
    val csd0: ByteArray? = null,
    val csd1: ByteArray? = null,
) {
    val epochLow: Int get() = epoch and 0xffff
}

enum class ConfigEffect { RESET, IGNORE, SEAMLESS }

enum class HeadAction { FEED, SWITCH, DROP }

class FrameDecision(
    val result: IngressResult,
    val epoch: Int,
    val clearSchedule: Boolean,
)

class StreamSwitch {
    private var active: EpochConfig? = null
    private var pending: EpochConfig? = null
    private var activeIn = Ingress()
    private var pendingIn = Ingress()
    private val configs = LinkedHashMap<Int, EpochConfig>()

    fun configFor(epoch: Int): EpochConfig? = configs[epoch]

    /**
     * [clientProtocol] is the protocol this session's hello was accepted at. A hub that accepted
     * protocol 3 can switch epochs mid-session even when a config object still says an older number.
     * A session that had to fall back to protocol 2 keeps the old reset-on-config behaviour.
     */
    fun onConfig(config: EpochConfig, decoderAlive: Boolean, reconnect: Boolean, clientProtocol: Int = 0): ConfigEffect {
        configs[config.epoch] = config
        while (configs.size > 6) {
            val eldest = configs.keys.first()
            if (eldest == active?.epoch || eldest == pending?.epoch || eldest == config.epoch) break
            configs.remove(eldest)
        }
        val current = active
        if (current != null && config.epoch == current.epoch && decoderAlive) return ConfigEffect.IGNORE
        val speak = maxOf(config.protocol, clientProtocol)
        val seamless = current != null &&
            decoderAlive &&
            !reconnect &&
            speak >= 3 &&
            config.epoch != current.epoch
        if (seamless) {
            pending = config
            pendingIn = Ingress()
            pendingIn.onConfig(config.epochLow)
            return ConfigEffect.SEAMLESS
        }
        active = config
        pending = null
        pendingIn = Ingress()
        activeIn.onConfig(config.epochLow)
        return ConfigEffect.RESET
    }

    fun onFrame(epochLow: Int, seq: Long, keyframe: Boolean, discontinuity: Boolean): FrameDecision {
        val pend = pending
        val act = active
        if (pend != null && epochLow == pend.epochLow && (act == null || epochLow != act.epochLow)) {
            val result = pendingIn.take(epochLow, seq, keyframe, discontinuity)
            val epoch = if (result == IngressResult.ACCEPT) pend.epoch else -1
            // A keyframe discontinuity is a seek or a restart: flush frames still scheduled.
            return FrameDecision(result, epoch, discontinuity && keyframe)
        }
        if (act != null && epochLow == act.epochLow) {
            val result = activeIn.take(epochLow, seq, keyframe, discontinuity)
            val epoch = if (result == IngressResult.ACCEPT) act.epoch else -1
            return FrameDecision(result, epoch, discontinuity)
        }
        return FrameDecision(IngressResult.DROP_EPOCH, -1, discontinuity && act == null)
    }

    /** The decoder is now on [epoch] (it was the pending one). Later frames of the old epoch are refused. */
    fun onSwitched(epoch: Int) {
        if (pending?.epoch != epoch) return
        active = pending
        activeIn = pendingIn
        pending = null
        pendingIn = Ingress()
    }

    fun headAction(headEpoch: Int, runningEpoch: Int): HeadAction {
        if (headEpoch < 0) return HeadAction.DROP
        if (runningEpoch < 0 || headEpoch == runningEpoch) return HeadAction.FEED
        if (pending?.epoch == headEpoch) return HeadAction.SWITCH
        return HeadAction.DROP
    }

    fun requireKey() {
        activeIn.requireKey()
        pendingIn.requireKey()
    }
}
