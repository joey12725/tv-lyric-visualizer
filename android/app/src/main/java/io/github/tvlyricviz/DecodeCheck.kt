package io.github.tvlyricviz

import android.graphics.Bitmap
import android.opengl.EGL14
import android.opengl.EGLConfig
import android.opengl.GLES11Ext
import android.opengl.GLES20
import android.os.Handler
import android.os.HandlerThread
import android.os.SystemClock
import android.util.Log
import android.view.Surface
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Decoder knobs (`config.decoder`) and the decoder-output check (protocol 3.14).
 *
 * Fire OS will not hand the CPU an `ImageReader` of `ImageFormat.PRIVATE`: those images are GPU
 * buffers with no planes. `ImageFormat.YUV_420_888` is readable, but the OMX decoders on Fire OS 6
 * (API 25) reject that consumer and only render to a Surface. The capture target is therefore a
 * [SurfaceTexture] on an EGL pbuffer context (`GL_TEXTURE_EXTERNAL_OES`). Each frame is drawn into
 * a small RGBA FBO at the requested size and read back with `glReadPixels`. This path is the one
 * that works from API 23 (`MediaCodec.setOutputSurface`) through API 34. `setOutputSurface` itself
 * is missing below API 23, so the check is refused as `unsupported` there.
 *
 * A frame is identified exactly. The session records the render timestamp it passed to
 * `releaseOutputBuffer(index, renderNs)` against `media_us`. [SurfaceTexture.getTimestamp] returns
 * that same timestamp. Some OMX decoders ignore the render timestamp and publish `media_us * 1000`
 * instead; that match is accepted only when it is exact.
 */
const val DECODE_CHECK_JPEG_QUALITY = 92

data class DecoderKnobs(
    val view: String = "surface",
    val adaptive: Boolean = true,
    val lowLatency: Boolean = false,
    val operatingRate: Int? = null,
    val priority: Int? = null,
    val maxInput: Int? = null,
    val name: String? = null,
)

data class AppliedDecoderOpts(
    val view: String,
    val adaptive: Boolean,
    val lowLatency: Boolean,
    val operatingRate: Int?,
    val priority: Int?,
    val maxInput: Int,
    val name: String,
)

data class FormatEntry(val key: String, val value: Int)

data class DecodeCheckRequest(
    val id: Long,
    val count: Int,
    val spacingMs: Long,
    val width: Int,
    val height: Int,
    val holdMs: Long,
)

data class CheckedFrame(val epoch: Int, val mediaUs: Long, val jpeg: ByteArray)

data class RenderStamp(val mediaUs: Long, val epoch: Int)

/** `unsupported` below API 23, `busy` while a switch or another check is in progress. */
fun checkBlock(sdk: Int, switching: Boolean, inProgress: Boolean): String? = when {
    sdk < 23 -> "unsupported"
    switching || inProgress -> "busy"
    else -> null
}

fun decodeCheckRequest(
    id: Long,
    count: Int,
    spacingMs: Long,
    width: Int,
    height: Int,
    holdMs: Long,
): DecodeCheckRequest = DecodeCheckRequest(
    id = id,
    count = count.coerceIn(1, 8),
    spacingMs = spacingMs.coerceIn(0L, 10_000L),
    width = width.coerceIn(16, 1920),
    height = height.coerceIn(16, 1080),
    holdMs = holdMs.coerceIn(200L, 10_000L),
)

fun parseDecoderKnobsText(json: String?): DecoderKnobs {
    if (json.isNullOrBlank() || json.trim() == "null") return DecoderKnobs()
    val map = flatObject(json.trim()) ?: return DecoderKnobs()
    val view = map.str("view")?.lowercase()
    return DecoderKnobs(
        view = if (view == "texture") "texture" else "surface",
        adaptive = map.bool("adaptive") ?: true,
        lowLatency = map.bool("low_latency") ?: false,
        operatingRate = map.int("operating_rate"),
        priority = map.int("priority"),
        maxInput = map.int("max_input"),
        name = map.str("name")?.ifBlank { null },
    )
}

/**
 * Format keys the decoder is actually configured with.
 * `adaptive: false` never emits `max-width` / `max-height`. `low-latency` is API 30+.
 * `operating-rate` and `priority` are API 23+.
 */
fun decoderFormatEntries(
    knobs: DecoderKnobs,
    sdk: Int,
    adaptiveWanted: Boolean,
    adaptiveMaxW: Int,
    adaptiveMaxH: Int,
    computedMaxInput: Int,
): Pair<List<FormatEntry>, AppliedDecoderOpts> {
    val entries = ArrayList<FormatEntry>(6)
    val doAdaptive = knobs.adaptive && adaptiveWanted && adaptiveMaxW > 0 && adaptiveMaxH > 0
    if (doAdaptive) {
        entries.add(FormatEntry("max-width", adaptiveMaxW))
        entries.add(FormatEntry("max-height", adaptiveMaxH))
    }
    val low = sdk >= 30 && knobs.lowLatency
    if (low) entries.add(FormatEntry("low-latency", 1))
    val rate = if (sdk >= 23) knobs.operatingRate else null
    val prio = if (sdk >= 23) knobs.priority else null
    if (rate != null) entries.add(FormatEntry("operating-rate", rate))
    if (prio != null) entries.add(FormatEntry("priority", prio))
    val maxIn = (knobs.maxInput ?: computedMaxInput).coerceIn(64 * 1024, 12 shl 20)
    entries.add(FormatEntry("max-input-size", maxIn))
    val applied = AppliedDecoderOpts(
        view = knobs.view,
        adaptive = doAdaptive,
        lowLatency = low,
        operatingRate = rate,
        priority = prio,
        maxInput = maxIn,
        name = knobs.name.orEmpty(),
    )
    return entries to applied
}

fun appliedOptsText(opts: AppliedDecoderOpts): String = buildString {
    append("{\"view\":\"").append(opts.view).append('"')
    append(",\"adaptive\":").append(opts.adaptive)
    append(",\"low_latency\":").append(opts.lowLatency)
    append(",\"max_input\":").append(opts.maxInput)
    append(",\"name\":\"").append(opts.name.replace("\\", "").replace("\"", "")).append('"')
    if (opts.operatingRate != null) append(",\"operating_rate\":").append(opts.operatingRate)
    if (opts.priority != null) append(",\"priority\":").append(opts.priority)
    append('}')
}

/**
 * Ring of render timestamps passed to `releaseOutputBuffer(index, renderNs)`.
 * [lookup] matches that timestamp, then an exact `media_us * 1000` presentation timestamp.
 */
class RenderStampMap(private val capacity: Int = 96) {
    private val renderNs = LongArray(capacity)
    private val mediaUs = LongArray(capacity)
    private val epoch = IntArray(capacity)
    private val used = BooleanArray(capacity)
    private var pos = 0

    fun put(renderNs: Long, mediaUs: Long, epoch: Int) {
        if (renderNs == 0L) return
        synchronized(this) {
            this.renderNs[pos] = renderNs
            this.mediaUs[pos] = mediaUs
            this.epoch[pos] = epoch
            used[pos] = true
            pos = (pos + 1) % capacity
        }
    }

    fun lookup(timestampNs: Long): RenderStamp? = synchronized(this) {
        var i = 0
        while (i < capacity) {
            if (used[i] && renderNs[i] == timestampNs) return RenderStamp(mediaUs[i], epoch[i])
            i++
        }
        i = 0
        while (i < capacity) {
            if (used[i] && mediaUs[i] <= Long.MAX_VALUE / 1000 && mediaUs[i] * 1000L == timestampNs) {
                return RenderStamp(mediaUs[i], epoch[i])
            }
            i++
        }
        null
    }

    fun clear() = synchronized(this) {
        used.fill(false)
        pos = 0
    }
}

/**
 * Owns the off-screen EGL context, the capture [Surface], and the JPEG frames.
 * Created and torn down off the main thread. [start] blocks the caller until the surface exists.
 */
class DecodeCapture(
    private val request: DecodeCheckRequest,
    private val stamps: RenderStampMap,
) {
    private val thread = HandlerThread("VisualizerCapture")
    private val handler: Handler
    private val alive = AtomicBoolean(true)
    @Volatile var keptCount: Int = 0
        private set
    @Volatile var surface: Surface? = null
        private set

    private var eglDisplay = EGL14.EGL_NO_DISPLAY
    private var eglContext = EGL14.EGL_NO_CONTEXT
    private var eglPbuffer = EGL14.EGL_NO_SURFACE
    private var surfaceTexture: android.graphics.SurfaceTexture? = null
    private var oesTex = 0
    private var program = 0
    private var fbo = 0
    private var fboTex = 0
    private var aPos = -1
    private var aTex = -1
    private var uTexMatrix = -1
    private var quad: java.nio.FloatBuffer? = null
    private val kept = ArrayList<CheckedFrame>(request.count)
    private var lastKeptAt = 0L
    private var misses = 0

    init {
        thread.start()
        handler = Handler(thread.looper)
    }

    fun start(streamW: Int, streamH: Int): Boolean {
        val ready = CountDownLatch(1)
        val ok = AtomicBoolean(false)
        handler.post {
            try {
                ok.set(initGl(streamW.coerceAtLeast(16), streamH.coerceAtLeast(16)))
            } catch (e: Exception) {
                Log.w(VisualizerSession.TAG, "decode capture init", e)
                ok.set(false)
            } finally {
                ready.countDown()
            }
        }
        if (!ready.await(2, TimeUnit.SECONDS) || !ok.get() || surface == null) {
            release()
            return false
        }
        return true
    }

    fun collected(): List<CheckedFrame> {
        if (!thread.isAlive) return emptyList()
        val ready = CountDownLatch(1)
        val out = ArrayList<CheckedFrame>(request.count)
        handler.post {
            out.addAll(kept)
            ready.countDown()
        }
        ready.await(500, TimeUnit.MILLISECONDS)
        return out
    }

    fun release() {
        if (!alive.compareAndSet(true, false)) return
        if (thread.isAlive) {
            handler.post { runCatching { destroyGl() } }
            thread.quitSafely()
            runCatching { thread.join(500) }
        }
    }

    private fun initGl(streamW: Int, streamH: Int): Boolean {
        eglDisplay = EGL14.eglGetDisplay(EGL14.EGL_DEFAULT_DISPLAY)
        if (eglDisplay == EGL14.EGL_NO_DISPLAY) return false
        if (!EGL14.eglInitialize(eglDisplay, null, 0, null, 0)) return false
        val attribs = intArrayOf(
            EGL14.EGL_RED_SIZE, 8,
            EGL14.EGL_GREEN_SIZE, 8,
            EGL14.EGL_BLUE_SIZE, 8,
            EGL14.EGL_ALPHA_SIZE, 8,
            EGL14.EGL_RENDERABLE_TYPE, EGL14.EGL_OPENGL_ES2_BIT,
            EGL14.EGL_SURFACE_TYPE, EGL14.EGL_PBUFFER_BIT,
            EGL14.EGL_NONE,
        )
        val configs = arrayOfNulls<EGLConfig>(1)
        val num = IntArray(1)
        if (!EGL14.eglChooseConfig(eglDisplay, attribs, 0, configs, 0, 1, num, 0) || num[0] < 1 || configs[0] == null) {
            return false
        }
        val ctxAttrib = intArrayOf(EGL14.EGL_CONTEXT_CLIENT_VERSION, 2, EGL14.EGL_NONE)
        eglContext = EGL14.eglCreateContext(eglDisplay, configs[0], EGL14.EGL_NO_CONTEXT, ctxAttrib, 0)
        if (eglContext == EGL14.EGL_NO_CONTEXT) return false
        // The pbuffer only makes the context current. Pixels are read from the FBO.
        val pb = intArrayOf(EGL14.EGL_WIDTH, 16, EGL14.EGL_HEIGHT, 16, EGL14.EGL_NONE)
        eglPbuffer = EGL14.eglCreatePbufferSurface(eglDisplay, configs[0], pb, 0)
        if (eglPbuffer == EGL14.EGL_NO_SURFACE) return false
        if (!EGL14.eglMakeCurrent(eglDisplay, eglPbuffer, eglPbuffer, eglContext)) return false

        val textures = IntArray(1)
        GLES20.glGenTextures(1, textures, 0)
        oesTex = textures[0]
        GLES20.glBindTexture(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, oesTex)
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_MIN_FILTER, GLES20.GL_LINEAR)
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_MAG_FILTER, GLES20.GL_LINEAR)
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_WRAP_S, GLES20.GL_CLAMP_TO_EDGE)
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_WRAP_T, GLES20.GL_CLAMP_TO_EDGE)

        val st = android.graphics.SurfaceTexture(oesTex)
        st.setDefaultBufferSize(streamW, streamH)
        st.setOnFrameAvailableListener({ consumeFrame() }, handler)
        surfaceTexture = st
        surface = Surface(st)

        if (!buildTarget(request.width, request.height)) return false
        return program != 0 && fbo != 0
    }

    private fun buildTarget(w: Int, h: Int): Boolean {
        val vs = """
            attribute vec4 aPos;
            attribute vec4 aTex;
            uniform mat4 uTexMatrix;
            varying vec2 vTex;
            void main() {
              gl_Position = aPos;
              vTex = (uTexMatrix * aTex).xy;
            }
        """.trimIndent()
        val fs = """
            #extension GL_OES_EGL_image_external : require
            precision mediump float;
            varying vec2 vTex;
            uniform samplerExternalOES sTex;
            void main() {
              gl_FragColor = texture2D(sTex, vTex);
            }
        """.trimIndent()
        program = link(vs, fs)
        if (program == 0) return false
        aPos = GLES20.glGetAttribLocation(program, "aPos")
        aTex = GLES20.glGetAttribLocation(program, "aTex")
        uTexMatrix = GLES20.glGetUniformLocation(program, "uTexMatrix")
        val verts = floatArrayOf(
            -1f, -1f, 0f, 0f, 0f, 1f,
            1f, -1f, 1f, 0f, 0f, 1f,
            -1f, 1f, 0f, 1f, 0f, 1f,
            1f, 1f, 1f, 1f, 0f, 1f,
        )
        quad = ByteBuffer.allocateDirect(verts.size * 4).order(ByteOrder.nativeOrder()).asFloatBuffer().apply {
            put(verts)
            position(0)
        }
        val ids = IntArray(1)
        GLES20.glGenFramebuffers(1, ids, 0)
        fbo = ids[0]
        GLES20.glGenTextures(1, ids, 0)
        fboTex = ids[0]
        GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, fboTex)
        GLES20.glTexImage2D(GLES20.GL_TEXTURE_2D, 0, GLES20.GL_RGBA, w, h, 0, GLES20.GL_RGBA, GLES20.GL_UNSIGNED_BYTE, null)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MIN_FILTER, GLES20.GL_LINEAR)
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MAG_FILTER, GLES20.GL_LINEAR)
        GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, fbo)
        GLES20.glFramebufferTexture2D(GLES20.GL_FRAMEBUFFER, GLES20.GL_COLOR_ATTACHMENT0, GLES20.GL_TEXTURE_2D, fboTex, 0)
        val status = GLES20.glCheckFramebufferStatus(GLES20.GL_FRAMEBUFFER)
        GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, 0)
        return status == GLES20.GL_FRAMEBUFFER_COMPLETE
    }

    private fun consumeFrame() {
        val st = surfaceTexture ?: return
        if (!alive.get()) return
        try {
            st.updateTexImage()
        } catch (e: Exception) {
            Log.w(VisualizerSession.TAG, "updateTexImage", e)
            return
        }
        if (keptCount >= request.count) return
        val now = SystemClock.elapsedRealtime()
        if (lastKeptAt != 0L && now - lastKeptAt < request.spacingMs) return
        val stamp = stamps.lookup(st.timestamp)
        if (stamp == null) {
            if (misses++ == 0) Log.i(VisualizerSession.TAG, "decode_check timestamp ${st.timestamp} has no media_us")
            return
        }
        val jpeg = readJpeg(st) ?: return
        kept.add(CheckedFrame(stamp.epoch, stamp.mediaUs, jpeg))
        keptCount = kept.size
        lastKeptAt = now
    }

    private fun readJpeg(st: android.graphics.SurfaceTexture): ByteArray? {
        val w = request.width
        val h = request.height
        val buf = quad ?: return null
        if (program == 0 || fbo == 0) return null
        val matrix = FloatArray(16)
        st.getTransformMatrix(matrix)
        GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, fbo)
        GLES20.glViewport(0, 0, w, h)
        GLES20.glUseProgram(program)
        GLES20.glUniformMatrix4fv(uTexMatrix, 1, false, matrix, 0)
        buf.position(0)
        GLES20.glEnableVertexAttribArray(aPos)
        GLES20.glVertexAttribPointer(aPos, 2, GLES20.GL_FLOAT, false, 24, buf)
        buf.position(2)
        GLES20.glEnableVertexAttribArray(aTex)
        GLES20.glVertexAttribPointer(aTex, 4, GLES20.GL_FLOAT, false, 24, buf)
        GLES20.glActiveTexture(GLES20.GL_TEXTURE0)
        GLES20.glBindTexture(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, oesTex)
        GLES20.glDrawArrays(GLES20.GL_TRIANGLE_STRIP, 0, 4)
        GLES20.glPixelStorei(GLES20.GL_PACK_ALIGNMENT, 1)
        val pixels = ByteBuffer.allocateDirect(w * h * 4).order(ByteOrder.nativeOrder())
        GLES20.glReadPixels(0, 0, w, h, GLES20.GL_RGBA, GLES20.GL_UNSIGNED_BYTE, pixels)
        GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, 0)
        GLES20.glDisableVertexAttribArray(aPos)
        GLES20.glDisableVertexAttribArray(aTex)
        pixels.rewind()
        val raw = ByteArray(w * h * 4)
        pixels.get(raw)
        val argb = IntArray(w * h)
        var y = 0
        while (y < h) {
            val srcRow = (h - 1 - y) * w * 4
            val dst = y * w
            var x = 0
            while (x < w) {
                val i = srcRow + x * 4
                val r = raw[i].toInt() and 0xff
                val g = raw[i + 1].toInt() and 0xff
                val b = raw[i + 2].toInt() and 0xff
                val a = raw[i + 3].toInt() and 0xff
                argb[dst + x] = (a shl 24) or (r shl 16) or (g shl 8) or b
                x++
            }
            y++
        }
        val bitmap = Bitmap.createBitmap(argb, w, h, Bitmap.Config.ARGB_8888)
        val jpeg = java.io.ByteArrayOutputStream()
        val wrote = bitmap.compress(Bitmap.CompressFormat.JPEG, DECODE_CHECK_JPEG_QUALITY, jpeg)
        bitmap.recycle()
        return if (wrote) jpeg.toByteArray() else null
    }

    private fun destroyGl() {
        runCatching { surface?.release() }
        surface = null
        runCatching { surfaceTexture?.release() }
        surfaceTexture = null
        if (eglDisplay != EGL14.EGL_NO_DISPLAY) {
            EGL14.eglMakeCurrent(eglDisplay, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_CONTEXT)
            if (fbo != 0) GLES20.glDeleteFramebuffers(1, intArrayOf(fbo), 0)
            if (fboTex != 0) GLES20.glDeleteTextures(1, intArrayOf(fboTex), 0)
            if (oesTex != 0) GLES20.glDeleteTextures(1, intArrayOf(oesTex), 0)
            if (program != 0) GLES20.glDeleteProgram(program)
            if (eglPbuffer != EGL14.EGL_NO_SURFACE) EGL14.eglDestroySurface(eglDisplay, eglPbuffer)
            if (eglContext != EGL14.EGL_NO_CONTEXT) EGL14.eglDestroyContext(eglDisplay, eglContext)
            EGL14.eglTerminate(eglDisplay)
        }
        eglDisplay = EGL14.EGL_NO_DISPLAY
        eglContext = EGL14.EGL_NO_CONTEXT
        eglPbuffer = EGL14.EGL_NO_SURFACE
        fbo = 0
        fboTex = 0
        oesTex = 0
        program = 0
    }

    private fun link(vs: String, fs: String): Int {
        val v = compile(GLES20.GL_VERTEX_SHADER, vs)
        val f = compile(GLES20.GL_FRAGMENT_SHADER, fs)
        if (v == 0 || f == 0) return 0
        val p = GLES20.glCreateProgram()
        GLES20.glAttachShader(p, v)
        GLES20.glAttachShader(p, f)
        GLES20.glLinkProgram(p)
        val status = IntArray(1)
        GLES20.glGetProgramiv(p, GLES20.GL_LINK_STATUS, status, 0)
        GLES20.glDeleteShader(v)
        GLES20.glDeleteShader(f)
        if (status[0] == 0) {
            Log.w(VisualizerSession.TAG, "capture program ${GLES20.glGetProgramInfoLog(p)}")
            GLES20.glDeleteProgram(p)
            return 0
        }
        return p
    }

    private fun compile(type: Int, src: String): Int {
        val shader = GLES20.glCreateShader(type)
        GLES20.glShaderSource(shader, src)
        GLES20.glCompileShader(shader)
        val status = IntArray(1)
        GLES20.glGetShaderiv(shader, GLES20.GL_COMPILE_STATUS, status, 0)
        if (status[0] == 0) {
            Log.w(VisualizerSession.TAG, "capture shader ${GLES20.glGetShaderInfoLog(shader)}")
            GLES20.glDeleteShader(shader)
            return 0
        }
        return shader
    }
}

private sealed class Flat {
    class Str(val v: String) : Flat()
    class Bool(val v: Boolean) : Flat()
    class Num(val v: Double) : Flat()
    data object Null : Flat()
}

private fun Map<String, Flat>.str(key: String): String? = (this[key] as? Flat.Str)?.v

private fun Map<String, Flat>.bool(key: String): Boolean? = (this[key] as? Flat.Bool)?.v

private fun Map<String, Flat>.int(key: String): Int? {
    val n = (this[key] as? Flat.Num)?.v ?: return null
    if (!n.isFinite() || n < Int.MIN_VALUE.toDouble() || n > Int.MAX_VALUE.toDouble()) return null
    return n.toInt()
}

/** One flat JSON object: strings, bools, numbers, null. Enough for `config.decoder`. */
private fun flatObject(json: String): Map<String, Flat>? {
    val p = FlatParser(json)
    val map = p.parseObject() ?: return null
    p.skip()
    return if (p.ended()) map else null
}

private class FlatParser(private val s: String) {
    private var i = 0

    fun ended(): Boolean = i >= s.length

    fun skip() {
        while (i < s.length && s[i].isWhitespace()) i++
    }

    fun parseObject(): Map<String, Flat>? {
        skip()
        if (i >= s.length || s[i] != '{') return null
        i++
        val map = LinkedHashMap<String, Flat>()
        skip()
        if (i < s.length && s[i] == '}') {
            i++
            return map
        }
        while (i < s.length) {
            skip()
            val key = parseString() ?: return null
            skip()
            if (i >= s.length || s[i] != ':') return null
            i++
            skip()
            val value = parseValue() ?: return null
            map[key] = value
            skip()
            if (i < s.length && s[i] == ',') {
                i++
                continue
            }
            if (i < s.length && s[i] == '}') {
                i++
                return map
            }
            return null
        }
        return null
    }

    private fun parseValue(): Flat? {
        if (i >= s.length) return null
        return when (s[i]) {
            '"' -> parseString()?.let { Flat.Str(it) }
            't' -> literal("true", Flat.Bool(true))
            'f' -> literal("false", Flat.Bool(false))
            'n' -> literal("null", Flat.Null)
            else -> parseNumber()
        }
    }

    private fun literal(text: String, value: Flat): Flat? {
        if (!s.startsWith(text, i)) return null
        i += text.length
        return value
    }

    private fun parseNumber(): Flat? {
        val start = i
        if (i < s.length && s[i] == '-') i++
        if (i >= s.length || !s[i].isDigit()) return null
        while (i < s.length && s[i].isDigit()) i++
        if (i < s.length && s[i] == '.') {
            i++
            if (i >= s.length || !s[i].isDigit()) return null
            while (i < s.length && s[i].isDigit()) i++
        }
        if (i < s.length && (s[i] == 'e' || s[i] == 'E')) {
            i++
            if (i < s.length && (s[i] == '+' || s[i] == '-')) i++
            if (i >= s.length || !s[i].isDigit()) return null
            while (i < s.length && s[i].isDigit()) i++
        }
        val n = s.substring(start, i).toDoubleOrNull() ?: return null
        return Flat.Num(n)
    }

    private fun parseString(): String? {
        if (i >= s.length || s[i] != '"') return null
        i++
        val out = StringBuilder()
        while (i < s.length) {
            val c = s[i]
            if (c == '"') {
                i++
                return out.toString()
            }
            if (c == '\\') {
                if (i + 1 >= s.length) return null
                when (val e = s[i + 1]) {
                    '"', '\\', '/' -> { out.append(e); i += 2 }
                    'b' -> { out.append('\b'); i += 2 }
                    'f' -> { out.append('\u000C'); i += 2 }
                    'n' -> { out.append('\n'); i += 2 }
                    'r' -> { out.append('\r'); i += 2 }
                    't' -> { out.append('\t'); i += 2 }
                    'u' -> {
                        if (i + 6 > s.length) return null
                        val cp = s.substring(i + 2, i + 6).toIntOrNull(16) ?: return null
                        out.append(cp.toChar())
                        i += 6
                    }
                    else -> return null
                }
            } else {
                out.append(c)
                i++
            }
        }
        return null
    }
}
