package io.github.tvlyricviz

import android.content.Context
import android.graphics.Color
import android.os.SystemClock
import android.util.AttributeSet
import android.graphics.SurfaceTexture
import android.os.Build
import android.view.Gravity
import android.view.Surface
import android.view.SurfaceHolder
import android.view.SurfaceView
import android.view.TextureView
import android.view.View
import android.widget.FrameLayout
import android.widget.TextView
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.collect
import kotlinx.coroutines.launch

/**
 * Black frame with an aspect-fit video surface and a quiet status line.
 * Shared by [VisualizerActivity] and the screensaver.
 */
class VisualizerView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
) : FrameLayout(context, attrs) {
    private val surfaceView = SurfaceView(context)
    private val textureView = TextureView(context).apply {
        isOpaque = true
        visibility = GONE
        isFocusable = false
    }
    private var textureSurface: Surface? = null
    private val curtain = View(context).apply { setBackgroundColor(Color.BLACK); visibility = GONE }
    private val statusView = TextView(context).apply {
        setTextColor(Color.argb(153, 220, 220, 220))
        textSize = 18f
        setShadowLayer(8f, 0f, 1f, Color.BLACK)
        gravity = Gravity.START
        importantForAccessibility = IMPORTANT_FOR_ACCESSIBILITY_NO
    }
    private val statsView = TextView(context).apply {
        setTextColor(Color.argb(128, 210, 210, 210))
        textSize = 12f
        importantForAccessibility = IMPORTANT_FOR_ACCESSIBILITY_NO
        visibility = GONE
    }
    private val hold = PictureHold()
    private val tick = Runnable { render() }
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private var job: Job? = null
    private var session: VisualizerSession? = null
    private var videoW = 0
    private var videoH = 0
    private var requestedFrameRate = 0f

    /**
     * `texture` draws the decoder through a [TextureView], which `screencap` can see.
     * `surface` is the video plane (the default; Fire TV screenshots miss it).
     */
    var useTexture: Boolean = false
        set(value) {
            if (field == value) return
            field = value
            applyOutputMode()
        }

    var statsVisible: Boolean = false
        set(value) {
            field = value
            statsView.visibility = if (value) VISIBLE else GONE
        }

    init {
        setBackgroundColor(Color.BLACK)
        isFocusable = false
        surfaceView.isFocusable = false
        addView(surfaceView)
        addView(textureView)
        textureView.surfaceTextureListener = object : TextureView.SurfaceTextureListener {
            override fun onSurfaceTextureAvailable(st: SurfaceTexture, width: Int, height: Int) {
                st.setDefaultBufferSize(width.coerceAtLeast(1), height.coerceAtLeast(1))
                val created = Surface(st)
                textureSurface = created
                if (useTexture) session?.attachSurface(created)
            }

            override fun onSurfaceTextureSizeChanged(st: SurfaceTexture, width: Int, height: Int) {
                st.setDefaultBufferSize(width.coerceAtLeast(1), height.coerceAtLeast(1))
            }

            override fun onSurfaceTextureDestroyed(st: SurfaceTexture): Boolean {
                val created = textureSurface
                textureSurface = null
                session?.detachSurface(created)
                created?.release()
                return true
            }

            override fun onSurfaceTextureUpdated(st: SurfaceTexture) = Unit
        }
        addView(curtain)
        addView(statsView)
        addView(statusView)
        surfaceView.holder.addCallback(object : SurfaceHolder.Callback {
            override fun surfaceCreated(holder: SurfaceHolder) {
                session?.attachSurface(holder.surface)
                applySurfaceFrameRate(holder.surface)
            }

            override fun surfaceChanged(holder: SurfaceHolder, format: Int, width: Int, height: Int) {
                session?.attachSurface(holder.surface)
                applySurfaceFrameRate(holder.surface)
            }

            override fun surfaceDestroyed(holder: SurfaceHolder) {
                session?.detachSurface(holder.surface)
            }
        })
    }

    private fun applyOutputMode() {
        surfaceView.visibility = if (useTexture) GONE else VISIBLE
        textureView.visibility = if (useTexture) VISIBLE else GONE
        val current = session ?: return
        if (useTexture) {
            textureSurface?.let { current.attachSurface(it) }
        } else if (surfaceView.holder.surface?.isValid == true) {
            current.attachSurface(surfaceView.holder.surface)
        }
    }

    fun bind(session: VisualizerSession) {
        job?.cancel()
        this.session = session
        if (useTexture) textureSurface?.let { session.attachSurface(it) }
        else if (surfaceView.holder.surface?.isValid == true) session.attachSurface(surfaceView.holder.surface)
        job = scope.launch {
            launch { session.outputMode.collect { useTexture = it == "texture" } }
            launch { session.status.collect { render() } }
            launch { session.listening.collect { render() } }
            launch {
                session.videoSize.collect { size ->
                    videoW = size?.first ?: 0
                    videoH = size?.second ?: 0
                    requestLayout()
                }
            }
            launch {
                session.stats.collect { stats ->
                    statsView.text = formatStats(stats)
                    render()
                }
            }
        }
        render()
    }

    fun unbind() {
        job?.cancel()
        job = null
        session?.detachSurface()
        session = null
        removeCallbacks(tick)
    }

    fun setSurfaceFrameRate(fps: Float) {
        requestedFrameRate = fps
        applySurfaceFrameRate(surfaceView.holder.surface)
    }

    /** Drops the frame-rate vote so the display can go back to its default mode. */
    fun clearSurfaceFrameRate() {
        requestedFrameRate = 0f
        val s = surfaceView.holder.surface
        if (Build.VERSION.SDK_INT >= 30 && s?.isValid == true) {
            s.setFrameRate(0f, Surface.FRAME_RATE_COMPATIBILITY_DEFAULT)
        }
    }

    private fun applySurfaceFrameRate(displaySurface: Surface?) {
        if (Build.VERSION.SDK_INT >= 30 && requestedFrameRate > 0f && displaySurface?.isValid == true) {
            displaySurface.setFrameRate(requestedFrameRate, Surface.FRAME_RATE_COMPATIBILITY_FIXED_SOURCE)
        }
    }

    override fun onDetachedFromWindow() {
        removeCallbacks(tick)
        super.onDetachedFromWindow()
    }

    override fun onMeasure(widthMeasureSpec: Int, heightMeasureSpec: Int) {
        super.onMeasure(widthMeasureSpec, heightMeasureSpec)
        val w = MeasureSpec.makeMeasureSpec(measuredWidth, MeasureSpec.AT_MOST)
        val h = MeasureSpec.makeMeasureSpec(measuredHeight, MeasureSpec.AT_MOST)
        statusView.measure(w, MeasureSpec.makeMeasureSpec(0, MeasureSpec.UNSPECIFIED))
        statsView.measure(w, MeasureSpec.makeMeasureSpec(0, MeasureSpec.UNSPECIFIED))
    }

    override fun onLayout(changed: Boolean, left: Int, top: Int, right: Int, bottom: Int) {
        val w = right - left
        val h = bottom - top
        val box = letterbox(w, h, videoW, videoH)
        surfaceView.layout(box.left, box.top, box.right, box.bottom)
        textureView.layout(box.left, box.top, box.right, box.bottom)
        curtain.layout(0, 0, w, h)
        val inset = (36 * resources.displayMetrics.density).toInt()
        statsView.layout(inset, inset, inset + statsView.measuredWidth, inset + statsView.measuredHeight)
        val sh = statusView.measuredHeight
        statusView.layout(inset, h - inset - sh, inset + statusView.measuredWidth, h - inset)
    }

    private fun render() {
        val current = session ?: return
        val s = current.status.value
        val hadPicture = current.stats.value.shown > 0
        // "Lost" lasts from the moment the stream drops until it is back (Playing/Waiting). Retries pass
        // through Connecting/Locating; they must not restart the 2 s hold, or the frozen frame would stay
        // up with no hint and the screen would blink black on every retry.
        val lost = s is VizStatus.Reconnecting || s is VizStatus.Unreachable ||
            s is VizStatus.Connecting || s is VizStatus.Locating
        val now = SystemClock.elapsedRealtime()
        if (!lost) hold.cover(false, now)
        val cover = when {
            s is VizStatus.Playing || s is VizStatus.Waiting -> false
            lost && hadPicture -> hold.cover(true, now)
            lost -> true
            s is VizStatus.UpdateNeeded || s is VizStatus.UnknownRoom || s is VizStatus.DecoderFailed -> true
            else -> false
        }
        curtain.visibility = if (cover) VISIBLE else GONE
        val listening = current.listening.value
        val age = current.listeningAgeMs(now)
        val caption = if (lost && hadPicture && s !is VizStatus.Unreachable) {
            "Reconnecting…"
        } else {
            cornerCaption(s, listening, age)
        }
        // Text only, lower left. A listening change is a line, never a plate over the picture.
        val showText = caption != null && (!lost || cover)
        statusView.visibility = if (showText) VISIBLE else GONE
        if (showText && statusView.text != caption) {
            statusView.text = caption
            requestLayout()
        }
        statsView.visibility = if (statsVisible) VISIBLE else GONE
        removeCallbacks(tick)
        if (lost && hadPicture && !cover) postDelayed(tick, 200)
        else if (listeningAnnouncement(listening, age)) postDelayed(tick, (LISTENING_HOLD_MS - age).coerceIn(200, 1_000))
    }

    private fun formatStats(stats: StreamStats): String =
        "${stats.width}x${stats.height} ${stats.codec}  shown=${stats.shown}  late p95=${stats.lateP95}ms  q=${stats.queue}"
}
