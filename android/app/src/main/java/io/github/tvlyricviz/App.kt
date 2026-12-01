package io.github.tvlyricviz

import android.app.Application
import android.content.Context
import android.util.Log
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.TextUnit
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import okhttp3.OkHttpClient
import java.util.concurrent.TimeUnit

/** Shared HTTP client and the client settings (hub address, room), kept in SharedPreferences. */
class App : Application() {
    val http: OkHttpClient by lazy {
        OkHttpClient.Builder()
            .connectTimeout(5, TimeUnit.SECONDS)
            .readTimeout(15, TimeUnit.SECONDS)
            .build()
    }

    val config: ClientConfig get() = ClientConfig.load(this)

    fun log(message: String) {
        Log.i("TvLyricViz", message)
    }
}

val Context.app: App get() = applicationContext as App

/**
 * What this TV needs to know. Set on the setup screen, or by the hub's opener
 * (`am start ... --es hub <url> --es room <room>`), or with `adb shell am start` by hand.
 */
data class ClientConfig(
    val hubUrl: String?,
    val room: String,
    val showStats: Boolean,
    val menuHideSeconds: Int,
) {
    val configured: Boolean get() = !hubUrl.isNullOrBlank() && room.isNotBlank()

    companion object {
        const val PREFS = "client"
        private const val KEY_HUB = "hub_url"
        private const val KEY_ROOM = "room"
        private const val KEY_STATS = "show_stats"
        private const val KEY_HIDE = "menu_hide_seconds"
        private val ROOM = Regex("^[a-z0-9_-]{1,40}$")

        fun load(context: Context): ClientConfig {
            val p = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            return ClientConfig(
                hubUrl = p.getString(KEY_HUB, null)?.let { httpUrl(it) },
                room = p.getString(KEY_ROOM, null)?.takeIf { ROOM.matches(it) } ?: "living_room",
                showStats = p.getBoolean(KEY_STATS, false),
                menuHideSeconds = p.getInt(KEY_HIDE, 10).let { if (it > 0) it else 10 },
            )
        }

        fun save(context: Context, hubUrl: String?, room: String?, showStats: Boolean? = null) {
            val e = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit()
            hubUrl?.let { httpUrl(it) }?.let { e.putString(KEY_HUB, it) }
            room?.trim()?.lowercase()?.takeIf { ROOM.matches(it) }?.let { e.putString(KEY_ROOM, it) }
            showStats?.let { e.putBoolean(KEY_STATS, it) }
            e.apply()
        }
    }
}

// Colours and sizes of the side menu (sizes are in half-dp so the menu reads from the sofa).
internal val Number.u: Dp get() = (toFloat() / 2f).dp
internal val Number.t: TextUnit get() = (toFloat() / 2f).sp
internal val Ink = Color(0xFFF7F3EC)
internal val Muted = Color(0x9EF7F3EC)
internal val Faint = Color(0x61F7F3EC)
internal val Accent = Color(0xFFFFD27A)
internal val Night = Color(0xFF07070A)
