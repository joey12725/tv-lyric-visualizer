package io.github.tvlyricviz

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class SmoothnessLogicTest {
    @Test
    fun hubClockSlewsSmallChangesAndSnapsLargeOnes() {
        val clock = HubClock()
        clock.add(t1Us = 1_005_000, t2Us = 1_005_000, sendNano = 0, receiveNano = 10_000_000)
        assertEquals(1_000_000_000L, clock.hubToNano(2_000_000, 10_000_000))

        // Better RTT, k moves from 1,000,000 us to 1,010,000 us. In 100 ms only 500 us is used.
        clock.add(t1Us = 1_117_500, t2Us = 1_117_500, sendNano = 105_000_000, receiveNano = 110_000_000)
        assertEquals(9_500L, clock.slewUs())
        clock.hubToNano(2_000_000, 210_000_000)
        assertEquals(9_000L, clock.slewUs())
        assertEquals(0, clock.stepCount())

        // A better sample more than 40 ms away is a genuine clock step and snaps immediately.
        clock.add(t1Us = 1_260_500, t2Us = 1_260_500, sendNano = 210_000_000, receiveNano = 211_000_000)
        assertEquals(1, clock.stepCount())
        assertEquals(0L, clock.slewUs())
    }

    @Test
    fun hubClockMappingIsMonotonicAndEvenlySpaced() {
        val clock = HubClock()
        clock.add(t1Us = 2_005_000, t2Us = 2_005_000, sendNano = 0, receiveNano = 10_000_000)
        val now = 20_000_000L
        val mapped = (0..5).map { clock.hubToNano(3_000_000L + it * 33_333L, now)!! }
        assertTrue(mapped.zipWithNext().all { (a, b) -> b > a })
        assertTrue(mapped.zipWithNext().all { (a, b) -> b - a == 33_333_000L })
    }

    @Test
    fun snapToVsyncKeepsThirtyFpsOnAnEvenTwoVsyncCadence() {
        val period = 16_666_667L
        val sampled = 1_000_000_000L
        val noise = longArrayOf(-3_000_000, 2_000_000, -1_000_000, 3_000_000, 0, -2_000_000)
        val targets = noise.indices.map { i ->
            sampled + period * 10L + period / 5L + period * 2L * i + noise[i]
        }
        val releases = targets.map { snapToVsync(it, sampled, period) }
        assertTrue(releases.zipWithNext().all { (a, b) -> b - a == period * 2L })
        assertEquals(123L, snapToVsync(123L, 0L, period))
    }

    @Test
    fun cadenceClassifiesAndSkipsBoundariesAndLongGaps() {
        val cadence = Cadence()
        val vsync = 16_666_667L
        val content = vsync * 2L
        var at = 1_000_000_000L
        cadence.note(at, 1, 0, content, vsync)
        at += vsync * 2L
        cadence.note(at, 1, 0, content, vsync) // even
        at += vsync
        cadence.note(at, 1, 0, content, vsync) // short
        at += vsync * 3L
        cadence.note(at, 1, 0, content, vsync) // long
        at += vsync * 4L
        cadence.note(at, 1, 0, content, vsync) // hitch
        cadence.note(at + vsync * 2L, 2, 0, content, vsync) // epoch boundary
        cadence.note(at + vsync * 4L, 2, 1, content, vsync) // discontinuity generation
        cadence.note(at + 700_000_000L, 2, 1, content, vsync) // gap
        val sample = cadence.snapshotAndResetPeriod()
        assertEquals(4L, sample.n)
        assertEquals(1L, sample.even)
        assertEquals(1L, sample.short)
        assertEquals(1L, sample.long)
        assertEquals(1L, sample.hitch)
        assertEquals(4L, sample.totalN)
        assertEquals(3L, sample.totalUneven)
        assertEquals(0L, cadence.snapshotAndResetPeriod().n)
    }

    @Test
    fun displayModeChooserMatchesExactMultiplesAtTheSameSize() {
        val at5994 = DisplayModeChoice(1, 1920, 1080, 59.94f)
        val at60 = DisplayModeChoice(2, 1920, 1080, 60f)
        val at50 = DisplayModeChoice(3, 1920, 1080, 50f)
        val at30 = DisplayModeChoice(4, 1920, 1080, 30f)
        val at4k60 = DisplayModeChoice(5, 3840, 2160, 60f)
        assertEquals(at60, chooseDisplayMode(at5994, listOf(at5994, at60, at30), 30f))
        assertEquals(at60, chooseDisplayMode(at60, listOf(at5994, at60, at30), 30f))
        assertEquals(at60, chooseDisplayMode(at50, listOf(at50, at60, at30), 30f))
        assertEquals(at50, chooseDisplayMode(at50, listOf(at50, at4k60), 30f))
    }
}
