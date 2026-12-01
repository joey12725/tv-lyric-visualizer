package io.github.tvlyricviz

/**
 * Whether a Home Assistant "showing" switch that is already on should open the visualizer.
 * Used when the open command was missed while the connection was not up yet.
 * A [lastChangedMs] in the future counts as recent: clocks between HA and the TV can be skewed.
 */
fun shouldReconcileShowing(
    state: String?,
    lastChangedMs: Long?,
    nowMs: Long,
    inFront: Boolean,
    enabled: Boolean,
    windowMs: Long = 120_000L,
): Boolean {
    if (!enabled || inFront) return false
    if (state != "on") return false
    val changed = lastChangedMs ?: return false
    return nowMs - changed <= windowMs
}

/**
 * Home Assistant `last_changed`, which is ISO-8601 with a `Z` or a numeric offset and up to
 * microseconds. Returns Unix milliseconds, or null when the text is not a timestamp.
 * API 25 has no `java.time`, so this is done by hand.
 */
fun parseHaTime(raw: String?): Long? {
    if (raw.isNullOrBlank()) return null
    val s = raw.trim()
    if (s.length < 20) return null
    if (s[4] != '-' || s[7] != '-' || s[10] != 'T' || s[13] != ':' || s[16] != ':') return null
    val year = s.substring(0, 4).toIntOrNull() ?: return null
    val month = s.substring(5, 7).toIntOrNull() ?: return null
    val day = s.substring(8, 10).toIntOrNull() ?: return null
    val hour = s.substring(11, 13).toIntOrNull() ?: return null
    val minute = s.substring(14, 16).toIntOrNull() ?: return null
    val second = s.substring(17, 19).toIntOrNull() ?: return null
    if (month !in 1..12 || day !in 1..31 || hour !in 0..23 || minute !in 0..59 || second !in 0..60) return null
    var i = 19
    var millis = 0
    if (i < s.length && s[i] == '.') {
        i++
        var frac = 0
        var digits = 0
        while (i < s.length && s[i].isDigit() && digits < 3) {
            frac = frac * 10 + (s[i] - '0')
            digits++
            i++
        }
        while (digits < 3) {
            frac *= 10
            digits++
        }
        while (i < s.length && s[i].isDigit()) i++
        millis = frac
    }
    val offsetMin = when {
        i < s.length && (s[i] == 'Z' || s[i] == 'z') -> 0
        i < s.length && (s[i] == '+' || s[i] == '-') -> {
            val sign = if (s[i] == '+') 1 else -1
            i++
            if (i + 2 > s.length) return null
            val oh = s.substring(i, i + 2).toIntOrNull() ?: return null
            i += 2
            if (i < s.length && s[i] == ':') i++
            val om = if (i + 2 <= s.length && s[i].isDigit()) {
                s.substring(i, i + 2).toIntOrNull() ?: return null
            } else {
                0
            }
            if (oh > 18 || om > 59) return null
            sign * (oh * 60 + om)
        }
        else -> return null
    }
    val utc = civilToEpochMs(year, month, day, hour, minute, second) + millis
    return utc - offsetMin * 60_000L
}

/** Days-from-civil (Hinnant), then the clock, as Unix milliseconds. */
internal fun civilToEpochMs(year: Int, month: Int, day: Int, hour: Int, minute: Int, second: Int): Long {
    var y = year.toLong()
    val m = month.toLong()
    if (m <= 2) y -= 1
    val era = if (y >= 0) y / 400 else (y - 399) / 400
    val yoe = y - era * 400
    val doy = (153 * (m + if (m > 2) -3 else 9) + 2) / 5 + day - 1
    val doe = yoe * 365 + yoe / 4 - yoe / 100 + doy
    val days = era * 146097 + doe - 719468
    return days * 86_400_000L + hour * 3_600_000L + minute * 60_000L + second * 1_000L
}
