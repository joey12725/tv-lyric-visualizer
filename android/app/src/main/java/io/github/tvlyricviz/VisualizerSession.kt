package io.github.tvlyricviz

import android.media.MediaCodec
import android.media.MediaCodecInfo
import android.media.MediaCodecList
import android.media.MediaFormat
import android.os.Build
import android.os.SystemClock
import android.util.Base64
import android.util.Log
import android.view.Surface
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.isActive
import kotlinx.coroutines.asCoroutineDispatcher
import kotlinx.coroutines.launch
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import org.json.JSONArray
import org.json.JSONObject
import java.nio.ByteBuffer
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import kotlin.random.Random

/**
 * One room's stream: hub discovery, the WebSocket, clock sync, the jitter buffer and a
 * synchronous MediaCodec on its own thread. No audio is decoded or played.
 *
 * [stop] is safe to call more than once. Call it from the main thread; it joins the decoder.
 */
class VisualizerSession(
    private val app: App,
    private val openHub: String?,
    private val display: () -> DisplayFacts,
) {
    private val viz = VisualizerConfig.read(app.config)
    private val room = viz.room
    private val locator = HubLocator(app)
    private val wsClient: OkHttpClient = app.http.newBuilder()
        .connectTimeout(5, TimeUnit.SECONDS)
        .readTimeout(0, TimeUnit.MILLISECONDS)
        .writeTimeout(10, TimeUnit.SECONDS)
        .pingInterval(10, TimeUnit.SECONDS)
        .callTimeout(0, TimeUnit.MILLISECONDS)
        .build()

    private val netExec = Executors.newSingleThreadExecutor { Thread(it, "VisualizerNet") }
    private val netJob = SupervisorJob()
    private val net = CoroutineScope(netJob + netExec.asCoroutineDispatcher())
    private val decodeThread = Thread({ decodeLoop() }, "VisualizerDecode")

    private val _status = MutableStateFlow<VizStatus>(VizStatus.Locating)
    val status: StateFlow<VizStatus> = _status
    private val _settings = MutableStateFlow(VizValues())
    val settings: StateFlow<VizValues> = _settings
    private val _options = MutableStateFlow<VizOptions?>(null)
    val options: StateFlow<VizOptions?> = _options
    private val _hubState = MutableStateFlow<JSONObject?>(null)
    val hubState: StateFlow<JSONObject?> = _hubState
    private val _videoSize = MutableStateFlow<Pair<Int, Int>?>(null)
    val videoSize: StateFlow<Pair<Int, Int>?> = _videoSize
    private val _stats = MutableStateFlow(StreamStats())
    val stats: StateFlow<StreamStats> = _stats
    private val _playback = MutableStateFlow("")
    val playback: StateFlow<String> = _playback
    private val _hub = MutableStateFlow<String?>(null)
    val hub: StateFlow<String?> = _hub
    private val _listening = MutableStateFlow<ListeningNow?>(null)
    val listening: StateFlow<ListeningNow?> = _listening
    private val _outputMode = MutableStateFlow("surface")
    val outputMode: StateFlow<String> = _outputMode
    private val _contentFps = MutableStateFlow(0)
    val contentFps: StateFlow<Int> = _contentFps
    private val _setResults = MutableSharedFlow<SetResult>(extraBufferCapacity = 32)
    val setResults: SharedFlow<SetResult> = _setResults

    /** Fired when the hub turns the visualizer off (close 4010 or stop reason "off"). */
    @Volatile var onLeave: (() -> Unit)? = null

    @Volatile private var openHubOverride: String? = openHub
    @Volatile private var socket: WebSocket? = null
    @Volatile private var surface: Surface? = null
    @Volatile private var appliedSurface: Surface? = null
    @Volatile private var overflowConfig: JSONObject? = null
    @Volatile private var connected = false
    @Volatile private var currentHub: String = ""
    @Volatile private var hubPlayback: String = ""
    @Volatile private var forced: ClosePlan? = null
    @Volatile private var helloProtocol = CLIENT_PROTOCOL
    @Volatile private var listeningChangedElapsed = 0L
    @Volatile private var forceTexture = false
    @Volatile private var wantVisible: Boolean? = null
    @Volatile private var visibleReason = "resumed"
    @Volatile private var visibleSent: Boolean? = null
    @Volatile private var visibleSentReason: String? = null
    @Volatile private var displayModeState = DisplayModeState()

    private val started = AtomicBoolean(false)
    private val stopped = AtomicBoolean(false)
    private val rediscover = AtomicBoolean(false)
    private val resyncPings = AtomicBoolean(false)
    private val dropIncoming = AtomicBoolean(false)
    private val needReset = AtomicBoolean(false)
    private val helloSent = AtomicBoolean(false)
    private val setIds = AtomicInteger(0)
    private val pingIds = AtomicInteger(0)
    private val pingNanos = ConcurrentHashMap<Int, Long>()
    private val cadenceGeneration = AtomicInteger(0)
    @Volatile private var lastRx = 0L

    private val inbound = ArrayBlockingQueue<Inbound>(64)
    private val header = FrameHeader()
    private val jitter = JitterBuffer()
    private val stream = StreamSwitch()
    private val clock = ClockSync()
    private val hubClock = HubClock()
    private val vsyncAligner = VsyncAligner { display().refreshHz }
    private val cadence = Cadence()
    private val ahead = DecodeAhead()
    private val drift = DriftWatch()
    private val failures = FailureWindow()
    private val lateWindow = PercentileWindow(256)

    // Real display timing from MediaCodec.OnFrameRenderedListener (API 23+): when each frame actually
    // reached the screen versus when it was asked for. Vendors that never call back leave these empty.
    private val renderedLate = PercentileWindow(256)
    private val renderedCount = java.util.concurrent.atomic.AtomicLong()
    private val renderedLateFrames = java.util.concurrent.atomic.AtomicLong()
    private val intendLock = Any()
    private val intendMedia = LongArray(64)
    private val intendNs = LongArray(64)
    private val intendEpoch = IntArray(64)
    private val intendShow = LongArray(64)
    private val intendW = IntArray(64)
    private val intendH = IntArray(64)
    private val intendGeneration = IntArray(64)
    private val intendPeriodNs = LongArray(64)
    private val intendCodec = Array(64) { "" }
    private var intendPos = 0
    private var heldMedia = 0L
    private val shownLock = Any()
    private var releasedShown: DisplayedFrame? = null
    private var renderedShown: DisplayedFrame? = null
    private val renderThread by lazy { android.os.HandlerThread("VisualizerRendered").also { it.start() } }
    private val renderHandler by lazy { android.os.Handler(renderThread.looper) }
    private val onRendered = MediaCodec.OnFrameRenderedListener { _, mediaUs, systemNano ->
        var wanted = 0L
        var epoch = 0
        var show = 0L
        var w = 0
        var h = 0
        var generation = 0
        var contentPeriodNs = 0L
        var codecShown = ""
        synchronized(intendLock) {
            for (i in intendMedia.indices) if (intendMedia[i] == mediaUs && intendNs[i] != 0L) {
                wanted = intendNs[i]
                epoch = intendEpoch[i]
                show = intendShow[i]
                w = intendW[i]
                h = intendH[i]
                generation = intendGeneration[i]
                contentPeriodNs = intendPeriodNs[i]
                codecShown = intendCodec[i]
                intendNs[i] = 0L
                break
            }
        }
        if (wanted != 0L) {
            val lateUs = (systemNano - wanted) / 1_000
            renderedLate.add(lateUs / 1_000.0)
            renderedCount.incrementAndGet()
            if (contentPeriodNs > 0L && lateUs > contentPeriodNs / 1_000L) renderedLateFrames.incrementAndGet()
            cadence.note(systemNano, epoch, generation, contentPeriodNs, vsyncAligner.periodNs())
            rememberRendered(
                DisplayedFrame(epoch, mediaUs, show, wallUsForNano(systemNano), "rendered", w, h, codecShown),
            )
        }
    }

    private fun intend(
        mediaUs: Long,
        renderNs: Long,
        epoch: Int,
        showUs: Long,
        w: Int,
        h: Int,
        contentPeriodNs: Long,
        codecShown: String,
    ) = synchronized(intendLock) {
        intendMedia[intendPos] = mediaUs
        intendNs[intendPos] = renderNs
        intendEpoch[intendPos] = epoch
        intendShow[intendPos] = showUs
        intendW[intendPos] = w
        intendH[intendPos] = h
        intendGeneration[intendPos] = cadenceGeneration.get()
        intendPeriodNs[intendPos] = contentPeriodNs
        intendCodec[intendPos] = codecShown
        intendPos = (intendPos + 1) % intendMedia.size
    }
    private val plan = ReleasePlan()

    private val knownDecoders by lazy { Capabilities.decoders() }
    private val networkName by lazy { Capabilities.network(app) }

    private var codec: MediaCodec? = null
    private var runningEpoch = -1
    private var mime = "video/avc"
    private var codecName = "h264"
    private var width = 0
    private var height = 0
    private var fps = 30
    private var maxInput = 1 shl 20
    private var csd0: ByteArray? = null
    private var csd1: ByteArray? = null
    private var decoderName = ""
    private var shownThisEpoch = false
    private var lastShowElapsed = 0L
    private var createdOnce = false
    private var pickedFor = ""
    private var pickedName: String? = null
    private var held = -1
    private var heldShow = 0L
    private var heldEpoch = 0
    private var heldW = 0
    private var heldH = 0
    private var heldCodec = ""
    private var dropBefore = Long.MIN_VALUE
    private var lastStatsAt = 0L
    private var gotShow = 0L
    private var gotQueued = 0L
    private var gotEpoch = 0
    private var gotW = 0
    private var gotH = 0
    private var gotCodec = ""
    private var lastShownEpoch = -1
    private var savedShowing: String? = null
    private var adaptiveConfigured = false
    private var adaptiveMaxW = 0
    private var adaptiveMaxH = 0
    private var cachedPanelW = 0
    private var cachedPanelH = 0
    private var adaptiveProbeKey = ""
    private var adaptiveProbe = false
    private var lastSetupMs = 0
    private var switchLogged = true
    private var switchToEpoch = -1
    private var switchFromDesc = ""
    private var switchToDesc = ""
    private var switchAdaptive = false
    private var switchGapMs: Int? = null
    private var activeKnobs = DecoderKnobs()
    private val knobsByEpoch = HashMap<Int, DecoderKnobs>()
    private var lastApplied = AppliedDecoderOpts("surface", true, false, null, null, 0, "")
    private val stamps = RenderStampMap()
    private val switching = AtomicBoolean(false)
    private val checkSlot = AtomicBoolean(false)
    @Volatile private var pendingCheck: DecodeCheckRequest? = null
    @Volatile private var activeCheck: ActiveCheck? = null

    private var received = 0L
    private var decoded = 0L
    private var shown = 0L
    private var droppedLate = 0L
    private var seqGap = 0L
    private var resets = 0

    private val inflightMedia = LongArray(128)
    private val inflightShow = LongArray(128)
    private val inflightQueued = LongArray(128)
    private val inflightEpoch = IntArray(128)
    private val inflightW = IntArray(128)
    private val inflightH = IntArray(128)
    private val inflightCodec = Array(128) { "" }
    private val inflightUsed = BooleanArray(128)
    private var inflightCursor = 0

    fun start() {
        if (stopped.get() || !started.compareAndSet(false, true)) return
        runCatching { display() }.getOrNull()?.let {
            reportDisplayMode(DisplayModeState(it.width, it.height, it.refreshHz, false))
        }
        decodeThread.start()
        net.launch { mainLoop() }
    }

    /**
     * `true` once this activity is resumed and a frame (or the idle picture) is on screen.
     * `false` is sent at once. The same visible/reason pair is not sent twice.
     */
    fun setVisible(visible: Boolean, reason: String) {
        wantVisible = visible
        visibleReason = reason.ifBlank { if (visible) "resumed" else "stopped" }
        if (visible) considerVisible() else dispatchVisible()
    }

    fun listeningAgeMs(now: Long = SystemClock.elapsedRealtime()): Long {
        val at = listeningChangedElapsed
        if (at == 0L) return Long.MAX_VALUE
        return (now - at).coerceAtLeast(0)
    }

    /** Activity extra `--ez texture true`. Stays on until the activity says otherwise. */
    fun setForceTexture(on: Boolean) {
        forceTexture = on
        publishOutputMode(activeKnobs)
    }

    fun reportDisplayMode(state: DisplayModeState) {
        displayModeState = state
        vsyncAligner.updateRefreshRate(state.refreshHz)
    }

    fun stop(sendShowingFalse: Boolean) {
        if (!stopped.compareAndSet(false, true)) return
        vsyncAligner.stop()
        if (sendShowingFalse) {
            runCatching {
                val body = JSONObject()
                    .put("type", "set")
                    .put("id", setIds.incrementAndGet())
                    .put("values", JSONObject().put("showing", false))
                socket?.send(body.toString())
            }
        }
        runCatching { socket?.close(1000, "stop") }
        netJob.cancel()
        decodeThread.interrupt()
        if (started.get() && Thread.currentThread() !== decodeThread) {
            runCatching { decodeThread.join(500) }
        }
        netExec.shutdown()
        runCatching { if (renderHandlerReady) renderThread.quitSafely() }
    }

    private val renderHandlerReady: Boolean get() = renderThreadStarted
    @Volatile private var renderThreadStarted = false

    /** Ask the running session to prefer this hub and connect again. */
    fun useHub(hub: String?) {
        // The hub fires its own open event right after the button turns the switch on: same hub, keep the socket.
        if (hub != null && hub.trimEnd('/') == currentHub.trimEnd('/') && socket != null) return
        openHubOverride = hub
        rediscover.set(true)
        runCatching { socket?.close(1000, "reopen") }
    }

    fun attachSurface(next: Surface) {
        surface = next
    }

    /**
     * Called from surfaceDestroyed. The surface must not be rendered into after that callback
     * returns (Android 7's software renderer aborts the process if it is), so wait until the decode
     * thread has noticed and released its codec.
     */
    fun detachSurface(which: Surface? = null) {
        if (which != null && surface != null && surface !== which) return
        surface = null
        if (!started.get() || stopped.get() || !decodeThread.isAlive || Thread.currentThread() === decodeThread) return
        val deadline = SystemClock.elapsedRealtime() + 500
        while (appliedSurface != null && decodeThread.isAlive && SystemClock.elapsedRealtime() < deadline) {
            try {
                Thread.sleep(2)
            } catch (_: InterruptedException) {
                return
            }
        }
    }

    /** Returns the set id, or -1 when the socket is not up and the message was not sent. */
    fun sendSet(values: JSONObject): Int {
        val ws = socket ?: return -1
        val id = setIds.incrementAndGet()
        val body = JSONObject().put("type", "set").put("id", id).put("values", values)
        return if (ws.send(body.toString())) id else -1
    }

    fun showingEntity(): String {
        val known = _hubState.value?.optJSONObject("ha")?.optString("showing")?.ifBlank { null }
        return known ?: roomShowingEntity(room)
    }

    fun presetName(): String? {
        val id = _settings.value.preset
        val named = _hubState.value?.optString("preset_name")?.ifBlank { null }
        if (named != null) return named
        return _options.value?.presets?.firstOrNull { it.id == id }?.name
    }

    private suspend fun mainLoop() {
        var hub: String? = null
        var failuresInARow = 0
        var attempt = 0
        while (!stopped.get() && net.isActive) {
            try {
                if (hub == null || rediscover.compareAndSet(true, false)) {
                    setStatus(VizStatus.Locating)
                    when (val found = locator.locate(openHubOverride)) {
                        is LocateResult.Found -> hub = found.base
                        LocateResult.ProtocolTooNew -> {
                            setStatus(VizStatus.UpdateNeeded)
                            delay(30_000)
                            continue
                        }
                        LocateResult.None -> {
                            setStatus(VizStatus.Unreachable("no hub answered"))
                            delay(backoffMs(attempt, Random.nextDouble()))
                            attempt++
                            continue
                        }
                    }
                }
                val base = hub ?: continue
                currentHub = base
                _hub.value = base
                setStatus(VizStatus.Connecting(base))
                val end = runSocket(base)
                connected = false
                if (stopped.get()) return
                val plan = forced.also { forced = null } ?: planClose(end.code)
                if (end.sawConfig) {
                    failuresInARow = 0
                    attempt = 0 // a session that got as far as config starts the backoff over (0.5 s first)
                } else {
                    failuresInARow++
                }
                when (plan) {
                    ClosePlan.LEAVE -> {
                        onLeaveMain()
                        return
                    }
                    ClosePlan.UPDATE -> if (helloProtocol > 1) {
                        // A hub that does not speak this protocol: try the next lower one (4, then 3, then 2, then 1).
                        val next = refusedHelloProtocol(helloProtocol)
                        Log.i(TAG, "hub refused protocol $helloProtocol, retrying with $next")
                        helloProtocol = next
                        delay(200)
                    } else {
                        setStatus(VizStatus.UpdateNeeded)
                        delay(30_000)
                    }
                    ClosePlan.UNKNOWN_ROOM -> {
                        setStatus(VizStatus.UnknownRoom(room))
                        delay(30_000)
                    }
                    ClosePlan.BAD_HELLO -> {
                        helloProtocol = retryHelloProtocol(helloProtocol)
                        setStatus(VizStatus.Reconnecting("hello rejected"))
                        if (failuresInARow >= 3) {
                            hub = null
                            failuresInARow = 0
                        }
                        delay(backoffMs(attempt, Random.nextDouble()))
                        attempt++
                    }
                    ClosePlan.RECONNECT -> {
                        setStatus(VizStatus.Reconnecting(end.reason.ifBlank { "disconnected" }))
                        if (failuresInARow >= 3) {
                            hub = null
                            failuresInARow = 0
                        }
                        delay(backoffMs(attempt, Random.nextDouble()))
                        attempt++
                    }
                }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                Log.w(TAG, "cycle", e)
                connected = false
                setStatus(VizStatus.Reconnecting(e.message ?: "error"))
                delay(backoffMs(attempt, Random.nextDouble()))
                attempt++
            }
        }
    }

    private data class End(val code: Int, val reason: String, val sawConfig: Boolean)

    private suspend fun runSocket(base: String): End {
        val end = CompletableDeferred<End>()
        val saw = AtomicBoolean(false)
        helloSent.set(false)
        // A new socket is a new hub session: it has not heard our visible state yet, so the
        // "same pair is not sent twice" rule must start over (a hub restart otherwise saw no
        // `visible` from a TV that was on screen and switched it off).
        synchronized(this) {
            visibleSent = null
            visibleSentReason = null
        }
        val url = streamUrl(base, room, helloProtocol)
        val request = Request.Builder().url(url).header("User-Agent", "tv-visualizer/0.1").build()
        lateinit var ws: WebSocket
        ws = wsClient.newWebSocket(request, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                lastRx = System.currentTimeMillis()
                connected = true
                socket = webSocket
                try {
                    val facts = try {
                        display()
                    } catch (_: Exception) {
                        DisplayFacts(1920, 1080, 60f, emptyList())
                    }
                    val hello = Capabilities.hello(app, facts, room, helloProtocol, knownDecoders, networkName)
                    webSocket.send(hello.toString())
                    helloSent.set(true)
                    Log.i(TAG, "hello $hello") // capabilities only; no secrets
                    considerVisible()
                } catch (e: Exception) {
                    Log.w(TAG, "hello", e)
                    webSocket.close(1000, "hello")
                }
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                lastRx = System.currentTimeMillis()
                handleText(webSocket, text, saw)
            }

            override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
                lastRx = System.currentTimeMillis()
                enqueue(Inbound.Frame(bytes.toByteArray()))
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                end.complete(End(code, reason, saw.get()))
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                end.complete(End(1006, t.message ?: "failure", saw.get()))
            }
        })
        socket = ws
        return try {
            kotlinx.coroutines.coroutineScope {
                val pings = launch { pingLoop(ws) }
                val quiet = launch { silenceLoop(ws) }
                try {
                    end.await()
                } finally {
                    pings.cancel()
                    quiet.cancel()
                }
            }
        } finally {
            connected = false
            needReset.set(true)
            pingNanos.clear()
            if (socket === ws) socket = null
            runCatching { ws.close(1000, "end") }
            runCatching { ws.cancel() }
        }
    }

    private suspend fun pingLoop(ws: WebSocket) {
        val schedule = PingSchedule()
        while (!helloSent.get() && !stopped.get()) delay(20)
        schedule.start(System.currentTimeMillis())
        while (!stopped.get() && socket === ws) {
            if (resyncPings.compareAndSet(true, false)) schedule.resync(System.currentTimeMillis())
            val now = System.currentTimeMillis()
            if (schedule.due(now)) {
                val t0 = System.currentTimeMillis() * 1000
                val id = pingIds.incrementAndGet()
                val body = JSONObject().put("type", "ping").put("id", id).put("t0", t0)
                if (pingNanos.size >= 32) pingNanos.clear()
                pingNanos[id] = System.nanoTime()
                if (!ws.send(body.toString())) pingNanos.remove(id)
                schedule.markSent(System.currentTimeMillis())
            }
            val wait = (schedule.nextAtMs - System.currentTimeMillis()).coerceIn(20, 500)
            delay(wait)
        }
    }

    private suspend fun silenceLoop(ws: WebSocket) {
        while (!helloSent.get() && !stopped.get()) delay(50)
        while (!stopped.get() && socket === ws) {
            delay(1_000)
            if (System.currentTimeMillis() - lastRx > 6_000) {
                Log.i(TAG, "silent, reconnecting")
                ws.close(1000, "silent")
                return
            }
        }
    }

    private fun handleText(ws: WebSocket, text: String, sawConfig: AtomicBoolean) {
        val o = try {
            JSONObject(text)
        } catch (_: Exception) {
            return
        }
        when (o.optString("type")) {
            "config" -> {
                sawConfig.set(true)
                enqueue(Inbound.Config(o))
            }
            "proof_request" -> sendDisplayed(ws, if (o.has("id")) o.optLong("id") else 0L)
            "decode_check_request" -> onDecodeCheckRequest(ws, o)
            "settings" -> {
                val values = o.optJSONObject("values") ?: JSONObject()
                _settings.value = parseSettings(values)
            }
            "options" -> _options.value = parseOptions(o)
            "state" -> {
                _hubState.value = o
                hubPlayback = o.optString("status")
                _playback.value = hubPlayback
                applyListening(parseListening(o.optJSONObject("listening")))
                o.optJSONObject("ha")?.optString("showing")?.ifBlank { null }?.let { rememberShowing(it) }
                if (connected) {
                    setStatus(mergeStatus(_status.value, hubPlayback, true, shownThisEpoch, currentHub))
                }
                considerVisible()
            }
            "pong" -> {
                val receiveNano = System.nanoTime()
                clock.add(o.optLong("t0"), o.optLong("t1"), o.optLong("t2"), System.currentTimeMillis() * 1000, receiveNano)
                pingNanos.remove(o.optInt("id"))?.let { sendNano ->
                    hubClock.add(o.optLong("t1"), o.optLong("t2"), sendNano, receiveNano)
                }
            }
            "set_result" -> {
                Log.i(TAG, "set_result $o")
                _setResults.tryEmit(
                    SetResult(
                        id = o.optInt("id"),
                        ok = o.optBoolean("ok"),
                        error = o.optString("error").ifBlank { null },
                        localOnly = o.optBoolean("local_only"),
                    )
                )
            }
            "stop" -> {
                val reason = o.optString("reason")
                val plan = planStop(reason)
                if (plan == ClosePlan.LEAVE) forced = ClosePlan.LEAVE
                ws.close(1000, reason.ifBlank { "stop" })
            }
            "error" -> {
                when (o.optString("code")) {
                    "unsupported_protocol" -> forced = ClosePlan.UPDATE
                    "unknown_room" -> forced = ClosePlan.UNKNOWN_ROOM
                }
                ws.close(1000, o.optString("code").ifBlank { "error" })
            }
        }
    }

    private fun decodeLoop() {
        android.os.Process.setThreadPriority(android.os.Process.THREAD_PRIORITY_DISPLAY)
        try {
            while (!stopped.get() && !Thread.currentThread().isInterrupted) {
                try {
                    pump()
                } catch (_: InterruptedException) {
                    break
                } catch (e: Exception) {
                    failCodec(e)
                }
            }
        } finally {
            releaseCodec()
        }
    }

    private fun pump() {
        val s = surface
        if (s !== appliedSurface) {
            releaseCodec() // first: detachSurface() waits for appliedSurface to change
            appliedSurface = s
        }
        val requested = pendingCheck
        if (requested != null && activeCheck == null) {
            pendingCheck = null
            startCheck(requested)
        }
        watchCheck()
        if (dropIncoming.compareAndSet(true, false)) {
            inbound.clear()
            jitter.armWaitKey()
            val extra = overflowConfig
            overflowConfig = null
            if (extra != null) onInboundConfig(extra)
        }
        var n = 0
        while (n < 8) {
            when (val item = inbound.poll() ?: break) {
                is Inbound.Config -> onInboundConfig(item.json)
                is Inbound.Frame -> ingest(item.data)
            }
            n++
        }
        var fed = 0
        while (fed < 4 && feedOne()) fed++
        drainOutputs()
        val now = SystemClock.elapsedRealtime()
        if (lastStatsAt == 0L) lastStatsAt = now
        if (now - lastStatsAt >= 5_000) {
            lastStatsAt = now
            ahead.adapt()
            emitStats()
        }
        // Nothing arrived and nothing went into the decoder: without a codec (or with an output
        // buffer held for later) no MediaCodec call below blocks, so sleep instead of spinning.
        if (n == 0 && fed == 0 && (codec == null || held >= 0)) Thread.sleep(4)
    }

    // How early each frame arrives relative to its show time: tells hub/network lateness from TV lateness.
    private val arrivalLead = PercentileWindow(256)
    private var lateOnArrival = 0L

    private fun ingest(packet: ByteArray) {
        if (!header.parse(packet)) return
        received++
        val sync = clock.best()
        if (sync != null && header.showUs != 0L) {
            val earlyUs = (header.showUs - sync.offsetUs) - System.currentTimeMillis() * 1000
            arrivalLead.add(earlyUs / 1_000.0)
            if (earlyUs < -framePeriodUs()) lateOnArrival++
        }
        val decision = stream.onFrame(header.epoch, header.seq, header.keyframe, header.discontinuity)
        if (decision.clearSchedule) {
            cadenceGeneration.incrementAndGet()
            jitter.clear()
            dropBefore = header.mediaUs
        }
        when (decision.result) {
            IngressResult.DROP_EPOCH -> return
            IngressResult.DROP_GAP -> {
                seqGap++
                return
            }
            IngressResult.DROP_UNTIL_KEY -> return
            IngressResult.ACCEPT -> Unit
        }
        if (header.length(packet) <= 0) return
        if (jitter.waitKey) {
            if (!header.keyframe) return
            jitter.waitKey = false
        }
        val slot = jitter.freeSlot()
        if (slot == null) {
            jitter.armWaitKey()
            return
        }
        slot.seq = header.seq
        slot.mediaUs = header.mediaUs
        slot.showUs = header.showUs
        slot.keyframe = header.keyframe
        slot.discontinuity = header.discontinuity
        slot.epoch = decision.epoch
        slot.bytes = packet
        slot.offset = header.headerLen
        slot.length = packet.size - header.headerLen
        jitter.commit()
    }

    private fun feedOne(): Boolean {
        val slot = jitter.peek() ?: return false
        when (stream.headAction(slot.epoch, runningEpoch)) {
            HeadAction.DROP -> {
                jitter.pop()
                return true
            }
            HeadAction.SWITCH -> {
                val cfg = stream.configFor(slot.epoch) ?: run {
                    jitter.pop()
                    return true
                }
                if (!beginSwitch(cfg)) return false
            }
            HeadAction.FEED -> Unit
        }
        val best = clock.best()
        val nowWall = System.currentTimeMillis() * 1000
        if (!shouldFeed(slot.showUs, best?.offsetUs ?: 0, nowWall, ahead.us, best != null)) return false
        val target = surface
        if (target == null || !target.isValid) return false
        if (!failures.allow(SystemClock.elapsedRealtime())) return false
        val c = ensureCodec() ?: return false
        val index = try {
            c.dequeueInputBuffer(2_000)
        } catch (e: Exception) {
            failCodec(e)
            return false
        }
        if (index < 0) return false
        val buf = c.getInputBuffer(index)
        val bytes = slot.bytes
        if (buf == null || bytes == null) {
            runCatching { c.queueInputBuffer(index, 0, 0, 0, 0) }
            return false
        }
        if (slot.length > buf.capacity()) {
            runCatching { c.queueInputBuffer(index, 0, 0, 0, 0) }
            val bigger = grownMaxInputSize(maxInput, slot.length)
            if (bigger > maxInput) {
                maxInput = bigger
                releaseCodec()
            } else {
                jitter.pop()
                Log.w(TAG, "frame ${slot.length} exceeds input cap")
            }
            return false
        }
        buf.clear()
        buf.put(bytes, slot.offset, slot.length)
        val flags = if (slot.keyframe) MediaCodec.BUFFER_FLAG_KEY_FRAME else 0
        try {
            c.queueInputBuffer(index, 0, slot.length, slot.mediaUs, flags)
        } catch (e: Exception) {
            failCodec(e)
            return false
        }
        remember(slot.mediaUs, slot.showUs, System.nanoTime())
        jitter.pop()
        return true
    }

    private fun drainOutputs() {
        val c = codec ?: return
        if (held >= 0) {
            if (!finishOutput(c, held, heldShow, heldMedia, fromHold = true)) return
            held = -1
        }
        val info = MediaCodec.BufferInfo()
        repeat(6) {
            val index = try {
                c.dequeueOutputBuffer(info, 2_000)
            } catch (e: Exception) {
                failCodec(e)
                return
            }
            when {
                index == MediaCodec.INFO_TRY_AGAIN_LATER -> return
                index < 0 -> return@repeat
                else -> {
                    val media = info.presentationTimeUs
                    val known = takeInflight(media)
                    val show = if (known) gotShow else 0L
                    val queued = if (known) gotQueued else 0L
                    if (queued != 0L) {
                        val latencyUs = (System.nanoTime() - queued) / 1_000
                        ahead.addLatency(latencyUs)
                        decodeLatency.add(latencyUs.toDouble())
                    }
                    decoded++
                    if (dropBefore != Long.MIN_VALUE && media < dropBefore) {
                        try {
                            c.releaseOutputBuffer(index, false)
                        } catch (e: Exception) {
                            failCodec(e)
                            return
                        }
                        return@repeat
                    }
                    if (dropBefore != Long.MIN_VALUE && media >= dropBefore) dropBefore = Long.MIN_VALUE
                    if (!finishOutput(c, index, show, media, fromHold = false)) return
                }
            }
        }
    }

    /** False means the caller should stop draining (the buffer is held, or the codec died). */
    private fun finishOutput(c: MediaCodec, index: Int, show: Long, media: Long, fromHold: Boolean): Boolean {
        val best = clock.best()
        val nowWall = System.currentTimeMillis() * 1000
        val nowNano = System.nanoTime()
        val since = if (lastShowElapsed == 0L) Long.MAX_VALUE else (SystemClock.elapsedRealtime() - lastShowElapsed) * 1000
        val idealRenderNs = if (show == 0L) null else hubClock.hubToNano(show, nowNano) ?: clock.renderNs(show)
        planReleaseNano(
            plan,
            show,
            idealRenderNs,
            nowNano,
            framePeriodUs(),
            since,
        )
        if (plan.kind == ReleasePlan.HOLD) {
            if (!fromHold) {
                held = index
                heldShow = show
                heldMedia = media
                heldEpoch = gotEpoch
                heldW = gotW
                heldH = gotH
                heldCodec = gotCodec
            }
            return false
        }
        val shownEpoch = if (fromHold) heldEpoch else gotEpoch
        val shownW = if (fromHold) heldW else gotW
        val shownH = if (fromHold) heldH else gotH
        val shownCodec = if (fromHold) heldCodec else gotCodec
        val shownFps = stream.configFor(shownEpoch)?.fps ?: fps
        val shownPeriodNs = 1_000_000_000L / shownFps.coerceAtLeast(1)
        try {
            when (plan.kind) {
                ReleasePlan.DROP -> {
                    c.releaseOutputBuffer(index, false)
                    droppedLate++
                }
                ReleasePlan.NOW -> {
                    val at = System.currentTimeMillis() * 1000
                    // An explicit timestamp (not `true`) is what SurfaceTexture.getTimestamp reports,
                    // so a decode check can map the captured frame back to media_us.
                    val renderNs = if (nowNano == 0L) 1L else nowNano
                    stamps.put(renderNs, media, shownEpoch)
                    intend(media, renderNs, shownEpoch, show, shownW, shownH, shownPeriodNs, shownCodec)
                    c.releaseOutputBuffer(index, renderNs)
                    noteShown(0, shownEpoch, media, show, at, shownW, shownH, shownCodec)
                }
                else -> {
                    val alignedNs = vsyncAligner.align(plan.renderNs)
                    val renderNs = if (alignedNs == 0L) 1L else alignedNs
                    val at = wallUsForNano(renderNs)
                    stamps.put(renderNs, media, shownEpoch)
                    intend(media, renderNs, shownEpoch, show, shownW, shownH, shownPeriodNs, shownCodec)
                    c.releaseOutputBuffer(index, renderNs)
                    val late = ((nowNano - renderNs) / 1_000_000L).coerceAtLeast(0)
                    noteShown(late, shownEpoch, media, show, at, shownW, shownH, shownCodec)
                }
            }
        } catch (e: Exception) {
            failCodec(e)
            return false
        }
        if (best != null && show != 0L && drift.note(earlyUs(show, best.offsetUs, nowWall))) {
            resyncPings.set(true)
        }
        return true
    }

    private fun noteShown(
        lateMs: Long,
        epoch: Int,
        mediaUs: Long,
        showUs: Long,
        atUs: Long,
        w: Int,
        h: Int,
        codecShown: String,
    ) {
        val now = SystemClock.elapsedRealtime()
        if (!switchLogged && lastShownEpoch >= 0 && epoch != lastShownEpoch && epoch == switchToEpoch) {
            val gap = (now - lastShowElapsed).toInt().coerceAtLeast(0)
            switchGapMs = gap
            switchLogged = true
            Log.i(
                TAG,
                "epoch switch $lastShownEpoch->$epoch $switchFromDesc -> $switchToDesc " +
                    "setup_ms=$lastSetupMs switch_gap_ms=$gap adaptive=$switchAdaptive",
            )
        }
        lastShownEpoch = epoch
        shown++
        shownThisEpoch = true
        lastShowElapsed = now
        lateWindow.add(lateMs.toDouble())
        rememberReleased(DisplayedFrame(epoch, mediaUs, showUs, atUs, "released", w, h, codecShown))
        if (failures.count() > 0) failures.success()
        if (!connected) return
        val next = if (_status.value is VizStatus.DecoderFailed) {
            VizStatus.Playing
        } else {
            mergeStatus(_status.value, hubPlayback.ifBlank { "playing" }, true, true, currentHub)
        }
        setStatus(next)
        considerVisible()
    }

    private fun ensureCodec(): MediaCodec? {
        codec?.let { return it }
        val target = surface ?: return null
        if (!target.isValid || width <= 0) return null
        if (!failures.allow(SystemClock.elapsedRealtime())) return null
        val name = pickDecoder()
        val started = SystemClock.elapsedRealtime()
        val created = createDecoder(name) ?: return null
        val adaptive = activeKnobs.adaptive && supportsAdaptive(name ?: runCatching { created.name }.getOrNull())
        if (!configureAndStart(created, target, adaptive)) {
            runCatching { created.release() }
            if (!adaptive) return null
            adaptiveProbe = false
            val plain = createDecoder(name) ?: return null
            if (!configureAndStart(plain, target, false)) {
                runCatching { plain.release() }
                return null
            }
            finishCodec(plain, name, started)
            return plain
        }
        finishCodec(created, name, started)
        return created
    }

    private fun createDecoder(name: String?): MediaCodec? {
        return try {
            if (name != null) MediaCodec.createByCodecName(name) else MediaCodec.createDecoderByType(mime)
        } catch (_: Exception) {
            try {
                MediaCodec.createDecoderByType(mime)
            } catch (e2: Exception) {
                failCodec(e2)
                null
            }
        }
    }

    /** False leaves [created] unreleased so the caller can try again without the adaptive keys. */
    private fun configureAndStart(created: MediaCodec, target: Surface, adaptive: Boolean): Boolean {
        try {
            val format = MediaFormat.createVideoFormat(mime, width, height)
            csd0?.let { format.setByteBuffer("csd-0", ByteBuffer.wrap(it)) }
            csd1?.let { format.setByteBuffer("csd-1", ByteBuffer.wrap(it)) }
            val maxW = adaptiveCap(width, decoderMax(true), panelCap(true))
            val maxH = adaptiveCap(height, decoderMax(false), panelCap(false))
            if (adaptive) {
                adaptiveMaxW = maxW
                adaptiveMaxH = maxH
            }
            val computed = if (adaptive) maxOf(maxInput, initialMaxInputSize(maxW, maxH)) else maxInput
            val (entries, applied) = decoderFormatEntries(
                knobs = activeKnobs.copy(view = _outputMode.value),
                sdk = Build.VERSION.SDK_INT,
                adaptiveWanted = adaptive,
                adaptiveMaxW = maxW,
                adaptiveMaxH = maxH,
                computedMaxInput = computed,
            )
            for (entry in entries) format.setInteger(entry.key, entry.value)
            val input = applied.maxInput
            lastApplied = applied
            created.configure(format, target, null, 0)
            runCatching { created.setOnFrameRenderedListener(onRendered, renderHandler); renderThreadStarted = true }
            created.start()
            vsyncAligner.start()
            maxInput = input
            adaptiveConfigured = adaptive
            return true
        } catch (e: Exception) {
            if (!adaptive) failCodec(e)
            return false
        }
    }

    private fun finishCodec(created: MediaCodec, name: String?, started: Long) {
        lastSetupMs = (SystemClock.elapsedRealtime() - started).toInt()
        // `resets` counts decoder failures only (failCodec). A planned epoch switch, a new surface or a
        // reconnect also re-creates the decoder; the hub must not read those as a TV in trouble.
        createdOnce = true
        codec = created
        decoderName = runCatching { created.name }.getOrNull()?.ifBlank { null } ?: name ?: mime
        lastApplied = lastApplied.copy(name = decoderName, view = _outputMode.value)
        Log.i(TAG, "decoder $decoderName")
        Log.i(TAG, "decoder_opts ${appliedOptsText(lastApplied)}")
    }

    private fun pickDecoder(): String? {
        val forced = activeKnobs.name
        if (!forced.isNullOrBlank()) return forced
        val key = "$mime:$width:$height"
        if (key == pickedFor) return pickedName
        pickedFor = key
        pickedName = try {
            Capabilities.pick(mime, width, height, knownDecoders)
        } catch (_: Exception) {
            null
        }
        return pickedName
    }

    private fun onInboundConfig(o: JSONObject) {
        val knobs = parseDecoderKnobsText(o.optJSONObject("decoder")?.toString())
        val cfg = epochConfig(o)
        _contentFps.value = cfg.fps
        knobsByEpoch[cfg.epoch] = knobs
        while (knobsByEpoch.size > 6) {
            val eldest = knobsByEpoch.keys.first()
            if (eldest == cfg.epoch) break
            knobsByEpoch.remove(eldest)
        }
        val reconnect = needReset.compareAndSet(true, false)
        when (stream.onConfig(cfg, codec != null, reconnect, helloProtocol)) {
            ConfigEffect.IGNORE -> Unit
            ConfigEffect.SEAMLESS -> {
                Log.i(TAG, "config epoch=${cfg.epoch} codec=${cfg.codec} ${cfg.width}x${cfg.height} fps=${cfg.fps} (held)")
            }
            ConfigEffect.RESET -> applyReset(cfg)
        }
    }

    private fun applyReset(cfg: EpochConfig) {
        cadenceGeneration.incrementAndGet()
        adopt(cfg)
        adaptiveConfigured = false
        shownThisEpoch = false
        jitter.clear()
        clearInflight()
        releaseCodec()
        _videoSize.value = cfg.width to cfg.height
        Log.i(TAG, "config epoch=${cfg.epoch} codec=${cfg.codec} ${cfg.width}x${cfg.height} fps=${cfg.fps}")
        if (connected && _status.value !is VizStatus.DecoderFailed && _status.value !is VizStatus.UpdateNeeded) {
            val playback = hubPlayback.ifBlank { "starting" }
            setStatus(mergeStatus(VizStatus.Waiting(currentHub, "Starting"), playback, true, false, currentHub))
        }
    }

    /**
     * The head of the jitter buffer belongs to a newer epoch. Same-mime size changes keep a
     * decoder that was configured for adaptive playback; anything else is released and created again.
     */
    private fun beginSwitch(cfg: EpochConfig): Boolean {
        switching.set(true)
        return try {
            beginSwitchBody(cfg)
        } finally {
            switching.set(false)
        }
    }

    private fun beginSwitchBody(cfg: EpochConfig): Boolean {
        val fromCodec = codecName
        val fromW = width
        val fromH = height
        val adapt = canAdapt(cfg)
        if (adapt) {
            val keepInput = maxInput
            adopt(cfg)
            maxInput = maxOf(maxInput, keepInput)
            lastSetupMs = 0
        } else {
            releaseCodec()
            adaptiveConfigured = false
            adopt(cfg)
        }
        stream.onSwitched(cfg.epoch)
        _videoSize.value = width to height
        switchFromDesc = "$fromCodec ${fromW}x$fromH"
        switchToDesc = "${cfg.codec} ${cfg.width}x${cfg.height}"
        switchToEpoch = cfg.epoch
        switchAdaptive = adapt
        switchLogged = false
        if (adapt) return true
        return ensureCodec() != null
    }

    private fun canAdapt(cfg: EpochConfig): Boolean {
        if (activeCheck != null) return false
        val next = knobsByEpoch[cfg.epoch] ?: activeKnobs
        if (!next.adaptive) return false
        if (viewWouldChange(next)) return false
        if (codec == null || !adaptiveConfigured) return false
        if (!cfg.mime.equals(mime, ignoreCase = true)) return false
        if (cfg.width > adaptiveMaxW || cfg.height > adaptiveMaxH) return false
        return cfg.width > 0 && cfg.height > 0
    }

    private fun adopt(cfg: EpochConfig) {
        runningEpoch = cfg.epoch
        codecName = cfg.codec
        mime = cfg.mime
        width = cfg.width
        height = cfg.height
        fps = cfg.fps
        maxInput = initialMaxInputSize(width, height)
        csd0 = cfg.csd0
        csd1 = cfg.csd1
        pickedFor = ""
        activeKnobs = knobsByEpoch[cfg.epoch] ?: activeKnobs
        publishOutputMode(activeKnobs)
    }

    private fun epochConfig(o: JSONObject): EpochConfig {
        val codec = o.optString("codec").ifBlank { "h264" }
        val mimeName = o.optString("mime").ifBlank { if (codec == "hevc") "video/hevc" else "video/avc" }
        return EpochConfig(
            epoch = o.optInt("epoch"),
            codec = codec,
            mime = mimeName,
            width = o.optInt("width", 1920).coerceAtLeast(1),
            height = o.optInt("height", 1080).coerceAtLeast(1),
            fps = o.optInt("fps", 30).coerceAtLeast(1),
            protocol = if (o.has("protocol")) o.optInt("protocol") else 2,
            csd0 = decodeCsd(o, 0),
            csd1 = decodeCsd(o, 1),
        )
    }

    private fun failCodec(e: Exception) {
        Log.w(TAG, "codec", e)
        releaseCodec()
        stream.requireKey()
        jitter.armWaitKey()
        resets++
        val now = SystemClock.elapsedRealtime()
        if (failures.record(now)) {
            setStatus(VizStatus.DecoderFailed(e.javaClass.simpleName ?: "codec"))
            Log.i(TAG, "decoder failed, retrying in 10s")
        }
    }

    private fun releaseCodec() {
        val check = activeCheck
        val pending = pendingCheck
        activeCheck = null
        pendingCheck = null
        held = -1
        if (!switchLogged) switchAdaptive = false
        val c = codec
        codec = null
        adaptiveConfigured = false
        if (c != null) vsyncAligner.stop()
        // Stop the codec before freeing a capture surface it might still be drawing to.
        if (c != null) {
            try {
                c.stop()
            } catch (_: Exception) {
            }
            try {
                c.release()
            } catch (_: Exception) {
            }
        }
        check?.capture?.release()
        val id = check?.request?.id ?: pending?.id
        if (id != null) {
            sendDecodeError(socket, id, if (switching.get()) "busy" else "no_frames")
            checkSlot.set(false)
        }
        stamps.clear()
        clearInflight()
    }

    private fun emitStats() {
        val best = clock.best()
        // Prefer the real on-screen lateness when the device reports it; otherwise lateness at release.
        val real = renderedCount.get() > 0
        val src = if (real) renderedLate else lateWindow
        val p50 = src.percentile(0.50)?.toInt() ?: 0
        val p95 = src.percentile(0.95)?.toInt() ?: 0
        val p99 = src.percentile(0.99)?.toInt() ?: 0
        val minLate = src.percentile(0.0)?.toInt() ?: 0
        val d50 = aheadPercentile(0.50)
        val d95 = aheadPercentile(0.95)
        val cadenceSnap = cadence.snapshotAndResetPeriod()
        val vsyncNs = cadenceSnap.vsyncPeriodNs.takeIf { it > 0L } ?: vsyncAligner.periodNs()
        val perFrame = cadenceSnap.perFrame.takeIf { it > 0 }
            ?: ((framePeriodUs() * 1_000L + vsyncNs / 2L) / vsyncNs).toInt().coerceAtLeast(1)
        val vsyncMs = vsyncNs / 1_000_000.0
        val jitterP95 = arrivalLead.absoluteDeviationPercentile(0.95)?.toInt() ?: 0
        val bufferMs = jitter.spanUs() / 1_000L
        val mode = displayModeState
        val displayMode = java.lang.String.format(
            java.util.Locale.US,
            "%dx%d@%.3f",
            mode.width,
            mode.height,
            mode.refreshHz,
        )
        val snap = StreamStats(
            width = width,
            height = height,
            codec = codecName,
            fps = fps,
            received = received,
            decoded = decoded,
            shown = shown,
            droppedLate = droppedLate,
            lateP50 = p50,
            lateP95 = p95,
            decodeP50 = d50,
            decodeP95 = d95,
            offsetUs = best?.offsetUs ?: 0,
            rttUs = best?.rttUs ?: 0,
            decoder = decoderName,
            queue = jitter.count(),
            seqGapDrops = seqGap,
            resets = resets,
            decoderOpts = appliedOptsText(lastApplied),
        )
        _stats.value = snap
        Log.i(
            TAG,
            "stats w=$width h=$height codec=$codecName recv=$received dec=$decoded shown=$shown " +
                "late_drop=$droppedLate late_p50=$p50 late_p95=$p95 dec_p95=$d95 " +
                "offset_us=${snap.offsetUs} rtt_us=${snap.rttUs} queue=${snap.queue} " +
                "dec_p50=$d50 gap=$seqGap resets=$resets late_src=${if (real) "rendered" else "release"} " +
                "rendered=${renderedCount.get()} rendered_late=${renderedLateFrames.get()} late_p99=$p99 late_min=$minLate " +
                "arrived_late=$lateOnArrival lead_p05=${arrivalLead.percentile(0.05)?.toInt() ?: 0} lead_p50=${arrivalLead.percentile(0.50)?.toInt() ?: 0} " +
                "vsync_ms=${"%.3f".format(java.util.Locale.US, vsyncMs)} per_frame=$perFrame cadence_n=${cadenceSnap.n} " +
                "even=${cadenceSnap.even} short=${cadenceSnap.short} long=${cadenceSnap.long} hitch=${cadenceSnap.hitch} " +
                "display_hz=${mode.refreshHz} display_mode=$displayMode mode_switched=${mode.switched} " +
                "clock_steps=${hubClock.stepCount()} clock_slew_us=${hubClock.slewUs()} jitter_ms_p95=$jitterP95 buffer_ms=$bufferMs",
        )
        val ws = socket ?: return
        val body = JSONObject()
            .put("type", "stats")
            .put("received", received)
            .put("decoded", decoded)
            .put("shown", shown)
            .put("dropped_late", droppedLate)
            .put("late_ms_p50", p50)
            .put("late_ms_p95", p95)
            .put("offset_us", snap.offsetUs)
            .put("rtt_us", snap.rttUs)
            .put("decoder", decoderName)
            .put("queue", snap.queue)
            .put("resets", resets)
            .put("decoder_failed", _status.value is VizStatus.DecoderFailed)
            .put("decode_ms_p50", d50)
            .put("decode_ms_p95", d95)
            .put("rendered", renderedCount.get())
            .put("rendered_late", renderedLateFrames.get())
            .put("width", width)
            .put("height", height)
            .put("codec", codecName)
            .put(
                "present",
                JSONObject()
                    .put("vsync_ms", vsyncMs)
                    .put("per_frame", perFrame)
                    .put("n", cadenceSnap.n)
                    .put("even", cadenceSnap.even)
                    .put("short", cadenceSnap.short)
                    .put("long", cadenceSnap.long)
                    .put("hitch", cadenceSnap.hitch)
                    .put("total_n", cadenceSnap.totalN)
                    .put("total_uneven", cadenceSnap.totalUneven),
            )
            .put("display_hz", mode.refreshHz.toDouble())
            .put("display_mode", displayMode)
            .put("mode_switched", mode.switched)
            .put("clock_steps", hubClock.stepCount())
            .put("clock_slew_us", hubClock.slewUs())
            .put("jitter_ms_p95", jitterP95)
            .put("buffer_ms", bufferMs)
        if (runningEpoch >= 0) body.put("epoch", runningEpoch)
        switchGapMs?.let { body.put("switch_gap_ms", it) }
        if (lastApplied.maxInput > 0 || lastApplied.name.isNotBlank()) {
            body.put("decoder_opts", JSONObject(appliedOptsText(lastApplied)))
        }
        val wifi = try {
            Capabilities.wifiSample(app)
        } catch (_: Exception) {
            null
        }
        if (wifi != null) {
            body.put(
                "wifi",
                JSONObject().put("link_mbps", wifi.linkMbps).put("rssi", wifi.rssi).put("freq_mhz", wifi.freqMhz),
            )
        }
        runCatching { ws.send(body.toString()) }
    }

    private fun aheadPercentile(q: Double): Int {
        // DecodeAhead keeps its own window; approximate from the public adapt path by reading nothing.
        // The session records latency into `ahead` and also keeps a mirror for the log line.
        return decodeLatency.percentile(q)?.div(1_000.0)?.toInt() ?: 0
    }

    private val decodeLatency = PercentileWindow(128)

    private fun remember(media: Long, show: Long, queuedNano: Long) {
        var free = -1
        for (i in inflightUsed.indices) {
            if (!inflightUsed[i] && free < 0) free = i
        }
        if (free < 0) {
            free = inflightCursor
            inflightCursor = (inflightCursor + 1) % inflightUsed.size
        }
        inflightUsed[free] = true
        inflightMedia[free] = media
        inflightShow[free] = show
        inflightQueued[free] = queuedNano
        inflightEpoch[free] = runningEpoch
        inflightW[free] = width
        inflightH[free] = height
        inflightCodec[free] = codecName
    }

    private fun takeInflight(media: Long): Boolean {
        for (i in inflightUsed.indices) {
            if (inflightUsed[i] && inflightMedia[i] == media) {
                inflightUsed[i] = false
                gotShow = inflightShow[i]
                gotQueued = inflightQueued[i]
                gotEpoch = inflightEpoch[i]
                gotW = inflightW[i]
                gotH = inflightH[i]
                gotCodec = inflightCodec[i]
                return true
            }
        }
        gotShow = 0
        gotQueued = 0
        gotEpoch = runningEpoch
        gotW = width
        gotH = height
        gotCodec = codecName
        return false
    }

    private fun clearInflight() {
        inflightUsed.fill(false)
        inflightCursor = 0
    }

    private fun framePeriodUs(): Long = if (fps <= 0) 33_333L else 1_000_000L / fps

    private fun setStatus(next: VizStatus) {
        if (_status.value == next) return
        _status.value = next
        Log.i(TAG, "status $next")
    }

    private fun onLeaveMain() {
        val cb = onLeave ?: return
        android.os.Handler(android.os.Looper.getMainLooper()).post { cb() }
    }

    private fun decodeCsd(o: JSONObject, index: Int): ByteArray? {
        val arr = o.optJSONArray("csd") ?: return null
        val s = arr.optString(index)
        if (s.isBlank()) return null
        return try {
            Base64.decode(s, Base64.DEFAULT)
        } catch (_: Exception) {
            null
        }
    }

    private fun parseSettings(values: JSONObject) = VizValues(
        preset = values.optString("preset").ifBlank { null },
        overlay = values.optString("overlay").ifBlank { null },
        colors = jsonStrings(values.optJSONArray("colors")),
        brightness = if (values.has("brightness")) values.optDouble("brightness") else null,
        lyricOffsetMs = if (values.has("lyric_offset_ms")) values.optInt("lyric_offset_ms") else null,
        showing = if (values.has("showing")) values.optBoolean("showing") else null,
        source = values.optString("source").ifBlank { null },
    )

    private fun parseOptions(o: JSONObject): VizOptions {
        val presets = ArrayList<VizPreset>()
        val p = o.optJSONArray("presets")
        if (p != null) for (i in 0 until p.length()) {
            val item = p.optJSONObject(i) ?: continue
            val id = item.optString("id")
            if (id.isBlank()) continue
            presets.add(VizPreset(id, item.optString("name").ifBlank { id }, item.optString("flash")))
        }
        val overlays = ArrayList<VizOverlay>()
        val ov = o.optJSONArray("overlays")
        if (ov != null) for (i in 0 until ov.length()) {
            val item = ov.optJSONObject(i) ?: continue
            val id = item.optString("id")
            if (id.isBlank()) continue
            overlays.add(VizOverlay(id, item.optString("name").ifBlank { id }))
        }
        val swatches = ArrayList<List<String>>()
        val colors = o.optJSONObject("colors")?.optJSONArray("swatches")
        if (colors != null) for (i in 0 until colors.length()) {
            swatches.add(jsonStrings(colors.optJSONArray(i)))
        }
        val brightness = o.optJSONObject("brightness")
        val lyric = o.optJSONObject("lyric_offset_ms")
        return VizOptions(
            presets = presets,
            overlays = overlays,
            swatches = swatches,
            brightnessMin = brightness?.optDouble("min", 0.0) ?: 0.0,
            brightnessMax = brightness?.optDouble("max", 1.0) ?: 1.0,
            brightnessStep = brightness?.optDouble("step", 0.05)?.takeIf { it > 0 } ?: 0.05,
            lyricMin = lyric?.optInt("min", -2_000) ?: -2_000,
            lyricMax = lyric?.optInt("max", 2_000) ?: 2_000,
            lyricStep = lyric?.optInt("step", 50)?.takeIf { it > 0 } ?: 50,
            sources = parseSources(o.optJSONArray("sources")),
        )
    }

    private fun parseSources(array: JSONArray?): List<VizSource> {
        if (array == null) return emptyList()
        val out = ArrayList<VizSource>(array.length())
        for (i in 0 until array.length()) {
            val item = array.optJSONObject(i) ?: continue
            val id = item.optString("id")
            if (id.isBlank()) continue
            out.add(
                VizSource(
                    id = id,
                    name = item.optString("name").ifBlank { id },
                    room = item.optBoolean("room"),
                    playing = item.optBoolean("playing"),
                ),
            )
        }
        return out
    }

    private fun FrameHeader.length(packet: ByteArray) = packet.size - headerLen

    private fun enqueue(item: Inbound) {
        if (inbound.offer(item)) return
        if (item is Inbound.Config) overflowConfig = item.json
        dropIncoming.set(true)
    }

    private fun sendDisplayed(ws: WebSocket, id: Long) {
        val frame = latestDisplayed()
        val body = if (frame == null) {
            JSONObject().put("type", "displayed").put("id", id).put("none", true)
        } else {
            JSONObject()
                .put("type", "displayed")
                .put("id", id)
                .put("epoch", frame.epoch)
                .put("media_us", frame.mediaUs)
                .put("show_us", frame.showUs)
                .put("at_us", frame.atUs)
                .put("source", frame.source)
                .put("width", frame.width)
                .put("height", frame.height)
                .put("codec", frame.codec)
        }
        runCatching { ws.send(body.toString()) }
    }

    private fun rememberRendered(frame: DisplayedFrame) = synchronized(shownLock) {
        val prev = renderedShown
        if (prev == null || frame.atUs >= prev.atUs) renderedShown = frame
    }

    private fun rememberReleased(frame: DisplayedFrame) = synchronized(shownLock) {
        releasedShown = frame
    }

    private fun latestDisplayed(): DisplayedFrame? = synchronized(shownLock) {
        chooseDisplayed(renderedShown, releasedShown)
    }

    private fun wallUsForNano(nano: Long): Long {
        val b = clock.best() ?: return System.currentTimeMillis() * 1000
        return b.wallUs + (nano - b.nano) / 1_000
    }

    private fun rememberShowing(entity: String) {
        if (entity == savedShowing) return
        savedShowing = entity
        runCatching {
            app.getSharedPreferences(HubLocator.PREFS, android.content.Context.MODE_PRIVATE)
                .edit()
                .putString(HubLocator.KEY_SHOWING_ENTITY, entity)
                .apply()
        }
    }

    private fun supportsAdaptive(codecName: String?): Boolean {
        if (codecName.isNullOrBlank()) return false
        val key = "$mime:$codecName"
        if (key == adaptiveProbeKey) return adaptiveProbe
        adaptiveProbe = try {
            val info = MediaCodecList(MediaCodecList.REGULAR_CODECS).codecInfos.firstOrNull { it.name == codecName }
            info?.getCapabilitiesForType(mime)
                ?.isFeatureSupported(MediaCodecInfo.CodecCapabilities.FEATURE_AdaptivePlayback) == true
        } catch (_: Exception) {
            false
        }
        adaptiveProbeKey = key
        return adaptiveProbe
    }

    private fun adaptiveCap(current: Int, decoder: Int, panel: Int): Int {
        val dec = if (decoder > 0) decoder else current
        val cap = if (panel > 0) minOf(dec, panel) else dec
        return cap.coerceAtLeast(current)
    }

    private fun decoderMax(widthAxis: Boolean): Int {
        val known = knownDecoders.firstOrNull { it.mime.equals(mime, true) && (pickedName == null || it.name == pickedName) }
            ?: knownDecoders.firstOrNull { it.mime.equals(mime, true) }
        return if (widthAxis) known?.maxWidth ?: 0 else known?.maxHeight ?: 0
    }

    private fun panelCap(widthAxis: Boolean): Int {
        if (cachedPanelW <= 0 || cachedPanelH <= 0) {
            val facts = try {
                display()
            } catch (_: Exception) {
                null
            }
            cachedPanelW = facts?.width ?: 0
            cachedPanelH = facts?.height ?: 0
        }
        return if (widthAxis) cachedPanelW else cachedPanelH
    }

    private fun considerVisible() {
        if (wantVisible != true || !helloSent.get() || !connected) return
        if (!pictureReady()) return
        dispatchVisible()
    }

    private fun pictureReady(): Boolean {
        if (shownThisEpoch) return true
        if (hubPlayback == "idle" || hubPlayback == "paused") return true
        val status = _status.value
        return status is VizStatus.DecoderFailed || status is VizStatus.UpdateNeeded || status is VizStatus.UnknownRoom
    }

    private fun dispatchVisible() {
        val want = wantVisible ?: return
        val reason = visibleReason
        synchronized(this) {
            if (visibleSent == want && visibleSentReason == reason) return
            val ws = socket ?: return
            if (!helloSent.get()) return
            val body = JSONObject().put("type", "visible").put("visible", want).put("reason", reason)
            if (ws.send(body.toString())) {
                visibleSent = want
                visibleSentReason = reason
                Log.i(TAG, "visible $body")
            }
        }
    }

    private fun publishOutputMode(knobs: DecoderKnobs) {
        val mode = if (forceTexture || knobs.view == "texture") "texture" else "surface"
        if (_outputMode.value == mode) return
        Log.i(TAG, "view $mode")
        _outputMode.value = mode
    }

    private fun viewWouldChange(knobs: DecoderKnobs): Boolean {
        val texture = forceTexture || knobs.view == "texture"
        return (_outputMode.value == "texture") != texture
    }

    private fun applyListening(next: ListeningNow?) {
        val prev = _listening.value
        if (prev == next) return
        _listening.value = next
        if (listeningChanged(prev, next)) listeningChangedElapsed = SystemClock.elapsedRealtime()
    }

    private fun parseListening(o: JSONObject?): ListeningNow? {
        if (o == null) return null
        return ListeningNow(
            playerId = o.optString("player_id").ifBlank { null },
            name = o.optString("name"),
            why = o.optString("why").ifBlank { "none" },
            playing = o.optBoolean("playing"),
        )
    }

    private fun onDecodeCheckRequest(ws: WebSocket, o: JSONObject) {
        val req = decodeCheckRequest(
            id = if (o.has("id")) o.optLong("id") else 0L,
            count = o.optInt("count", 1),
            spacingMs = o.optLong("spacing_ms", 700),
            width = o.optInt("width", 960),
            height = o.optInt("height", 540),
            holdMs = o.optLong("hold_ms", 3_000),
        )
        val block = checkBlock(Build.VERSION.SDK_INT, switching.get(), checkSlot.get())
        if (block != null) {
            sendDecodeError(ws, req.id, block)
            return
        }
        if (!checkSlot.compareAndSet(false, true)) {
            sendDecodeError(ws, req.id, "busy")
            return
        }
        pendingCheck = req
    }

    private fun startCheck(req: DecodeCheckRequest) {
        if (switching.get()) {
            sendDecodeError(socket, req.id, "busy")
            checkSlot.set(false)
            return
        }
        val c = codec
        val display = surface
        if (c == null || display == null || !display.isValid || width <= 0) {
            sendDecodeError(socket, req.id, "no_frames")
            checkSlot.set(false)
            return
        }
        if (held >= 0) {
            runCatching { c.releaseOutputBuffer(held, false) }
            held = -1
        }
        val capture = DecodeCapture(req, stamps)
        if (!capture.start(width, height)) {
            sendDecodeError(socket, req.id, "no_frames")
            checkSlot.set(false)
            return
        }
        val target = capture.surface
        if (target == null) {
            capture.release()
            sendDecodeError(socket, req.id, "no_frames")
            checkSlot.set(false)
            return
        }
        try {
            c.setOutputSurface(target)
        } catch (e: Exception) {
            Log.w(TAG, "setOutputSurface", e)
            capture.release()
            sendDecodeError(socket, req.id, "unsupported")
            checkSlot.set(false)
            return
        }
        activeCheck = ActiveCheck(req, capture, SystemClock.elapsedRealtime())
        Log.i(TAG, "decode_check start id=${req.id} hold_ms=${req.holdMs} ${req.width}x${req.height}")
    }

    private fun watchCheck() {
        val active = activeCheck ?: return
        val elapsed = SystemClock.elapsedRealtime() - active.startedElapsed
        if (active.capture.keptCount >= active.request.count || elapsed >= active.request.holdMs) finishCheck()
    }

    private fun finishCheck() {
        val active = activeCheck ?: return
        activeCheck = null
        // Put the picture back before collecting JPEGs, so the grab cannot run past hold_ms.
        val display = surface
        val c = codec
        var restored = false
        if (c != null && display != null && display.isValid) {
            restored = runCatching {
                c.setOutputSurface(display)
                true
            }.getOrElse { e ->
                Log.w(TAG, "restore output surface", e)
                false
            }
        }
        if (!restored && c != null) {
            codec = null
            adaptiveConfigured = false
            runCatching { c.stop() }
            runCatching { c.release() }
            clearInflight()
        }
        val frames = runCatching { active.capture.collected() }.getOrDefault(emptyList())
        active.capture.release()
        checkSlot.set(false)
        if (frames.isEmpty()) {
            sendDecodeError(socket, active.request.id, "no_frames")
            Log.i(TAG, "decode_check id=${active.request.id} error=no_frames")
            return
        }
        val arr = JSONArray()
        for (frame in frames) {
            arr.put(
                JSONObject()
                    .put("epoch", frame.epoch)
                    .put("media_us", frame.mediaUs)
                    .put("width", active.request.width)
                    .put("height", active.request.height)
                    .put("jpeg", Base64.encodeToString(frame.jpeg, Base64.NO_WRAP)),
            )
        }
        val body = JSONObject()
            .put("type", "decode_check")
            .put("id", active.request.id)
            .put("path", "texture")
            .put("decoder", decoderName)
            .put("codec", codecName)
            .put("stream_w", width)
            .put("stream_h", height)
            .put("frames", arr)
        val sent = runCatching { socket?.send(body.toString()) ?: false }.getOrDefault(false)
        Log.i(TAG, "decode_check id=${active.request.id} frames=${frames.size} sent=$sent path=texture")
    }

    private fun sendDecodeError(ws: WebSocket?, id: Long, error: String) {
        if (ws == null) return
        val body = JSONObject().put("type", "decode_check").put("id", id).put("error", error)
        runCatching { ws.send(body.toString()) }
        Log.i(TAG, "decode_check $body")
    }

    private class ActiveCheck(
        val request: DecodeCheckRequest,
        val capture: DecodeCapture,
        val startedElapsed: Long,
    )

    private sealed class Inbound {
        class Config(val json: JSONObject) : Inbound()
        class Frame(val data: ByteArray) : Inbound()
    }

    companion object {
        const val TAG = "Visualizer"
    }
}

private fun jsonStrings(array: JSONArray?): List<String> {
    if (array == null) return emptyList()
    val out = ArrayList<String>(array.length())
    for (i in 0 until array.length()) {
        val s = array.optString(i)
        if (s.isNotBlank()) out.add(s)
    }
    return out
}
