@file:OptIn(androidx.tv.material3.ExperimentalTvMaterial3Api::class)

package io.github.tvlyricviz

import android.view.KeyEvent
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.focus.onFocusChanged
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.input.key.onKeyEvent
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.style.TextOverflow
import androidx.tv.material3.ClickableSurfaceDefaults
import androidx.tv.material3.Surface
import androidx.tv.material3.Text
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.collect
import kotlinx.coroutines.launch
import kotlin.math.abs

private const val SAVED = "Saved"
private const val SAVING = "Saving…"
private const val NOT_CONFIRMED = "Home Assistant didn't confirm — not changed"
// Kept distinct from HA_DOWN so a failed write stays put. Both read as the offline line.
private const val UNREACHABLE = "Home Assistant unreachable — nothing changed"
private const val WAITING = "Waiting for the visualizer…"
private const val IDLE = "Changes are saved through the hub"
private const val HA_DOWN = "Home Assistant is offline — changes can't be saved"
private const val NO_HUB = "Can't save — the visualizer isn't connected"

/**
 * Right-hand side menu. Values on screen come from the hub's latest settings (which mirror
 * Home Assistant). A pending value shows until the write lands, and a failed write snaps back.
 */
@Composable
fun VisualizerMenu(
    session: VisualizerSession,
    showStats: Boolean,
    onShowStats: (Boolean) -> Unit,
    hideSeconds: Int,
    pulse: Int,
    onClose: () -> Unit,
) {
    val context = LocalContext.current
    val settings by session.settings.collectAsState()
    val options by session.options.collectAsState()
    val writer = remember(session) { HubSettingsWriter(session) }
    val scope = rememberCoroutineScope()
    val jobs = remember { HashMap<String, Job>() }
    val inflight = remember { HashMap<Int, String>() }
    var pending by remember { mutableStateOf<Map<String, Any?>>(emptyMap()) }
    var footer by remember { mutableStateOf(WAITING) }
    var picking by remember { mutableStateOf<String?>(null) }
    var homeRow by remember { mutableIntStateOf(0) }
    val rows = remember { List(8) { FocusRequester() } }

    val haUp = true   // the hub reports Home Assistant trouble itself; settings always go through the hub
    LaunchedEffect(options, haUp) {
        if (options == null) {
            if (footer != UNREACHABLE) footer = WAITING
        } else if (footer == WAITING || footer == IDLE || footer == HA_DOWN) {
            footer = if (haUp) IDLE else HA_DOWN
        }
    }
    LaunchedEffect(settings, pending) {
        val kept = pending.filter { (key, value) -> !valuesMatch(settings, key, value) }
        if (kept.size != pending.size) pending = kept
    }
    LaunchedEffect(Unit) {
        session.setResults.collect { result ->
            val key = inflight.remove(result.id) ?: return@collect
            if (!result.ok) pending = pending - key else footer = SAVED
        }
    }
    LaunchedEffect(pulse) {
        delay(hideSeconds.coerceAtLeast(1) * 1_000L)
        onClose()
    }
    LaunchedEffect(picking) {
        if (picking == null) {
            delay(40)
            runCatching { rows[homeRow].requestFocus() }
        }
    }

    fun shown(key: String): Any? = if (pending.containsKey(key)) pending[key] else when (key) {
        "preset" -> settings.preset
        "overlay" -> settings.overlay
        "colors" -> settings.colors
        "brightness" -> settings.brightness
        "lyric_offset_ms" -> settings.lyricOffsetMs
        "source" -> settings.source
        else -> null
    }

    fun schedule(key: String, value: Any?, delayMs: Long, displayName: String? = null) {
        pending = pending + (key to value)
        footer = SAVING
        jobs[key]?.cancel()
        jobs[key] = scope.launch {
            if (delayMs > 0) delay(delayMs)
            when (val result = writer.write(key, value, displayName)) {
                WriteResult.Saved -> {
                    // HA answered 200, but with MQTT entities that only means "command sent". It is saved
                    // when HA's new value comes back through the hub's settings (which drops `pending`).
                    var waited = 0
                    while (pending.containsKey(key) && waited < 5_000) { delay(100); waited += 100 }
                    if (pending.containsKey(key)) {
                        pending = pending - key
                        footer = NOT_CONFIRMED
                    } else {
                        footer = SAVED
                    }
                }
                WriteResult.Unreachable -> {
                    pending = pending - key
                    footer = UNREACHABLE
                }
                is WriteResult.SentToHub -> inflight[result.id] = key
                WriteResult.NotSent -> {
                    pending = pending - key
                    footer = if (options == null) WAITING else NO_HUB
                }
            }
        }
    }

    BackHandler(enabled = picking != null) { picking = null }
    BackHandler(enabled = picking == null) { onClose() }

    Box(
        Modifier.fillMaxSize().padding(top = 28.u, bottom = 28.u, end = 28.u),
        contentAlignment = Alignment.CenterEnd,
    ) {
        Column(
            Modifier
                .fillMaxWidth(0.30f)
                .clip(RoundedCornerShape(18.u))
                .background(Night.copy(alpha = 0.62f))
                .padding(vertical = 22.u),
        ) {
            if (picking == "preset") {
                PresetList(
                    presets = options?.presets.orEmpty(),
                    current = shown("preset") as? String,
                    onPick = { preset ->
                        schedule("preset", preset.id, 0, preset.name)
                        picking = null
                    },
                )
            } else if (picking == "source") {
                SourceList(
                    sources = orderedSources(options?.sources.orEmpty()),
                    current = shown("source") as? String,
                    onPick = { source ->
                        schedule("source", source.id, 0, source.name)
                        picking = null
                    },
                )
            } else {
                val presets = options?.presets.orEmpty()
                val sources = orderedSources(options?.sources.orEmpty())
                val overlays = options?.overlays.orEmpty()
                val palettes = paletteChoices(options?.swatches.orEmpty())
                val stepOverlay: (Int) -> Unit = { direction ->
                    stepIndexed(overlays, shown("overlay") as? String, direction, { overlay -> overlay.id }) { overlay ->
                        schedule("overlay", overlay.id, 300, overlay.name)
                    }
                }
                val stepPalette: (Int) -> Unit = { direction ->
                    stepColors(palettes, shown("colors"), direction) { choice -> schedule("colors", choice.colors, 300) }
                }
                val stepBrightness: (Int) -> Unit = { direction ->
                    val current = (shown("brightness") as? Double) ?: 1.0
                    val next = stepValue(
                        current, direction,
                        options?.brightnessMin ?: 0.0,
                        options?.brightnessMax ?: 1.0,
                        options?.brightnessStep ?: 0.05,
                    )
                    schedule("brightness", next, 400)
                }
                val stepLyric: (Int) -> Unit = { direction ->
                    val current = (shown("lyric_offset_ms") as? Int) ?: 0
                    val next = stepInt(
                        current, direction,
                        options?.lyricMin ?: -2_000,
                        options?.lyricMax ?: 2_000,
                        options?.lyricStep ?: 50,
                    )
                    schedule("lyric_offset_ms", next, 400)
                }
                val stepSource: (Int) -> Unit = { direction ->
                    val next = cycleSource(sources, shown("source") as? String, direction)
                    if (next != null) schedule("source", next.id, 300, next.name)
                }
                val currentSource = sources.firstOrNull { it.id == shown("source") }
                val sourceLabel = currentSource?.let { sourceMarkedName(it) } ?: (shown("source") as? String) ?: "—"
                MenuRow(rows[0], "Preset", presetLabel(presets, shown("preset") as? String), onClick = { homeRow = 0; picking = "preset" }) {
                    stepIndexed(presets, shown("preset") as? String, it, { preset -> preset.id }) { preset ->
                        schedule("preset", preset.id, 300, preset.name)
                    }
                }
                MenuRow(
                    rows[1],
                    "Music source",
                    sourceLabel,
                    onClick = { homeRow = 1; picking = "source" },
                    chevrons = true,
                    onStep = stepSource,
                )
                MenuRow(rows[2], "Overlay", overlayLabel(overlays, shown("overlay") as? String), onClick = { stepOverlay(1) }, chevrons = true, onStep = stepOverlay)
                MenuRow(rows[3], "Palette", null, onClick = { stepPalette(1) }, valueContent = { PaletteValue(palettes, shown("colors")) }, chevrons = true, onStep = stepPalette)
                MenuRow(rows[4], "Brightness", brightnessLabel(shown("brightness"), options), onClick = { stepBrightness(1) }, chevrons = true, onStep = stepBrightness)
                MenuRow(rows[5], "Lyric timing", lyricLabel(shown("lyric_offset_ms")), onClick = { stepLyric(1) }, chevrons = true, onStep = stepLyric)
                MenuRow(rows[6], "Next visual", nextPreset(presets, shown("preset") as? String), onClick = {
                    val next = neighbor(presets, shown("preset") as? String, 1) ?: return@MenuRow
                    schedule("preset", next.id, 0, next.name)
                }) { /* Left and right do not change this row. */ }
                MenuRow(rows[7], "Show stats", if (showStats) "On" else "Off", onClick = { onShowStats(!showStats) }) {
                    onShowStats(!showStats)
                }
                if (footer != IDLE) {
                    Text(
                        if (footer == UNREACHABLE) HA_DOWN else footer,
                        color = Ink,
                        fontSize = 20.t,
                        modifier = Modifier.padding(24.u),
                    )
                }
            }
        }
    }
}

@Composable
private fun MenuRow(
    focus: FocusRequester,
    label: String,
    value: String?,
    onClick: () -> Unit = {},
    valueContent: (@Composable () -> Unit)? = null,
    chevrons: Boolean = false,
    onStep: (Int) -> Unit,
) {
    var focused by remember { mutableStateOf(false) }
    val shape = RoundedCornerShape(12.u)
    Surface(
        onClick = onClick,
        modifier = Modifier
            .padding(horizontal = 14.u, vertical = 4.u)
            .fillMaxWidth()
            .focusRequester(focus)
            .onFocusChanged { focused = it.hasFocus }
            .onKeyEvent { event ->
                val native = event.nativeKeyEvent
                if (native.action != KeyEvent.ACTION_DOWN) return@onKeyEvent false
                when (native.keyCode) {
                    KeyEvent.KEYCODE_DPAD_LEFT -> { onStep(-1); true }
                    KeyEvent.KEYCODE_DPAD_RIGHT -> { onStep(1); true }
                    else -> false
                }
            },
        shape = ClickableSurfaceDefaults.shape(shape),
        colors = ClickableSurfaceDefaults.colors(
            containerColor = Color.Transparent,
            contentColor = Ink,
            focusedContainerColor = Accent,
            focusedContentColor = Color(0xFF1B1300),
        ),
        scale = ClickableSurfaceDefaults.scale(focusedScale = 1f),
    ) {
        Row(
            Modifier.padding(horizontal = 14.u, vertical = 12.u),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Text(label, fontSize = 24.t, modifier = Modifier.weight(0.42f), maxLines = 1, overflow = TextOverflow.Ellipsis)
            Row(Modifier.weight(0.58f), verticalAlignment = Alignment.CenterVertically) {
                if (chevrons) StepMark("‹", focused)
                Box(Modifier.weight(1f)) {
                    if (valueContent != null) valueContent() else Text(
                        value.orEmpty(),
                        fontSize = 24.t,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis,
                    )
                }
                if (chevrons) StepMark("›", focused)
            }
        }
    }
}

@Composable
private fun StepMark(symbol: String, focused: Boolean) {
    Text(
        symbol,
        color = if (focused) Color.Unspecified else Muted,
        fontSize = 24.t,
        modifier = Modifier.padding(horizontal = 4.u),
    )
}

@Composable
private fun PresetList(presets: List<VizPreset>, current: String?, onPick: (VizPreset) -> Unit) {
    val selectedFocus = remember { FocusRequester() }
    val targetId = presets.firstOrNull { it.id == current }?.id ?: presets.firstOrNull()?.id
    LaunchedEffect(targetId) {
        delay(40)
        runCatching { selectedFocus.requestFocus() }
    }
    Column(Modifier.fillMaxWidth().verticalScroll(rememberScrollState())) {
        Text("Preset", color = Ink, fontSize = 24.t, modifier = Modifier.padding(horizontal = 18.u, vertical = 8.u))
        Column(Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(4.u)) {
            presets.forEach { preset ->
                key(preset.id) {
                    val shape = RoundedCornerShape(12.u)
                    Surface(
                        onClick = { onPick(preset) },
                        modifier = Modifier
                            .padding(horizontal = 14.u)
                            .fillMaxWidth()
                            .then(if (preset.id == targetId) Modifier.focusRequester(selectedFocus) else Modifier),
                        shape = ClickableSurfaceDefaults.shape(shape),
                        colors = ClickableSurfaceDefaults.colors(
                            containerColor = if (preset.id == current) Color(0x22FFD27A) else Color.Transparent,
                            contentColor = Ink,
                            focusedContainerColor = Accent,
                            focusedContentColor = Color(0xFF1B1300),
                        ),
                        scale = ClickableSurfaceDefaults.scale(focusedScale = 1f),
                    ) {
                        Text(
                            preset.name,
                            fontSize = 24.t,
                            modifier = Modifier.fillMaxWidth().padding(horizontal = 14.u, vertical = 12.u),
                            maxLines = 2, // the literal preset names are long on purpose; never hide half of one
                            overflow = TextOverflow.Ellipsis,
                        )
                    }
                }
            }
        }
    }
}

@Composable
private fun SourceList(sources: List<VizSource>, current: String?, onPick: (VizSource) -> Unit) {
    val selectedFocus = remember { FocusRequester() }
    val targetId = sources.firstOrNull { it.id == current }?.id ?: sources.firstOrNull()?.id
    LaunchedEffect(targetId) {
        delay(40)
        runCatching { selectedFocus.requestFocus() }
    }
    Column(Modifier.fillMaxWidth().verticalScroll(rememberScrollState())) {
        Text("Music source", color = Ink, fontSize = 24.t, modifier = Modifier.padding(horizontal = 18.u, vertical = 8.u))
        Column(Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(4.u)) {
            sources.forEach { source ->
                key(source.id) {
                    val shape = RoundedCornerShape(12.u)
                    Surface(
                        onClick = { onPick(source) },
                        modifier = Modifier
                            .padding(horizontal = 14.u)
                            .fillMaxWidth()
                            .then(if (source.id == targetId) Modifier.focusRequester(selectedFocus) else Modifier),
                        shape = ClickableSurfaceDefaults.shape(shape),
                        colors = ClickableSurfaceDefaults.colors(
                            containerColor = if (source.id == current) Color(0x22FFD27A) else Color.Transparent,
                            contentColor = Ink,
                            focusedContainerColor = Accent,
                            focusedContentColor = Color(0xFF1B1300),
                        ),
                        scale = ClickableSurfaceDefaults.scale(focusedScale = 1f),
                    ) {
                        Row(
                            Modifier.fillMaxWidth().padding(horizontal = 14.u, vertical = 12.u),
                            verticalAlignment = Alignment.CenterVertically,
                        ) {
                            if (source.playing) {
                                Box(
                                    Modifier
                                        .padding(end = 10.u)
                                        .size(10.u)
                                        .clip(CircleShape)
                                        .background(Color(0xFF7DFFB3)),
                                )
                            }
                            Text(source.name, fontSize = 24.t, maxLines = 1, overflow = TextOverflow.Ellipsis)
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun PaletteValue(choices: List<PaletteChoice>, shown: Any?) {
    val colors = colorList(shown)
    val name = choices.firstOrNull { sameColors(it.colors, colors) }?.name
        ?: if (colors.isEmpty()) "Preset's own colours" else "Custom"
    Row(verticalAlignment = Alignment.CenterVertically) {
        colors.take(4).forEach { hex ->
            val color = runCatching { Color(android.graphics.Color.parseColor(hex)) }.getOrDefault(Faint)
            Box(
                Modifier
                    .padding(end = 6.u)
                    .size(20.u)
                    .clip(CircleShape)
                    .background(color)
                    .border(2.u, Color.White.copy(alpha = 0.45f), CircleShape),
            )
        }
        Text(
            name,
            fontSize = 24.t,
            maxLines = 1,
            overflow = TextOverflow.Ellipsis,
            modifier = Modifier.weight(1f, fill = false),
        )
    }
}

private fun <T> stepIndexed(items: List<T>, currentId: String?, direction: Int, id: (T) -> String, onPick: (T) -> Unit) {
    if (items.isEmpty() || direction == 0) return
    val index = items.indexOfFirst { id(it) == currentId }.let { if (it < 0) 0 else it }
    onPick(items[(index + direction).floorMod(items.size)])
}

private fun stepColors(choices: List<PaletteChoice>, shown: Any?, direction: Int, onPick: (PaletteChoice) -> Unit) {
    if (choices.isEmpty() || direction == 0) return
    val colors = colorList(shown)
    val index = choices.indexOfFirst { sameColors(it.colors, colors) }.let { if (it < 0) 0 else it }
    onPick(choices[(index + direction).floorMod(choices.size)])
}

private fun neighbor(presets: List<VizPreset>, current: String?, direction: Int): VizPreset? {
    if (presets.isEmpty()) return null
    val index = presets.indexOfFirst { it.id == current }.let { if (it < 0) 0 else it }
    return presets[(index + direction).floorMod(presets.size)]
}

private fun presetLabel(presets: List<VizPreset>, id: String?): String =
    presets.firstOrNull { it.id == id }?.name ?: id ?: "—"

private fun overlayLabel(overlays: List<VizOverlay>, id: String?): String =
    overlays.firstOrNull { it.id == id }?.name ?: id ?: "—"

private fun nextPreset(presets: List<VizPreset>, id: String?): String =
    neighbor(presets, id, 1)?.name ?: "—"

private fun brightnessLabel(value: Any?, options: VizOptions?): String {
    val number = value as? Double ?: return "—"
    return formatBrightness(number.coerceIn(options?.brightnessMin ?: 0.0, options?.brightnessMax ?: 1.0))
}

private fun lyricLabel(value: Any?): String = formatLyric((value as? Int) ?: 0)

private fun colorList(shown: Any?): List<String> = when (shown) {
    is List<*> -> shown.mapNotNull { it as? String }
    else -> emptyList()
}

private fun valuesMatch(settings: VizValues, key: String, value: Any?): Boolean = when (key) {
    "preset" -> settings.preset == value
    "overlay" -> settings.overlay == value
    "brightness" -> {
        val have = settings.brightness
        val want = value as? Double
        have != null && want != null && abs(have - want) < 0.001
    }
    "lyric_offset_ms" -> settings.lyricOffsetMs == value
    "colors" -> value is List<*> && sameColors(settings.colors, value.mapNotNull { it as? String })
    "source" -> settings.source == value
    else -> false
}

private fun Int.floorMod(size: Int): Int = ((this % size) + size) % size
