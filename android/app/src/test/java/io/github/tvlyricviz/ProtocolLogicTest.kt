package io.github.tvlyricviz

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ProtocolLogicTest {
    @Test
    fun headerRoundTrip() {
        val packet = header(flags = 0x03, epoch = 0x0102, seq = 0x01020304L, mediaUs = -5, showUs = 99, payload = byteArrayOf(9, 8))
        val h = FrameHeader()
        assertTrue(h.parse(packet))
        assertEquals(24, h.headerLen)
        assertTrue(h.keyframe)
        assertTrue(h.discontinuity)
        assertEquals(0x0102, h.epoch)
        assertEquals(0x01020304L, h.seq)
        assertEquals(-5L, h.mediaUs)
        assertEquals(99L, h.showUs)
        assertEquals(9, packet[24].toInt())
    }

    @Test
    fun headerSkipsALongerPrefix() {
        val packet = header(headerLen = 28, epoch = 7, seq = 3, showUs = 1)
        val h = FrameHeader()
        assertTrue(h.parse(packet))
        assertEquals(28, h.headerLen)
        assertEquals(7, h.epoch)
        assertFalse(h.parse(ByteArray(10)))
        val tooShort = ByteArray(20)
        tooShort[0] = 20
        assertFalse(h.parse(tooShort))
    }

    @Test
    fun clockUsesMinRttInsideTheWindowAndIgnoresSlowSamples() {
        val clock = ClockSync()
        assertNull(clock.add(t0 = 0, t1 = 0, t2 = 100, t3 = 10, nano = 0))
        val good = clock.add(t0 = 1_000_000, t1 = 1_000_100, t2 = 1_000_150, t3 = 1_000_300, nano = 5_000_000_000)
        assertEquals(250L, good!!.rttUs)
        assertEquals(-25L, good.offsetUs)
        clock.add(t0 = 0, t1 = 0, t2 = 0, t3 = 300_000, nano = 1)
        assertEquals(250L, clock.best()!!.rttUs)
        assertEquals(-25L, clock.best()!!.offsetUs)
        val onlySlow = ClockSync()
        onlySlow.add(t0 = 0, t1 = 0, t2 = 0, t3 = 250_000, nano = 9)
        assertEquals(250_000L, onlySlow.best()!!.rttUs)
    }

    @Test
    fun clockWindowKeepsSixteenAndAnchorIgnoresAWallStep() {
        val clock = ClockSync()
        repeat(20) { i ->
            val t0 = i * 1_000_000L
            clock.add(t0, t0 + 1_000, t0 + 1_100, t0 + 1_200 + i, nano = 1_000_000_000L + i)
        }
        assertEquals(16, clock.size())
        val best = clock.best()!!
        val render = clock.renderNs(best.wallUs + best.offsetUs + 1_000_000)
        val again = clock.renderNs(best.wallUs + best.offsetUs + 1_000_000)
        assertEquals(render, again)
        assertEquals(best.nano + 1_000_000L * 1_000, render)
    }

    @Test
    fun scheduleDropsLateFramesUnlessTheScreenHasBeenEmpty() {
        val plan = ReleasePlan()
        planRelease(plan, showUs = 0, offsetUs = 0, nowWallUs = 5_000_000, nowNano = 10, anchorWallUs = 0, anchorNano = 0, framePeriodUs = 33_333, sinceLastShowUs = 0, haveClock = true)
        assertEquals(ReleasePlan.NOW, plan.kind)
        planRelease(plan, showUs = 1_000_000, offsetUs = 0, nowWallUs = 1_000_000, nowNano = 50, anchorWallUs = 0, anchorNano = 0, framePeriodUs = 33_333, sinceLastShowUs = 0, haveClock = false)
        assertEquals(ReleasePlan.NOW, plan.kind)
        planRelease(plan, showUs = 1_000_000, offsetUs = 0, nowWallUs = 1_100_000, nowNano = 80, anchorWallUs = 0, anchorNano = 0, framePeriodUs = 33_333, sinceLastShowUs = 0, haveClock = true)
        assertEquals(ReleasePlan.DROP, plan.kind)
        planRelease(plan, showUs = 1_000_000, offsetUs = 0, nowWallUs = 1_100_000, nowNano = 80, anchorWallUs = 0, anchorNano = 0, framePeriodUs = 33_333, sinceLastShowUs = 250_000, haveClock = true)
        assertEquals(ReleasePlan.NOW, plan.kind)
        planRelease(plan, showUs = 3_000_000, offsetUs = 0, nowWallUs = 1_000_000, nowNano = 80, anchorWallUs = 1_000_000, anchorNano = 80, framePeriodUs = 33_333, sinceLastShowUs = 0, haveClock = true)
        assertEquals(ReleasePlan.HOLD, plan.kind)
        planRelease(plan, showUs = 1_400_000, offsetUs = 0, nowWallUs = 1_000_000, nowNano = 1_000, anchorWallUs = 1_000_000, anchorNano = 1_000, framePeriodUs = 33_333, sinceLastShowUs = 0, haveClock = true)
        assertEquals(ReleasePlan.AT, plan.kind)
        assertEquals(1_000 + 400_000L * 1_000, plan.renderNs)
    }

    @Test
    fun feedIsImmediateWhenLateOrUnknownAndWaitsWhenEarly() {
        assertTrue(shouldFeed(0, 0, 1_000, 150_000, true))
        assertTrue(shouldFeed(500, 0, 1_000, 150_000, false))
        assertTrue(shouldFeed(1_000, 0, 1_000, 150_000, true))
        assertTrue(shouldFeed(1_100_000, 0, 1_000_000, 150_000, true))
        assertFalse(shouldFeed(2_000_000, 0, 1_000_000, 150_000, true))
    }

    @Test
    fun driftAndDecodeAheadAndFailures() {
        val drift = DriftWatch()
        repeat(9) { assertFalse(drift.note(6_000_000)) }
        assertTrue(drift.note(6_000_000))
        assertFalse(drift.note(0))
        val ahead = DecodeAhead()
        assertEquals(150_000L, ahead.us)
        repeat(20) { ahead.addLatency(500_000) }
        ahead.adapt()
        assertEquals(400_000L, ahead.us)
        val failures = FailureWindow()
        assertFalse(failures.record(0))
        assertFalse(failures.record(1_000))
        assertTrue(failures.record(2_000))
        assertFalse(failures.allow(2_000))
        assertTrue(failures.allow(12_000))
        failures.success()
        assertTrue(failures.allow(0))
    }

    @Test
    fun jitterDropsOnCountAndOnSpanUntilAKeyframe() {
        val buffer = JitterBuffer(capacity = 3, maxSpanUs = 1_000)
        assertTrue(push(buffer, show = 0, key = true))
        assertTrue(push(buffer, show = 100, key = false))
        assertTrue(push(buffer, show = 200, key = false))
        assertFalse(buffer.waitKey)
        val overflow = buffer.freeSlot()
        assertNull(overflow)
        buffer.armWaitKey()
        assertTrue(buffer.waitKey)
        assertEquals(0, buffer.count())
        assertNull(buffer.freeSlot())
        buffer.waitKey = false
        assertTrue(push(buffer, show = 0, key = true))
        val wide = JitterBuffer(capacity = 10, maxSpanUs = 1_000)
        assertTrue(push(wide, show = 100, key = true))
        assertFalse(push(wide, show = 1_200, key = false))
        assertTrue(wide.waitKey)
    }

    @Test
    fun ingressDropsTheWrongEpochGapsAndWaitsForAKeyframe() {
        val ingress = Ingress()
        assertEquals(IngressResult.DROP_EPOCH, ingress.take(1, 0, true, false))
        ingress.onConfig(3)
        assertEquals(IngressResult.DROP_UNTIL_KEY, ingress.take(3, 0, false, false))
        assertEquals(IngressResult.ACCEPT, ingress.take(3, 4, true, false))
        assertEquals(IngressResult.ACCEPT, ingress.take(3, 5, false, false))
        assertEquals(IngressResult.DROP_GAP, ingress.take(3, 8, false, false))
        assertEquals(IngressResult.ACCEPT, ingress.take(3, 9, true, false))
        assertEquals(IngressResult.ACCEPT, ingress.take(3, 20, false, true))
        assertEquals(IngressResult.ACCEPT, ingress.take(3, 21, false, false))
        assertEquals(IngressResult.DROP_EPOCH, ingress.take(4, 22, true, false))
    }

    @Test
    fun discoveryOrderRemembersTheLastHubAndFallsBack() {
        assertEquals(
            listOf("http://10.0.0.2:8787", FALLBACK_HUB),
            hubCandidates("http://10.0.0.2:8787/", null, null, "unavailable", null),
        )
        assertEquals(
            listOf("http://b", "http://a", "http://c", "http://d", FALLBACK_HUB),
            hubCandidates("http://a", "http://b", "http://c", "http://d", "http://ignored"),
        )
        assertEquals(listOf(FALLBACK_HUB), hubCandidates(null, "not a url", "", "unknown", ""))
        assertEquals(listOf("http://b", "http://a", "http://c"), knownHubCandidates("http://a/", "http://b", "http://c"))
        assertEquals(listOf(FALLBACK_HUB), knownHubCandidates(FALLBACK_HUB, null, FALLBACK_HUB + "/"))
        assertEquals(emptyList<String>(), knownHubCandidates(null, "not a url", ""))
        val full = hubCandidates("http://a", "http://b", "http://c", "http://d", null)
        assertEquals(knownHubCandidates("http://a", "http://b", "http://c"), full.take(3))
        assertTrue(acceptsHub("tv-visualizer", 1))
        assertTrue(acceptsHub("tv-visualizer", null))
        assertFalse(acceptsHub("tv-visualizer", CLIENT_PROTOCOL + 1))
        assertFalse(acceptsHub("other", 1))
        assertEquals("ws://10.0.0.75:8787/tv/stream?room=living_room&v=2", streamUrl("http://10.0.0.75:8787/", "living_room", 2))
        assertEquals("wss://hub.example/tv/stream?room=a+b&v=2", streamUrl("https://hub.example", "a b", 2))
    }

    @Test
    fun reconnectBackoffCloseCodesAndPings() {
        assertEquals(500L, backoffMs(0, 0.0))
        assertEquals(625L, backoffMs(0, 1.0))
        assertEquals(1_000L, backoffMs(1, 0.0))
        assertEquals(2_000L, backoffMs(2, 0.0))
        assertEquals(4_000L, backoffMs(3, 0.0))
        assertEquals(5_000L, backoffMs(4, 0.0))
        assertEquals(5_000L, backoffMs(9, 0.0))
        assertEquals(ClosePlan.LEAVE, planClose(4010))
        assertEquals(ClosePlan.UPDATE, planClose(4002))
        assertEquals(ClosePlan.UNKNOWN_ROOM, planClose(4004))
        assertEquals(ClosePlan.BAD_HELLO, planClose(4001))
        assertEquals(ClosePlan.RECONNECT, planClose(1001))
        assertEquals(ClosePlan.RECONNECT, planClose(4000))
        assertEquals(ClosePlan.LEAVE, planStop("off"))
        assertEquals(ClosePlan.RECONNECT, planStop("shutdown"))
        val pings = PingSchedule()
        pings.start(0)
        val gaps = ArrayList<Long>()
        var now = 0L
        repeat(8) {
            assertTrue(pings.due(now))
            pings.markSent(now)
            gaps.add(pings.nextAtMs - now)
            now = pings.nextAtMs
        }
        assertEquals(listOf(100L, 100L, 100L, 100L, 100L, 100L, 100L, 2_000L), gaps)
        assertFalse(pings.due(now - 1))
    }

    @Test
    fun idleHoldPictureAndLetterbox() {
        val idle = IdleFallback(holdMs = 20_000)
        assertFalse(idle.observe(true, 0))
        assertFalse(idle.observe(true, 19_999))
        assertTrue(idle.observe(true, 20_000))
        assertFalse(idle.observe(false, 30_000))
        assertFalse(idle.observe(true, 30_000))
        // The visualizer's own "no music" timer reads its hold time from the setting on each check.
        val quiet = IdleFallback()
        assertFalse(quiet.observe(true, 0, holdMs = 900_000))
        assertFalse(quiet.observe(true, 899_999, holdMs = 900_000))
        assertTrue(quiet.observe(true, 900_000, holdMs = 900_000))
        assertTrue(musicStopped("idle", VizStatus.Waiting("hub", "Nothing playing")))
        assertTrue(musicStopped("paused", VizStatus.Waiting("hub", "Paused")))
        assertTrue(musicStopped("playing", VizStatus.Unreachable("hub")))
        assertFalse(musicStopped("playing", VizStatus.Playing))
        assertFalse(musicStopped("starting", VizStatus.Waiting("hub", "Starting")))
        val hold = PictureHold(holdMs = 2_000)
        assertFalse(hold.cover(true, 0))
        assertTrue(hold.cover(true, 2_000))
        assertFalse(hold.cover(false, 9_000))
        val wide = letterbox(1920, 1080, 1920, 800)
        assertEquals(0, wide.left)
        assertEquals(140, wide.top)
        assertEquals(800, wide.bottom - wide.top)
        val tall = letterbox(1920, 1080, 1000, 1080)
        assertEquals(460, tall.left)
        assertEquals(1000, tall.right - tall.left)
        assertEquals(Letterbox(0, 0, 1920, 1080), letterbox(1920, 1080, 1920, 1080))
    }

    @Test
    fun valuesPalettesCodecNamesAndInputSize() {
        assertEquals("Soft Ribbons", matchSelectOption(listOf("Soft Ribbons", "Grid"), "soft-ribbons", "soft ribbons"))
        assertEquals("soft-ribbons", matchSelectOption(listOf("Soft Ribbons"), "soft-ribbons", "other"))
        assertEquals("soft-ribbons", matchSelectOption(emptyList(), "soft-ribbons", "Soft"))
        assertEquals(85.0, scaleNumber(0.85, 100.0), 0.001)
        assertEquals(0.85, scaleNumber(0.85, 1.0), 0.001)
        assertEquals(0.85, scaleNumber(0.85, 1.5), 0.001)
        assertEquals(1.0, stepValue(0.95, 1, 0.0, 1.0, 0.05), 0.001)
        assertEquals(150, stepInt(100, 1, -2_000, 2_000, 50))
        assertEquals("85%", formatBrightness(0.85))
        assertEquals("100 ms later", formatLyric(-100))
        assertEquals("On time", formatLyric(0))
        assertEquals("150 ms earlier", formatLyric(150))
        assertArrayEquals(intArrayOf(255, 106, 0), rgbOf("#ff6a00"))
        assertNull(rgbOf("red"))
        assertEquals(1 shl 20, initialMaxInputSize(100, 100))
        assertEquals(6 shl 20, initialMaxInputSize(8000, 8000))
        assertTrue(grownMaxInputSize(1 shl 20, 2 shl 20) >= 2 shl 20)
        assertTrue(softwareByName("OMX.google.h264.decoder"))
        assertTrue(softwareByName("c2.android.avc.decoder"))
        assertFalse(softwareByName("OMX.MTK.VIDEO.DECODER.AVC"))
        assertEquals("baseline", avcProfileName(0x01))
        assertEquals("constrained_baseline", avcProfileName(0x10000))
        assertEquals("high", avcProfileName(0x08))
        assertEquals("main10", hevcProfileName(0x02))
        assertEquals("4.2", avcLevelName(0x2000))
        assertEquals("5.1", hevcLevelName(0x10000))
        assertEquals("4.2", maxLevelName(listOf(0x800, 0x2000), hevc = false))
        assertEquals("OMX.MTK.VIDEO.DECODER.AVC", preferHardware("OMX.google.h264.decoder", listOf("OMX.MTK.VIDEO.DECODER.AVC"), listOf("OMX.google.h264.decoder")))
        assertEquals("c2.android.avc.decoder", preferHardware(null, emptyList(), listOf("c2.android.avc.decoder")))
        val choices = paletteChoices(listOf(listOf("#ffd27a", "#f7f3ec", "#c47b4a", "#1b1308"), listOf("#111111", "#222222", "#333333", "#444444")))
        assertEquals("Preset's own colours", choices.first().name)
        assertEquals("Firefly", choices[1].name)
        assertEquals("Swatch 2", choices[2].name)
        assertTrue(choices.none { it.name == "Firefly" && it !== choices[1] })
        assertEquals("switch.visualizer_living_room_showing", roomShowingEntity("living-room"))
    }

    @Test
    fun statusMergeAndCaptions() {
        val playing = mergeStatus(VizStatus.Connecting("hub"), "playing", connected = true, shownThisEpoch = true, hub = "hub")
        assertEquals(VizStatus.Playing, playing)
        val starting = mergeStatus(VizStatus.Connecting("hub"), "playing", connected = true, shownThisEpoch = false, hub = "hub")
        assertEquals(VizStatus.Waiting("hub", "Starting"), starting)
        val idle = mergeStatus(VizStatus.Playing, "idle", connected = true, shownThisEpoch = true, hub = "hub")
        assertEquals(VizStatus.Waiting("hub", "Nothing playing"), idle)
        val stuck = mergeStatus(VizStatus.UpdateNeeded, "playing", connected = true, shownThisEpoch = true, hub = "hub")
        assertEquals(VizStatus.UpdateNeeded, stuck)
        assertEquals("Looking for the visualizer…", statusCaption(VizStatus.Locating))
        assertEquals("Nothing playing", statusCaption(VizStatus.Waiting("h", "Nothing playing")))
        assertEquals("Reconnecting…", statusCaption(VizStatus.Reconnecting("silent")))
        assertEquals("Can't reach the visualizer — retrying", statusCaption(VizStatus.Unreachable("down")))
        assertEquals("Update the TV app", statusCaption(VizStatus.UpdateNeeded))
        assertEquals("This room (patio) isn't set up for the visualizer", statusCaption(VizStatus.UnknownRoom("patio")))
        assertEquals("Can't play this stream on this TV", statusCaption(VizStatus.DecoderFailed("x")))
        assertNull(statusCaption(VizStatus.Playing))
        val window = PercentileWindow(4)
        listOf(1.0, 2.0, 3.0, 4.0, 10.0).forEach { window.add(it) }
        assertEquals(10.0, window.percentile(1.0)!!, 0.001)
        assertEquals(2.0, window.percentile(0.0)!!, 0.001)
    }

    @Test
    fun paletteEchoFromHomeAssistantMatchesWithinRounding() {
        // HA stores light colours as hue/saturation, so #ff6a00 can come back as #ff6900.
        assertTrue(sameColors(listOf("#ff6a00", "#3A86FF"), listOf("#ff6900", "#3a86ff")))
        assertFalse(sameColors(listOf("#ff6a00"), listOf("#ff0000")))
        assertFalse(sameColors(listOf("#ff6a00"), listOf("#ff6a00", "#000000")))
        assertTrue(sameColors(emptyList(), emptyList()))
    }

    @Test
    fun helloFallsBackFrom4To1() {
        assertEquals(4, CLIENT_PROTOCOL)
        assertEquals(3, refusedHelloProtocol(4))
        assertEquals(2, refusedHelloProtocol(3))
        assertEquals(1, refusedHelloProtocol(2))
        assertEquals(1, refusedHelloProtocol(1))
        assertEquals(3, retryHelloProtocol(4))
        assertEquals(2, retryHelloProtocol(3))
        assertEquals(1, retryHelloProtocol(2))
        assertEquals(4, retryHelloProtocol(1))
    }

    @Test
    fun decoderKnobsOmitAdaptiveKeysAndGateBySdk() {
        val off = parseDecoderKnobsText(
            """{"view":"texture","adaptive":false,"low_latency":true,"operating_rate":30,"priority":0,"max_input":4194304,"name":"OMX.MS.HEVC.Decoder"}""",
        )
        assertEquals("texture", off.view)
        assertFalse(off.adaptive)
        assertTrue(off.lowLatency)
        assertEquals(30, off.operatingRate)
        assertEquals(0, off.priority)
        assertEquals(4194304, off.maxInput)
        assertEquals("OMX.MS.HEVC.Decoder", off.name)
        val (entries, applied) = decoderFormatEntries(off, sdk = 25, adaptiveWanted = true, adaptiveMaxW = 3840, adaptiveMaxH = 2160, computedMaxInput = 1 shl 20)
        assertTrue(entries.none { it.key == "max-width" || it.key == "max-height" })
        assertTrue(entries.none { it.key == "low-latency" })
        assertEquals(30, entries.first { it.key == "operating-rate" }.value)
        assertEquals(0, entries.first { it.key == "priority" }.value)
        assertEquals(4194304, entries.first { it.key == "max-input-size" }.value)
        assertFalse(applied.adaptive)
        assertFalse(applied.lowLatency)
        assertEquals("texture", applied.view)
        val on34 = decoderFormatEntries(
            parseDecoderKnobsText("""{"low_latency":true,"adaptive":true}"""),
            sdk = 34,
            adaptiveWanted = true,
            adaptiveMaxW = 1920,
            adaptiveMaxH = 1080,
            computedMaxInput = 1 shl 20,
        )
        assertEquals(1, on34.first.first { it.key == "low-latency" }.value)
        assertEquals(1920, on34.first.first { it.key == "max-width" }.value)
        assertTrue(on34.second.adaptive)
        assertTrue(on34.second.lowLatency)
        assertEquals("surface", parseDecoderKnobsText("{}").view)
        assertTrue(parseDecoderKnobsText("{}").adaptive)
        assertEquals("surface", parseDecoderKnobsText("""{"view":"nope"}""").view)
        assertTrue(appliedOptsText(applied).contains("\"adaptive\":false"))
        assertTrue(appliedOptsText(applied).contains("\"view\":\"texture\""))
    }

    @Test
    fun renderTimestampMapsToMediaUsExactly() {
        val map = RenderStampMap()
        map.put(5_000_000_000L, 47_766_667L, 4)
        map.put(5_000_000_001L, 48_100_000L, 4)
        assertEquals(47_766_667L, map.lookup(5_000_000_000L)!!.mediaUs)
        assertEquals(4, map.lookup(5_000_000_000L)!!.epoch)
        assertEquals(48_100_000L, map.lookup(48_100_000L * 1000)!!.mediaUs)
        assertNull(map.lookup(5_000_000_002L))
        assertNull(map.lookup(0L))
        map.clear()
        assertNull(map.lookup(5_000_000_000L))
        assertEquals("busy", checkBlock(sdk = 25, switching = true, inProgress = false))
        assertEquals("busy", checkBlock(sdk = 34, switching = false, inProgress = true))
        assertEquals("unsupported", checkBlock(sdk = 22, switching = false, inProgress = false))
        assertNull(checkBlock(sdk = 25, switching = false, inProgress = false))
        val req = decodeCheckRequest(9, 99, -1, 8000, 1, 50)
        assertEquals(8, req.count)
        assertEquals(0L, req.spacingMs)
        assertEquals(1920, req.width)
        assertEquals(16, req.height)
        assertEquals(200L, req.holdMs)
    }

    @Test
    fun hubExtraAcceptsOnlyPrivateAndTailscale() {
        assertEquals("http://10.0.0.75:8787", acceptedHubExtra("http://10.0.0.75:8787"))
        assertEquals("http://10.0.0.75:8787", acceptedHubExtra("  http://10.0.0.75:8787/ "))
        assertEquals("http://10.1.2.3:9", acceptedHubExtra("http://10.1.2.3:9"))
        assertEquals("http://172.16.0.1:80", acceptedHubExtra("http://172.16.0.1:80"))
        assertEquals("http://127.0.0.1:8787", acceptedHubExtra("http://127.0.0.1:8787"))
        assertEquals("http://localhost:8787", acceptedHubExtra("http://localhost:8787"))
        assertEquals("http://[::1]:8787", acceptedHubExtra("http://[::1]:8787"))
        assertEquals("http://100.64.0.1:8787", acceptedHubExtra("http://100.64.0.1:8787"))
        assertEquals("http://100.127.255.1:1", acceptedHubExtra("http://100.127.255.1:1"))
        assertNull(acceptedHubExtra("http://100.63.0.1:8787"))
        assertNull(acceptedHubExtra("http://100.128.0.1:8787"))
        assertNull(acceptedHubExtra("http://8.8.8.8:8787"))
        assertNull(acceptedHubExtra("http://172.15.0.1:80"))
        assertNull(acceptedHubExtra("http://172.32.0.1:80"))
        assertNull(acceptedHubExtra("http://10.0.0.256:8787"))
        assertNull(acceptedHubExtra("https://10.0.0.75:8787"))
        assertNull(acceptedHubExtra("http://10.0.0.75"))
        assertNull(acceptedHubExtra("http://evil.example:8787"))
        assertNull(acceptedHubExtra("http://10.0.0.75:8787/tv"))
        assertNull(acceptedHubExtra("http://user@10.0.0.75:8787"))
        assertNull(acceptedHubExtra(null))
        assertNull(acceptedHubExtra(""))
    }

    @Test
    fun homeHijackLeavesTheVisualizerAndTheAppItReturnsToAlone() {
        assertTrue(homeHijackBlocked(inFrontNow = true, now = 10_000, openingUntil = 0, returnQuietUntil = 0))
        assertTrue(homeHijackBlocked(inFrontNow = false, now = 1_000, openingUntil = 4_000, returnQuietUntil = 0))
        assertTrue(homeHijackBlocked(inFrontNow = false, now = 5_000, openingUntil = 0, returnQuietUntil = 9_000))
        assertFalse(homeHijackBlocked(inFrontNow = false, now = 9_000, openingUntil = 4_000, returnQuietUntil = 9_000))
        assertFalse(visualizerStartUsesPendingIntent(25))
        assertFalse(visualizerStartUsesPendingIntent(28))
        assertFalse(visualizerStartUsesPendingIntent(33))
        assertTrue(visualizerStartUsesPendingIntent(34))
        val manifest = listOf(
            java.io.File("src/main/AndroidManifest.xml"),
            java.io.File("app/src/main/AndroidManifest.xml"),
        ).first { it.isFile }.readText()
        val block = manifest.substringAfter("android:name=\".VisualizerActivity\"").substringBefore("</activity>")
        assertTrue(block.contains("android:exported=\"true\""))
        assertTrue(block.contains("android:launchMode=\"singleTask\""))
        assertTrue(block.contains("android:taskAffinity=\"io.github.tvlyricviz.visualizer\""))
        assertTrue(block.contains("android:excludeFromRecents=\"true\""))
        assertFalse(block.contains("FLAG_TURN_SCREEN_ON"))
    }

    @Test
    fun sourceCyclePutsAutoThenRoomAndMarksWhoIsPlaying() {
        val sources = listOf(
            VizSource("patio", "Patio Speaker", room = false, playing = true),
            VizSource("bed", "Bedroom Speaker", room = true, playing = false),
            VizSource("auto", "Auto", room = false, playing = false),
            VizSource("lr", "Living Room Speaker", room = true, playing = false),
        )
        assertEquals(listOf("auto", "bed", "lr", "patio"), orderedSources(sources).map { it.id })
        assertEquals("bed", cycleSource(sources, "auto", 1)!!.id)
        assertEquals("auto", cycleSource(sources, "patio", 1)!!.id)
        assertEquals("patio", cycleSource(sources, "lr", 1)!!.id)
        assertEquals("auto", cycleSource(sources, "bed", -1)!!.id)
        assertEquals("lr", cycleSource(sources, "bed", 1)!!.id)
        assertEquals("auto", cycleSource(sources, null, 1)!!.id)
        assertNull(cycleSource(emptyList(), "auto", 1))
        assertEquals("● Patio Speaker", sourceMarkedName(sources.first()))
        assertEquals("Bedroom Speaker", sourceMarkedName(sources[1]))
    }

    @Test
    fun listeningLineHoldsForFiveSecondsThenShowsWhyItIsIdle() {
        val roomPlayer = ListeningNow("up1", "Bedroom Speaker", "room", true)
        val chosen = ListeningNow("up1", "Bedroom Speaker", "chosen", false)
        val none = ListeningNow(null, "", "none", false)
        assertEquals("Listening to Bedroom Speaker", cornerCaption(VizStatus.Playing, roomPlayer, 0))
        assertEquals("Listening to Bedroom Speaker", cornerCaption(VizStatus.Playing, roomPlayer, 4_999))
        assertNull(cornerCaption(VizStatus.Playing, roomPlayer, 5_000))
        assertEquals("Nothing playing in the house", cornerCaption(VizStatus.Waiting("h", "Nothing playing"), none, 0))
        assertEquals("Nothing playing on Bedroom Speaker", cornerCaption(VizStatus.Waiting("h", "Nothing playing"), chosen, 9_000))
        assertEquals("Listening to Bedroom Speaker", cornerCaption(VizStatus.Waiting("h", "Nothing playing"), chosen.copy(name = "Bedroom Speaker", why = "chosen"), 100))
        assertEquals("Paused", cornerCaption(VizStatus.Waiting("h", "Paused"), none, 0))
        assertEquals("Reconnecting…", cornerCaption(VizStatus.Reconnecting("x"), roomPlayer, 0))
        assertTrue(listeningChanged(null, roomPlayer))
        assertFalse(listeningChanged(roomPlayer, roomPlayer))
        assertTrue(listeningChanged(roomPlayer, roomPlayer.copy(why = "house")))
        assertFalse(listeningChanged(roomPlayer, null))
    }

    @Test
    fun epochSwitchKeepsOldFramesAndWaitsForTheNewKeyframe() {
        val sw = StreamSwitch()
        assertEquals(ConfigEffect.RESET, sw.onConfig(epochCfg(1), decoderAlive = false, reconnect = false))
        assertEquals(IngressResult.ACCEPT, sw.onFrame(1, 0, true, false).result)
        assertEquals(IngressResult.ACCEPT, sw.onFrame(1, 1, false, false).result)
        val next = epochCfg(epoch = 2, codec = "hevc", mime = "video/hevc", width = 2560, height = 1440)
        assertEquals(ConfigEffect.SEAMLESS, sw.onConfig(next, decoderAlive = true, reconnect = false))
        // Frames already in the old epoch stay acceptable. The new epoch waits for its keyframe.
        assertEquals(IngressResult.ACCEPT, sw.onFrame(1, 2, false, false).result)
        assertEquals(IngressResult.DROP_UNTIL_KEY, sw.onFrame(2, 0, false, false).result)
        val key = sw.onFrame(2, 1, true, false)
        assertEquals(IngressResult.ACCEPT, key.result)
        assertEquals(2, key.epoch)
        assertEquals(HeadAction.FEED, sw.headAction(1, runningEpoch = 1))
        assertEquals(HeadAction.SWITCH, sw.headAction(2, runningEpoch = 1))
        sw.onSwitched(2)
        assertEquals(HeadAction.FEED, sw.headAction(2, runningEpoch = 2))
        assertEquals(HeadAction.DROP, sw.headAction(1, runningEpoch = 2))
    }

    @Test
    fun configBeforeFramesAndASupersededMiddleEpoch() {
        val sw = StreamSwitch()
        sw.onConfig(epochCfg(1), decoderAlive = false, reconnect = false)
        sw.onFrame(1, 0, true, false)
        // A frame of an epoch we have not been told about yet is dropped.
        assertEquals(IngressResult.DROP_EPOCH, sw.onFrame(4, 0, true, false).result)
        assertEquals(ConfigEffect.SEAMLESS, sw.onConfig(epochCfg(4), decoderAlive = true, reconnect = false))
        // The config is armed before its frames: old frames continue, new ones start at a keyframe.
        assertEquals(IngressResult.ACCEPT, sw.onFrame(1, 1, false, false).result)
        assertEquals(IngressResult.DROP_UNTIL_KEY, sw.onFrame(4, 0, false, false).result)
        // A second config arrives before epoch 4 ever produced a frame. Epoch 4 is abandoned.
        assertEquals(ConfigEffect.SEAMLESS, sw.onConfig(epochCfg(5), decoderAlive = true, reconnect = false))
        assertEquals(IngressResult.DROP_EPOCH, sw.onFrame(4, 0, true, false).result)
        assertEquals(HeadAction.DROP, sw.headAction(4, runningEpoch = 1))
        assertEquals(IngressResult.ACCEPT, sw.onFrame(5, 3, true, false).result)
        assertEquals(HeadAction.SWITCH, sw.headAction(5, runningEpoch = 1))
    }

    @Test
    fun sameEpochIsIgnoredAndReconnectOrV2Resets() {
        val sw = StreamSwitch()
        val first = epochCfg(3)
        assertEquals(ConfigEffect.RESET, sw.onConfig(first, decoderAlive = false, reconnect = false))
        assertEquals(IngressResult.ACCEPT, sw.onFrame(3, 0, true, false).result)
        assertEquals(ConfigEffect.IGNORE, sw.onConfig(epochCfg(epoch = 3, width = 1280, height = 720), decoderAlive = true, reconnect = false))
        assertEquals(IngressResult.ACCEPT, sw.onFrame(3, 1, false, false).result)
        // A hub that only speaks protocol 2 still resets on a new epoch.
        val v2 = StreamSwitch()
        v2.onConfig(epochCfg(epoch = 1, protocol = 2), decoderAlive = false, reconnect = false)
        v2.onFrame(1, 0, true, false)
        assertEquals(ConfigEffect.RESET, v2.onConfig(epochCfg(epoch = 2, protocol = 2), decoderAlive = true, reconnect = false))
        assertEquals(IngressResult.DROP_EPOCH, v2.onFrame(1, 1, true, false).result)
        assertEquals(IngressResult.ACCEPT, v2.onFrame(2, 0, true, false).result)
        // Reconnect resets even on protocol 3, including when the hello itself was protocol 3
        // and the config object still says 2.
        assertEquals(ConfigEffect.RESET, sw.onConfig(epochCfg(epoch = 9, protocol = 2), decoderAlive = true, reconnect = true, clientProtocol = 3))
        assertEquals(IngressResult.DROP_EPOCH, sw.onFrame(3, 2, true, false).result)
        assertEquals(IngressResult.ACCEPT, sw.onFrame(9, 0, true, false).result)
        val live = StreamSwitch()
        live.onConfig(epochCfg(epoch = 1, protocol = 2), decoderAlive = false, reconnect = false, clientProtocol = 3)
        assertEquals(ConfigEffect.SEAMLESS, live.onConfig(epochCfg(epoch = 2, protocol = 2), decoderAlive = true, reconnect = false, clientProtocol = 3))
        val disc = live.onFrame(1, 4, true, true)
        assertEquals(IngressResult.ACCEPT, disc.result)
        assertTrue(disc.clearSchedule)
    }

    @Test
    fun reconcileShowingSwitch() {
        val now = 1_700_000_000_000L
        assertTrue(shouldReconcileShowing("on", now, now, inFront = false, enabled = true))
        assertFalse(shouldReconcileShowing("off", now, now, inFront = false, enabled = true))
        assertFalse(shouldReconcileShowing("on", now - 120_001, now, inFront = false, enabled = true))
        assertTrue(shouldReconcileShowing("on", now - 120_000, now, inFront = false, enabled = true))
        assertTrue(shouldReconcileShowing("on", now + 60_000, now, inFront = false, enabled = true))
        assertFalse(shouldReconcileShowing("on", now, now, inFront = true, enabled = true))
        assertFalse(shouldReconcileShowing("on", now, now, inFront = false, enabled = false))
        assertFalse(shouldReconcileShowing("on", null, now, inFront = false, enabled = true))
        assertFalse(shouldReconcileShowing("unavailable", now, now, inFront = false, enabled = true))
    }

    @Test
    fun haTimestampsAndDisplayedChoice() {
        val utc = java.time.Instant.parse("2026-11-30T10:45:00.123Z").toEpochMilli()
        assertEquals(utc, parseHaTime("2026-11-30T10:45:00.123456Z"))
        assertEquals(java.time.Instant.parse("2026-11-30T10:45:00Z").toEpochMilli(), parseHaTime("2026-11-30T10:45:00+00:00"))
        assertEquals(utc, parseHaTime("2026-11-30T12:45:00.123456+02:00"))
        assertEquals(utc, parseHaTime("2026-11-30T04:45:00.123-06:00"))
        assertNull(parseHaTime("yesterday"))
        assertNull(parseHaTime(null))
        val released = DisplayedFrame(1, 10, 20, 30, "released", 1920, 1080, "h264")
        val rendered = DisplayedFrame(2, 11, 21, 31, "rendered", 1280, 720, "hevc")
        assertEquals(rendered, chooseDisplayed(rendered, released))
        assertEquals(released, chooseDisplayed(null, released))
        assertNull(chooseDisplayed(null, null))
    }
}

private fun header(
    headerLen: Int = 24,
    flags: Int = 0,
    epoch: Int = 1,
    seq: Long = 0,
    mediaUs: Long = 0,
    showUs: Long = 0,
    payload: ByteArray = byteArrayOf(1),
): ByteArray {
    val bytes = ByteArray(headerLen + payload.size)
    bytes[0] = headerLen.toByte()
    bytes[1] = flags.toByte()
    bytes[2] = (epoch shr 8).toByte()
    bytes[3] = epoch.toByte()
    writeU32(bytes, 4, seq)
    writeI64(bytes, 8, mediaUs)
    writeI64(bytes, 16, showUs)
    payload.copyInto(bytes, headerLen)
    return bytes
}

private fun writeU32(bytes: ByteArray, offset: Int, value: Long) {
    bytes[offset] = (value shr 24).toByte()
    bytes[offset + 1] = (value shr 16).toByte()
    bytes[offset + 2] = (value shr 8).toByte()
    bytes[offset + 3] = value.toByte()
}

private fun writeI64(bytes: ByteArray, offset: Int, value: Long) {
    for (i in 7 downTo 0) bytes[offset + (7 - i)] = (value shr (i * 8)).toByte()
}

private fun epochCfg(
    epoch: Int,
    protocol: Int = 3,
    codec: String = "h264",
    mime: String = "video/avc",
    width: Int = 1920,
    height: Int = 1080,
) = EpochConfig(epoch, codec, mime, width, height, 30, protocol)

private fun push(buffer: JitterBuffer, show: Long, key: Boolean): Boolean {
    val slot = buffer.freeSlot() ?: return false
    slot.showUs = show
    slot.keyframe = key
    slot.bytes = ByteArray(1)
    slot.length = 1
    return buffer.commit()
}
