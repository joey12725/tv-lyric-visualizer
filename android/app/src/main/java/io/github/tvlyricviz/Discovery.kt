package io.github.tvlyricviz

/** Protocol the hello message speaks. The hub's min_protocol must be at or below this. */
const val CLIENT_PROTOCOL = 4

/** Hub closed 4002: speak the next lower protocol, and stay on 1. */
fun refusedHelloProtocol(current: Int): Int = if (current > 1) current - 1 else 1

/** Hub closed 4001: do not repeat this hello. Step down, then try the newest again. */
fun retryHelloProtocol(current: Int): Int = if (current > 1) current - 1 else CLIENT_PROTOCOL

/** Last resort: the host machine as seen from the Android emulator. Real TVs use the setup screen or the opener. */
const val FALLBACK_HUB = "http://10.0.2.2:8787"

enum class ClosePlan { RECONNECT, LEAVE, UPDATE, UNKNOWN_ROOM, BAD_HELLO }

fun acceptsHub(service: String?, minProtocol: Int?): Boolean {
    if (service != "tv-visualizer") return false
    return (minProtocol ?: 1) <= CLIENT_PROTOCOL
}

/**
 * Section 1 order, with the last hub that answered tried first.
 * Home Assistant contributes its state when that is an http(s) URL, otherwise the url attribute.
 */
fun hubCandidates(
    remembered: String?,
    openHub: String?,
    configHub: String?,
    haState: String?,
    haUrl: String?,
): List<String> {
    val ha = httpUrl(haState) ?: httpUrl(haUrl)
    // tv-protocol.md section 1: the hub named by HA's open command wins; then the last hub that worked.
    val raw = listOf(openHub, remembered, configHub, ha, FALLBACK_HUB)
    val out = ArrayList<String>(raw.size)
    for (item in raw) {
        val url = httpUrl(item) ?: continue
        if (url !in out) out.add(url)
    }
    return out
}

/**
 * The candidates the TV knows without asking anyone (open command, last hub that worked, config),
 * in [hubCandidates] order. These are probed before Home Assistant is read, because a busy Home
 * Assistant can take seconds to answer and the remembered hub is nearly always right.
 */
fun knownHubCandidates(remembered: String?, openHub: String?, configHub: String?): List<String> =
    listOf(openHub, remembered, configHub).mapNotNull { httpUrl(it) }.distinct()

/**
 * Hub extra on the exported opener. Only `http://` to loopback, a private LAN address, or a
 * Tailscale CGNAT address (`100.64.0.0/10`), with an explicit port. Anything else is ignored
 * so a crafted intent cannot point the TV at an arbitrary host.
 */
fun acceptedHubExtra(raw: String?): String? {
    val text = raw?.trim() ?: return null
    val uri = try {
        java.net.URI(text)
    } catch (_: Exception) {
        return null
    }
    if (!uri.scheme.equals("http", ignoreCase = true)) return null
    if (uri.rawUserInfo != null) return null
    val host = uri.host ?: return null
    if (uri.port !in 1..65535) return null
    val path = uri.rawPath
    if (!path.isNullOrEmpty() && path != "/") return null
    if (!uri.rawQuery.isNullOrEmpty() || uri.rawFragment != null) return null
    val bare = host.removePrefix("[").removeSuffix("]")
    if (!isHubHost(bare)) return null
    return if (bare.contains(':')) "http://[$bare]:${uri.port}" else "http://$bare:${uri.port}"
}

/** Loopback, RFC1918, or Tailscale's 100.64.0.0/10 block. Hostnames other than localhost are refused. */
fun isHubHost(host: String): Boolean {
    val bare = host.removePrefix("[").removeSuffix("]")
    if (bare.equals("localhost", ignoreCase = true) || bare == "::1") return true
    val match = IPV4.matchEntire(bare) ?: return false
    val parts = match.groupValues.drop(1).map { it.toInt() }
    if (parts.any { it > 255 }) return false
    val a = parts[0]
    val b = parts[1]
    if (a == 127) return true
    if (a == 10) return true
    if (a == 192 && b == 168) return true
    if (a == 172 && b in 16..31) return true
    if (a == 100 && b in 64..127) return true
    return false
}

private val IPV4 = Regex("""^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$""")

fun httpUrl(raw: String?): String? {
    val t = raw?.trim()?.trimEnd('/') ?: return null
    if (t.startsWith("http://") || t.startsWith("https://")) return t
    return null
}

fun infoUrl(base: String): String = httpUrl(base).orEmpty() + "/tv/info"

fun streamUrl(base: String, room: String, protocol: Int): String {
    val b = base.trim().trimEnd('/')
    val ws = when {
        b.startsWith("https://") -> "wss://" + b.removePrefix("https://")
        b.startsWith("http://") -> "ws://" + b.removePrefix("http://")
        b.startsWith("wss://") || b.startsWith("ws://") -> b
        else -> "ws://$b"
    }
    val roomEnc = java.net.URLEncoder.encode(room, Charsets.UTF_8.name())
    return "$ws/tv/stream?room=$roomEnc&v=$protocol"
}

/** 0.5, 1, 2, 4, then 5 seconds, plus up to 25% jitter. [failureIndex] is 0 for the first failure. */
fun backoffMs(failureIndex: Int, jitter: Double): Long {
    val base = when {
        failureIndex <= 0 -> 500L
        failureIndex == 1 -> 1_000L
        failureIndex == 2 -> 2_000L
        failureIndex == 3 -> 4_000L
        else -> 5_000L
    }
    val j = jitter.coerceIn(0.0, 1.0)
    return base + (base * 0.25 * j).toLong()
}

fun planClose(code: Int): ClosePlan = when (code) {
    4010 -> ClosePlan.LEAVE
    4002 -> ClosePlan.UPDATE
    4004 -> ClosePlan.UNKNOWN_ROOM
    4001 -> ClosePlan.BAD_HELLO
    else -> ClosePlan.RECONNECT
}

fun planStop(reason: String?): ClosePlan = if (reason == "off") ClosePlan.LEAVE else ClosePlan.RECONNECT

/** Eight pings 100 ms apart, then one every 2 s. Times are milliseconds. */
class PingSchedule {
    var fastLeft: Int = 0
        private set
    var nextAtMs: Long = 0L
        private set

    fun start(nowMs: Long) {
        fastLeft = 8
        nextAtMs = nowMs
    }

    fun resync(nowMs: Long) = start(nowMs)

    fun due(nowMs: Long): Boolean = nowMs >= nextAtMs

    fun markSent(nowMs: Long) {
        if (fastLeft > 1) {
            fastLeft--
            nextAtMs = nowMs + 100
        } else {
            fastLeft = 0
            nextAtMs = nowMs + 2_000
        }
    }
}
