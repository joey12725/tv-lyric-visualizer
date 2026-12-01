package io.github.tvlyricviz

import android.app.ActivityOptions
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.util.Log
import android.view.KeyEvent
import android.view.View
import android.view.WindowInsets
import android.view.WindowInsetsController
import android.view.WindowManager
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.viewinterop.AndroidView
import androidx.lifecycle.lifecycleScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.collect
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import org.json.JSONObject
import java.lang.ref.WeakReference

/**
 * Full-screen visualizer for one room, in its own task (`taskAffinity` + `singleTask`).
 *
 * Finishing this activity drops only that task. On API 25, 28 and 34 the activity manager then
 * resumes whichever task was underneath: Netflix, Plex or YouTube keep their place, and the
 * home screen comes back when that was the task in front. `am start` from the shell is allowed
 * on every API level. A start from [HubService] while another app is in front is a background
 * start: Android allows it on API 25 and 28, and from API 29 only when this app holds
 * SYSTEM_ALERT_WINDOW (grant it over ADB: appops set <package> SYSTEM_ALERT_WINDOW allow). API 34 also sends the start through a PendingIntent
 * with [ActivityOptions.MODE_BACKGROUND_ACTIVITY_START_ALLOWED].
 *
 * This does not wake a sleeping TV. There is no wake lock and no [WindowManager.LayoutParams.FLAG_TURN_SCREEN_ON].
 * The hub wakes the panel over ADB or IR when someone asked. Home, Back and [onStop] leave, and
 * leaving from the remote tells the hub (and through it Home Assistant) the visualizer is off.
 *
 * Extras: `hub` (the hub's base URL) and `room` (the room id) are saved as this TV's settings.
 */
class VisualizerActivity : ComponentActivity() {
    private val app get() = application as App
    private lateinit var session: VisualizerSession
    private lateinit var video: VisualizerView
    private var menuOpen by mutableStateOf(false)
    private var showStats by mutableStateOf(false)
    private var menuPulse by mutableIntStateOf(0)
    private var sentOff = false
    private var closedByHub = false
    private var leaveReason: String? = null
    private val matchedFps = HashSet<Int>()
    /** Codec, surface and display-mode preference already given back (see [releaseForLeave]). */
    private var released = false

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        current = WeakReference(this)
        // Keep the panel on while someone is watching. Do not turn a sleeping panel on.
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        saveExtras(intent)
        if (!app.config.configured && acceptedHub(intent) == null) {
            startActivity(Intent(this, SetupActivity::class.java))
            finish()
            return
        }
        val viz = VisualizerConfig.read(app.config)
        showStats = viz.showStats
        session = VisualizerSession(app, acceptedHub(intent)) { Capabilities.displayFacts(this) }
        if (intent.hasExtra(EXTRA_TEXTURE)) session.setForceTexture(intent.getBooleanExtra(EXTRA_TEXTURE, false))
        session.onLeave = { closeFromHub() }
        video = VisualizerView(this)
        video.useTexture = intent.getBooleanExtra(EXTRA_TEXTURE, false)
        video.bind(session)
        video.statsVisible = showStats
        setContent {
            Box(Modifier.fillMaxSize().background(Color.Black)) {
                AndroidView(
                    factory = { video },
                    update = { it.statsVisible = showStats },
                    modifier = Modifier.fillMaxSize(),
                )
                if (menuOpen) {
                    VisualizerMenu(
                        session = session,
                        showStats = showStats,
                        onShowStats = { showStats = it },
                        hideSeconds = viz.menuHideSeconds,
                        pulse = menuPulse,
                        onClose = { menuOpen = false },
                    )
                }
            }
        }
        immersive() // after setContent: the decor view (and its insets controller) exists only now
        if (shouldTurnShowingOn(intent)) turnShowing(true)
        session.start()
        lifecycleScope.launch {
            session.contentFps.collect { fps ->
                if (fps > 0) applyDisplayModeMatch(fps)
            }
        }
    }

    private fun saveExtras(intent: Intent) {
        ClientConfig.save(this, acceptedHub(intent), intent.getStringExtra(EXTRA_ROOM))
    }

    @Suppress("DEPRECATION")
    private fun applyDisplayModeMatch(fps: Int) {
        if (released || !matchedFps.add(fps)) return
        video.setSurfaceFrameRate(fps.toFloat())
        try {
            val display = windowManager.defaultDisplay
            val currentMode = display.mode
            val current = DisplayModeChoice(
                currentMode.modeId,
                currentMode.physicalWidth,
                currentMode.physicalHeight,
                currentMode.refreshRate,
            )
            val supported = display.supportedModes.map {
                DisplayModeChoice(it.modeId, it.physicalWidth, it.physicalHeight, it.refreshRate)
            }
            val chosen = chooseDisplayMode(current, supported, fps.toFloat())
            val switched = chosen.id != current.id
            if (switched) {
                val attrs = window.attributes
                attrs.preferredDisplayModeId = chosen.id
                window.attributes = attrs
            }
            session.reportDisplayMode(DisplayModeState(chosen.width, chosen.height, chosen.refreshHz, switched))
            Log.i(
                VisualizerSession.TAG,
                "display mode fps=$fps current=${current.width}x${current.height}@${"%.3f".format(current.refreshHz)} " +
                    "chosen=${chosen.width}x${chosen.height}@${"%.3f".format(chosen.refreshHz)} switched=$switched",
            )
        } catch (e: Exception) {
            val fallback = Capabilities.displayFacts(this)
            session.reportDisplayMode(DisplayModeState(fallback.width, fallback.height, fallback.refreshHz, false))
            Log.w(VisualizerSession.TAG, "display mode match fps=$fps", e)
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        saveExtras(intent)
        val hub = acceptedHub(intent)
        if (!hub.isNullOrBlank()) session.useHub(hub)
        if (intent.hasExtra(EXTRA_TEXTURE)) {
            val texture = intent.getBooleanExtra(EXTRA_TEXTURE, false)
            session.setForceTexture(texture)
            if (::video.isInitialized) video.useTexture = texture || session.outputMode.value == "texture"
        }
        if (shouldTurnShowingOn(intent)) turnShowing(true)
    }

    override fun onUserLeaveHint() {
        leaveReason = "home"
        super.onUserLeaveHint()
    }

    override fun onResume() {
        super.onResume()
        inFrontNow = true
        leaveReason = null
        if (::session.isInitialized) session.setVisible(true, "resumed")
    }

    override fun onPause() {
        inFrontNow = false
        if (::session.isInitialized) session.setVisible(false, leaveReason ?: "paused")
        // Leaving for good (Back, Home, finish): give the decoder and display back now, before the
        // next activity sets up its own video surface. A plain pause (a system overlay) keeps going.
        if (isFinishing || leaveReason == "home") releaseForLeave()
        super.onPause()
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus) immersive()
    }

    override fun onStop() {
        if (!isChangingConfigurations) {
            armReturnQuiet()
            releaseForLeave()
        }
        super.onStop()
        if (!isChangingConfigurations && !isFinishing) finish()
    }

    override fun onDestroy() {
        if (current?.get() === this) current = null
        releaseForLeave()
        super.onDestroy()
    }

    /**
     * Stops the session (its decode thread releases the MediaCodec), unbinds the video surface and
     * drops the display-mode and surface frame-rate preferences. Runs once, as early as we know we
     * are leaving, instead of waiting for onDestroy, which can come after the next activity (for
     * example the morning alarm's video player) has already started its own decoder.
     *
     * 2026-12-01: a 1080p H.264 video started 1-6 s after the visualizer (4K HEVC, 30 fps mode
     * match) went Home and showed a black screen for its whole run.
     */
    private fun releaseForLeave() {
        if (released) return
        released = true
        clearDisplayModeMatch()
        if (::session.isInitialized) {
            if (!sentOff && !closedByHub) {
                sentOff = true
                session.stop(sendShowingFalse = true)
                turnShowing(false)
            } else {
                session.stop(sendShowingFalse = false)
            }
        }
        if (::video.isInitialized) video.unbind()
        Log.i(VisualizerSession.TAG, "released decoder, surface and display mode (leaving: ${leaveReason ?: "stop"})")
    }

    private fun clearDisplayModeMatch() {
        runCatching { if (::video.isInitialized) video.clearSurfaceFrameRate() }
            .onFailure { Log.w(VisualizerSession.TAG, "clear surface frame rate", it) }
        runCatching {
            val attrs = window.attributes
            if (attrs.preferredDisplayModeId != 0) {
                attrs.preferredDisplayModeId = 0
                window.attributes = attrs
            }
        }.onFailure { Log.w(VisualizerSession.TAG, "clear preferred display mode", it) }
    }

    override fun dispatchKeyEvent(event: KeyEvent): Boolean {
        if (menuOpen) {
            if (event.action == KeyEvent.ACTION_DOWN) menuPulse++
            return super.dispatchKeyEvent(event)
        }
        if (event.action == KeyEvent.ACTION_DOWN && event.repeatCount > 0 && event.keyCode in MEDIA) return true
        when (event.keyCode) {
            KeyEvent.KEYCODE_DPAD_CENTER, KeyEvent.KEYCODE_ENTER, KeyEvent.KEYCODE_NUMPAD_ENTER,
            KeyEvent.KEYCODE_MENU, KeyEvent.KEYCODE_INFO,
            -> {
                if (event.action == KeyEvent.ACTION_UP) {
                    menuOpen = true
                    menuPulse++
                }
                return true
            }
            KeyEvent.KEYCODE_BACK, KeyEvent.KEYCODE_ESCAPE -> {
                if (event.action == KeyEvent.ACTION_UP) userLeave()
                return true
            }
            KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE, KeyEvent.KEYCODE_MEDIA_PLAY, KeyEvent.KEYCODE_MEDIA_PAUSE,
            KeyEvent.KEYCODE_MEDIA_NEXT, KeyEvent.KEYCODE_MEDIA_PREVIOUS,
            -> {
                if (event.action == KeyEvent.ACTION_DOWN) media(event.keyCode)
                return true
            }
            KeyEvent.KEYCODE_DPAD_UP, KeyEvent.KEYCODE_DPAD_DOWN, KeyEvent.KEYCODE_DPAD_LEFT, KeyEvent.KEYCODE_DPAD_RIGHT,
            -> return true
        }
        return super.dispatchKeyEvent(event)
    }

    private fun userLeave() {
        armReturnQuiet()
        leaveReason = "back"
        if (!sentOff) {
            sentOff = true
            session.setVisible(false, "back")
            session.stop(sendShowingFalse = true)
            turnShowing(false)
        }
        finish()
    }

    private fun closeFromHub() {
        if (isFinishing) return
        armReturnQuiet()
        leaveReason = "stopped"
        closedByHub = true
        sentOff = true
        session.setVisible(false, "stopped")
        session.stop(sendShowingFalse = false)
        finish()
    }

    /** Media keys are eaten so nothing starts playing on the TV itself; control music from Music Assistant. */
    @Suppress("UNUSED_PARAMETER")
    private fun media(keyCode: Int) = Unit

    /** The hub tells Home Assistant; the session already reports `visible` and `showing: false` on leave. */
    private fun turnShowing(on: Boolean) {
        if (on && ::session.isInitialized) session.sendSet(JSONObject().put("showing", true))
    }

    private fun immersive() {
        runCatching { hideBars() }.onFailure { android.util.Log.w(VisualizerSession.TAG, "immersive", it) }
    }

    @Suppress("DEPRECATION")
    private fun hideBars() {
        if (Build.VERSION.SDK_INT >= 30) {
            window.setDecorFitsSystemWindows(false)
            window.insetsController?.let { controller ->
                controller.hide(WindowInsets.Type.systemBars())
                controller.systemBarsBehavior = WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
            }
        } else {
            window.decorView.systemUiVisibility = (
                View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY or
                    View.SYSTEM_UI_FLAG_FULLSCREEN or
                    View.SYSTEM_UI_FLAG_HIDE_NAVIGATION or
                    View.SYSTEM_UI_FLAG_LAYOUT_STABLE or
                    View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN or
                    View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                )
        }
    }

    companion object {
        private const val EXTRA_HUB = "hub"
        private const val EXTRA_ROOM = "room"
        private const val EXTRA_FROM_USER = "from_user"
        private const val EXTRA_TEXTURE = "texture"
        private const val EXTRA_REASON = "reason"

        private fun acceptedHub(intent: Intent): String? = acceptedHubExtra(intent.getStringExtra(EXTRA_HUB))

        /** `reason=ha` is the hub's opener. It must not turn the showing switch on again. */
        private fun shouldTurnShowingOn(intent: Intent): Boolean =
            intent.getBooleanExtra(EXTRA_FROM_USER, false) && intent.getStringExtra(EXTRA_REASON) != "ha"
        private val MEDIA = setOf(
            KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE,
            KeyEvent.KEYCODE_MEDIA_PLAY,
            KeyEvent.KEYCODE_MEDIA_PAUSE,
            KeyEvent.KEYCODE_MEDIA_NEXT,
            KeyEvent.KEYCODE_MEDIA_PREVIOUS,
        )

        @Volatile private var current: WeakReference<VisualizerActivity>? = null

        /** True while the visualizer is the resumed activity (the stock-home bounce leaves it alone). */
        @Volatile private var inFrontNow = false
        @Volatile private var openingUntil = 0L

        /**
         * True while the visualizer is up or was asked to open in the last 4 s. Launching it makes the
         * stock home report a last "foreground" event before our onResume; the home-hijack bounce must
         * not take that as a reason to pull a home screen over it.
         */
        val inFront: Boolean get() = inFrontNow || android.os.SystemClock.elapsedRealtime() < openingUntil

        /**
         * True while the visualizer is up, was just asked to open, or just finished and the previous
         * app is coming back. The stock-home bounce must not cover any of those.
         */
        val blocksHomeHijack: Boolean
            get() = homeHijackBlocked(
                inFrontNow,
                android.os.SystemClock.elapsedRealtime(),
                openingUntil,
                returnQuietUntil,
            )

        @Volatile private var returnQuietUntil = 0L

        fun armReturnQuiet() {
            returnQuietUntil = android.os.SystemClock.elapsedRealtime() + 4_000
        }

        /**
         * Opens the visualizer in its own task, in front of whatever is showing.
         * [fromUser] turns the room's Home Assistant "showing" switch on, except when [reason] is `ha`
         * (the hub already did that). A sleeping screen is left asleep.
         */
        fun open(context: Context, hub: String?, fromUser: Boolean, reason: String? = null) {
            openingUntil = android.os.SystemClock.elapsedRealtime() + 4_000
            if (Build.VERSION.SDK_INT >= 29 && !Settings.canDrawOverlays(context)) {
                Log.w(
                    VisualizerSession.TAG,
                    "canDrawOverlays=false on API ${Build.VERSION.SDK_INT}: Android blocks opening the " +
                        "visualizer over another app without SYSTEM_ALERT_WINDOW. Grant it with: " +
                        "appops set io.github.tvlyricviz SYSTEM_ALERT_WINDOW allow",
                )
            }
            val ha = reason == "ha"
            val intent = Intent(context, VisualizerActivity::class.java)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_REORDER_TO_FRONT)
                .putExtra(EXTRA_FROM_USER, fromUser && !ha)
            val safeHub = acceptedHubExtra(hub)
            if (safeHub != null) intent.putExtra(EXTRA_HUB, safeHub)
            if (!reason.isNullOrBlank()) intent.putExtra(EXTRA_REASON, reason)
            launch(context, intent)
        }

        private fun launch(context: Context, intent: Intent) {
            try {
                if (Build.VERSION.SDK_INT >= 34) {
                    val opts = ActivityOptions.makeBasic()
                    opts.setPendingIntentBackgroundActivityStartMode(
                        ActivityOptions.MODE_BACKGROUND_ACTIVITY_START_ALLOWED,
                    )
                    val pending = PendingIntent.getActivity(
                        context,
                        41,
                        intent,
                        PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
                    )
                    pending.send(context, 0, null, null, null, null, opts.toBundle())
                } else {
                    context.startActivity(intent)
                }
            } catch (e: Exception) {
                Log.w(VisualizerSession.TAG, "visualizer start", e)
                runCatching { context.startActivity(intent) }
            }
        }

        /** Leaves the running visualizer without telling Home Assistant it was turned off (HA already knows). */
        fun close(context: Context) {
            val activity = current?.get()
            if (activity == null) context.app.log("visualizer close: not open") else activity.closeFromHub()
        }
    }
}

/** Stock-home bounce stays quiet while the visualizer is up and for a few seconds after it returns. */
fun homeHijackBlocked(inFrontNow: Boolean, now: Long, openingUntil: Long, returnQuietUntil: Long): Boolean =
    inFrontNow || now < openingUntil || now < returnQuietUntil

/** API 34 background activity starts opt in through a PendingIntent. Earlier releases use startActivity. */
fun visualizerStartUsesPendingIntent(sdk: Int): Boolean = sdk >= 34

private fun wireStatus(status: VizStatus): String = when (status) {
    VizStatus.Locating -> "locating"
    is VizStatus.Connecting -> "connecting"
    is VizStatus.Waiting -> "waiting"
    VizStatus.Playing -> "playing"
    is VizStatus.Reconnecting -> "reconnecting"
    is VizStatus.Unreachable -> "unreachable"
    VizStatus.UpdateNeeded -> "update_needed"
    is VizStatus.UnknownRoom -> "unknown_room"
    is VizStatus.DecoderFailed -> "decoder_failed"
}
