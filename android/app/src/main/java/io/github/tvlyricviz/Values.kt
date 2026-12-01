package io.github.tvlyricviz

import kotlin.math.roundToInt

data class PaletteChoice(val name: String, val colors: List<String>)

/** Client-side palettes. Names are short on purpose; the dots carry the colour. */
val BUILT_IN_PALETTES = listOf(
    PaletteChoice("Firefly", listOf("#ffd27a", "#f7f3ec", "#c47b4a", "#1b1308")),
    PaletteChoice("Tidepool", listOf("#073b4c", "#118ab2", "#06d6a0", "#ffd166")),
    PaletteChoice("Violet hour", listOf("#240046", "#7b2cbf", "#e0aaff", "#c77dff")),
    PaletteChoice("Citrus", listOf("#ff7b00", "#ffd000", "#80b918", "#143601")),
    PaletteChoice("Ink wash", listOf("#0d1b2a", "#1b263b", "#778da9", "#e0e1dd")),
)

/**
 * "Preset's own colours", then hub swatches (named after a built-in when the colours match),
 * then built-ins that are not already in the list.
 */
fun paletteChoices(swatches: List<List<String>>, builtIn: List<PaletteChoice> = BUILT_IN_PALETTES): List<PaletteChoice> {
    val out = ArrayList<PaletteChoice>(1 + swatches.size + builtIn.size)
    out.add(PaletteChoice("Preset's own colours", emptyList()))
    swatches.forEachIndexed { index, colors ->
        val named = builtIn.firstOrNull { sameColors(it.colors, colors) }
        out.add(PaletteChoice(named?.name ?: "Swatch ${index + 1}", colors))
    }
    for (b in builtIn) {
        if (out.none { sameColors(it.colors, b.colors) }) out.add(b)
    }
    return out
}

/** Same palette, allowing a few steps per channel: HA stores light colours as hue/saturation. */
fun sameColors(a: List<String>, b: List<String>): Boolean {
    if (a.size != b.size) return false
    for (i in a.indices) {
        if (a[i].equals(b[i], ignoreCase = true)) continue
        val x = rgbOf(a[i]) ?: return false
        val y = rgbOf(b[i]) ?: return false
        for (c in 0..2) if (kotlin.math.abs(x[c] - y[c]) > 6) return false
    }
    return true
}

/**
 * The option string HA will accept: the entity's own option equal to the id, else equal to the
 * display name (case-insensitive), else the id itself.
 */
fun matchSelectOption(options: List<String>, id: String, displayName: String?): String {
    options.firstOrNull { it == id }?.let { return it }
    if (!displayName.isNullOrBlank()) {
        options.firstOrNull { it.equals(displayName, ignoreCase = true) }?.let { return it }
    }
    return id
}

/** Brightness is 0..1 here. An HA number whose max is above 1.5 is treated as a percent. */
fun scaleNumber(value: Double, entityMax: Double?): Double {
    if (entityMax != null && entityMax > 1.5 && value in 0.0..1.0) return value * 100.0
    return value
}

fun stepValue(value: Double, direction: Int, min: Double, max: Double, step: Double): Double {
    if (step <= 0.0) return value.coerceIn(min, max)
    val snapped = kotlin.math.round((value + direction * step) / step) * step
    return snapped.coerceIn(min, max)
}

fun stepInt(value: Int, direction: Int, min: Int, max: Int, step: Int): Int {
    val s = if (step == 0) 1 else step
    return (value + direction * s).coerceIn(min, max)
}

fun formatBrightness(value: Double): String = "${(value * 100.0).roundToInt()}%"

/** Negative offsets show lyrics later; positive offsets show them earlier. */
fun formatLyric(ms: Int): String = when {
    ms < 0 -> "${-ms} ms later"
    ms > 0 -> "$ms ms earlier"
    else -> "On time"
}

fun colorsToText(colors: List<String>): String = colors.joinToString(",")

/** `#rrggbb` to red, green, blue. Null when the string is not a 6-digit hex colour. */
fun rgbOf(hex: String): IntArray? {
    val h = hex.trim().removePrefix("#")
    if (h.length != 6) return null
    val n = h.toIntOrNull(16) ?: return null
    return intArrayOf((n shr 16) and 255, (n shr 8) and 255, n and 255)
}

fun initialMaxInputSize(width: Int, height: Int): Int {
    val raw = width.toLong() * height.toLong() / 2L
    return raw.coerceIn(1L shl 20, 6L shl 20).toInt()
}

/** A frame larger than the input buffer grows the limit, capped so a 32-bit TV is not asked for a huge buffer. */
fun grownMaxInputSize(previous: Int, needed: Int): Int {
    val want = maxOf(needed + 64 * 1024, (needed * 5) / 4)
    return maxOf(previous, want).coerceAtMost(12 shl 20)
}

fun roomShowingEntity(room: String): String =
    "switch.visualizer_${room.replace('-', '_')}_showing"

/** Below API 29, names that start with these are the software decoders. */
fun softwareByName(name: String): Boolean {
    val n = name.lowercase()
    return n.startsWith("omx.google.") || n.startsWith("c2.android.")
}

fun avcProfileName(profile: Int): String? = when (profile) {
    0x01 -> "baseline"
    0x10000 -> "constrained_baseline"
    0x02 -> "main"
    0x08 -> "high"
    else -> null
}

fun hevcProfileName(profile: Int): String? = when (profile) {
    0x01 -> "main"
    0x02 -> "main10"
    else -> null
}

private val AVC_LEVELS = listOf(
    0x01 to "1",
    0x02 to "1b",
    0x04 to "1.1",
    0x08 to "1.2",
    0x10 to "1.3",
    0x20 to "2",
    0x40 to "2.1",
    0x80 to "2.2",
    0x100 to "3",
    0x200 to "3.1",
    0x400 to "3.2",
    0x800 to "4",
    0x1000 to "4.1",
    0x2000 to "4.2",
    0x4000 to "5",
    0x8000 to "5.1",
    0x10000 to "5.2",
    0x20000 to "6",
    0x40000 to "6.1",
    0x80000 to "6.2",
)

private val HEVC_LEVELS = listOf(
    0x1 to "1",
    0x4 to "2",
    0x10 to "2.1",
    0x40 to "3",
    0x100 to "3.1",
    0x400 to "4",
    0x1000 to "4.1",
    0x4000 to "5",
    0x10000 to "5.1",
    0x40000 to "5.2",
    0x100000 to "6",
    0x400000 to "6.1",
    0x1000000 to "6.2",
)

fun avcLevelName(level: Int): String? = AVC_LEVELS.firstOrNull { it.first == level }?.second

/** Main and high tier share a name. When several bits are set, the highest level wins. */
fun hevcLevelName(level: Int): String? =
    HEVC_LEVELS.filter { (bit, _) -> level and bit != 0 }.maxByOrNull { levelNameRank(it.second) }?.second

fun maxLevelName(levels: Collection<Int>, hevc: Boolean): String? {
    var bestRank = -1
    var best: String? = null
    for (level in levels) {
        val name = if (hevc) hevcLevelName(level) else avcLevelName(level)
        val rank = name?.let { levelNameRank(it) } ?: -1
        if (rank > bestRank) {
            bestRank = rank
            best = name
        }
    }
    return best
}

private fun levelNameRank(name: String): Int {
    val order = listOf("1", "1b", "1.1", "1.2", "1.3", "2", "2.1", "2.2", "3", "3.1", "3.2", "4", "4.1", "4.2", "5", "5.1", "5.2", "6", "6.1", "6.2")
    val i = order.indexOf(name)
    return if (i < 0) -1 else i
}

/** Prefer a hardware decoder. [found] is whatever MediaCodecList.findDecoderForFormat returned. */
fun preferHardware(found: String?, hardware: List<String>, software: List<String>): String? {
    if (found != null && found in hardware) return found
    hardware.firstOrNull()?.let { return it }
    return found ?: software.firstOrNull()
}
