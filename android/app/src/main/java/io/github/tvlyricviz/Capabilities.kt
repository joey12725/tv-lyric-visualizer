package io.github.tvlyricviz

import android.content.Context
import android.media.MediaCodecInfo
import android.media.MediaCodecList
import android.media.MediaFormat
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.net.wifi.WifiManager
import android.os.Build
import android.view.WindowManager
import org.json.JSONArray
import org.json.JSONObject

data class WifiSample(val linkMbps: Int, val rssi: Int, val freqMhz: Int)

data class DecoderReport(
    val mime: String,
    val name: String,
    val hw: Boolean,
    val maxWidth: Int,
    val maxHeight: Int,
    val maxFps: Int,
    val profiles: List<String>,
    val maxLevel: String?,
)

/** Display, decoder and network facts for `hello`. Every query is guarded; some Fire OS codecs throw. */
object Capabilities {
    fun displayFacts(context: Context): DisplayFacts {
        try {
            val wm = context.getSystemService(Context.WINDOW_SERVICE) as WindowManager
            @Suppress("DEPRECATION")
            val display = wm.defaultDisplay
            val mode = display.mode
            val modes = display.supportedModes.map {
                DisplayModeFact(it.physicalWidth, it.physicalHeight, it.refreshRate)
            }
            return DisplayFacts(mode.physicalWidth, mode.physicalHeight, mode.refreshRate, modes)
        } catch (_: Exception) {
            return DisplayFacts(1920, 1080, 60f, emptyList())
        }
    }

    /**
     * Wi-Fi link from [WifiManager.getConnectionInfo]. Null on Ethernet, when the radio is not
     * associated, or when the platform refuses the query. Needs ACCESS_WIFI_STATE.
     */
    @Suppress("DEPRECATION")
    fun wifiSample(context: Context): WifiSample? {
        try {
            if (network(context) != "wifi") return null
            val wm = context.applicationContext.getSystemService(Context.WIFI_SERVICE) as? WifiManager ?: return null
            val info = wm.connectionInfo ?: return null
            // networkId reads -1 on Android 10+ without location permission; speed and RSSI still read.
            val link = info.linkSpeed
            val rssi = info.rssi
            val freq = info.frequency
            if (link <= 0 && rssi <= -127) return null
            return WifiSample(link.coerceAtLeast(0), rssi, freq.coerceAtLeast(0))
        } catch (_: Exception) {
            return null
        }
    }

    fun network(context: Context): String? {
        try {
            val cm = context.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager ?: return null
            val caps = cm.getNetworkCapabilities(cm.activeNetwork) ?: return null
            return when {
                caps.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET) -> "ethernet"
                caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) -> "wifi"
                else -> null
            }
        } catch (_: Exception) {
            return null
        }
    }

    fun versionName(context: Context): String = try {
        val info = if (Build.VERSION.SDK_INT >= 33) {
            context.packageManager.getPackageInfo(context.packageName, android.content.pm.PackageManager.PackageInfoFlags.of(0))
        } else {
            @Suppress("DEPRECATION")
            context.packageManager.getPackageInfo(context.packageName, 0)
        }
        info.versionName ?: "0"
    } catch (_: Exception) {
        "0"
    }

    fun decoders(): List<DecoderReport> {
        val found = ArrayList<DecoderReport>()
        try {
            val list = MediaCodecList(MediaCodecList.REGULAR_CODECS)
            for (info in list.codecInfos) {
                try {
                    if (info.isEncoder) continue
                    for (mime in arrayOf("video/avc", "video/hevc")) {
                        if (info.supportedTypes.none { it.equals(mime, ignoreCase = true) }) continue
                        report(info, mime)?.let { found.add(it) }
                    }
                } catch (_: Exception) {
                    // One bad codec must not hide the others.
                }
            }
        } catch (_: Exception) {
            return emptyList()
        }
        val hw = found.filter { it.hw }
        return if (hw.isNotEmpty()) hw else found
    }

    fun pick(mime: String, width: Int, height: Int, known: List<DecoderReport>): String? {
        val found = try {
            val format = MediaFormat.createVideoFormat(mime, width.coerceAtLeast(1), height.coerceAtLeast(1))
            MediaCodecList(MediaCodecList.REGULAR_CODECS).findDecoderForFormat(format)
        } catch (_: Exception) {
            null
        }
        val hw = known.filter { it.mime.equals(mime, true) && it.hw }.map { it.name }
        val sw = known.filter { it.mime.equals(mime, true) && !it.hw }.map { it.name }
        return preferHardware(found, hw, sw)
    }

    fun hello(context: Context, display: DisplayFacts, room: String, protocol: Int, decoders: List<DecoderReport>, network: String?): JSONObject {
        val client = JSONObject()
            .put("app", "tv-lyric-visualizer-android")
            .put("version", versionName(context))
            .put("model", runCatching { Build.MODEL }.getOrDefault("unknown"))
            .put("sdk", runCatching { Build.VERSION.SDK_INT }.getOrDefault(0))
            .put("abi", runCatching { Build.SUPPORTED_ABIS.firstOrNull() ?: "unknown" }.getOrDefault("unknown"))
        val modes = JSONArray()
        for (m in display.modes.take(12)) {
            modes.put(JSONArray().put(m.width).put(m.height).put(m.refreshHz.toDouble()))
        }
        val displayJson = JSONObject()
            .put("width", display.width)
            .put("height", display.height)
            .put("refresh_hz", display.refreshHz.toDouble())
            .put("modes", modes)
        val decJson = JSONArray()
        for (d in decoders) {
            val profiles = JSONArray()
            d.profiles.forEach { profiles.put(it) }
            val o = JSONObject()
                .put("mime", d.mime)
                .put("name", d.name)
                .put("hw", d.hw)
                .put("max_width", d.maxWidth)
                .put("max_height", d.maxHeight)
                .put("max_fps", d.maxFps)
                .put("profiles", profiles)
            if (d.maxLevel != null) o.put("max_level", d.maxLevel)
            decJson.put(o)
        }
        val hello = JSONObject()
            .put("type", "hello")
            .put("protocol", protocol)
            .put("room", room)
            .put("client", client)
            .put("display", displayJson)
            .put("decoders", decJson)
            .put("max_bitrate_mbps", JSONObject.NULL)
        if (network != null) hello.put("network", network)
        return hello
    }

    private fun report(info: MediaCodecInfo, mime: String): DecoderReport? {
        val caps = try {
            info.getCapabilitiesForType(mime)
        } catch (_: Exception) {
            return null
        }
        val video = try {
            caps.videoCapabilities
        } catch (_: Exception) {
            null
        }
        val maxW = try {
            video?.supportedWidths?.upper ?: 0
        } catch (_: Exception) {
            0
        }
        val maxH = try {
            video?.supportedHeights?.upper ?: 0
        } catch (_: Exception) {
            0
        }
        val maxFps = maxFps(video, maxW, maxH)
        val hevc = mime.equals("video/hevc", true)
        val profiles = ArrayList<String>()
        val levels = ArrayList<Int>()
        try {
            for (pl in caps.profileLevels) {
                val name = if (hevc) hevcProfileName(pl.profile) else avcProfileName(pl.profile)
                if (name != null && name !in profiles) profiles.add(name)
                levels.add(pl.level)
            }
        } catch (_: Exception) {
        }
        val hwFlag: Boolean? = if (Build.VERSION.SDK_INT >= 29) {
            try {
                info.isHardwareAccelerated
            } catch (_: Exception) {
                null
            }
        } else {
            null
        }
        val hw = hwFlag ?: !softwareByName(info.name)
        return DecoderReport(
            mime = mime,
            name = info.name,
            hw = hw,
            maxWidth = maxW,
            maxHeight = maxH,
            maxFps = maxFps,
            profiles = profiles,
            maxLevel = maxLevelName(levels, hevc),
        )
    }

    private fun maxFps(video: MediaCodecInfo.VideoCapabilities?, maxW: Int, maxH: Int): Int {
        if (video == null) return 0
        val sizes = arrayOf(
            maxW to maxH,
            1920 to 1088,
            1920 to 1080,
            1280 to 720,
        )
        for ((w, h) in sizes) {
            if (w <= 0 || h <= 0) continue
            try {
                return video.getSupportedFrameRatesFor(w, h).upper.toInt().coerceAtLeast(0)
            } catch (_: Exception) {
            }
        }
        return try {
            video.supportedFrameRates.upper.toInt().coerceAtLeast(0)
        } catch (_: Exception) {
            0
        }
    }
}
