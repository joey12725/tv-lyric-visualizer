"""Stream ladder, pixel budget and link health. No engines and no clock of its own."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from portal.stream_policy import (
    BuiltinRule,
    DeviceRules,
    Health,
    Offer,
    Sample,
    UP_AFTER_S,
    _Client,
    allocate,
    ceiling,
    common_ladder,
    describe,
    device_key,
    ladder_filter,
    mark_requested,
    needs_check,
    record_check,
    stream_line,
)

LIVING = {
    "display": {"width": 3840, "height": 2160, "refresh_hz": 60},
    "decoders": [
        {"mime": "video/hevc", "name": "OMX.amlogic.hevc.decoder.awesome", "hw": True,
         "max_width": 3840, "max_height": 2160, "max_fps": 60,
         "profiles": ["main", "main10"]},
        {"mime": "video/avc", "name": "OMX.amlogic.avc.decoder.awesome", "hw": True,
         "max_width": 3840, "max_height": 2160, "max_fps": 30,
         "profiles": ["baseline", "main", "high"]},
    ],
}

PATIO = {
    "display": {"modes": [[1920, 1080, 60.0]]},
    "decoders": [
        {"mime": "video/hevc", "hw": True, "max_width": 3840, "max_height": 2160,
         "max_fps": 60, "profiles": ["main", "main10"]},
        {"mime": "video/avc", "hw": True, "max_width": 1920, "max_height": 1088,
         "max_fps": 60, "profiles": ["high"]},
    ],
}

# docs/tv-protocol.md 3.1. The physical mode is 1080 even though a 4K mode is listed.
PROTOCOL = {
    "display": {"width": 1920, "height": 1080, "refresh_hz": 60.0,
                "modes": [[3840, 2160, 60.0], [1920, 1080, 60.0]]},
    "decoders": [
        {"mime": "video/avc", "name": "OMX.MTK.VIDEO.DECODER.AVC", "hw": True,
         "max_width": 1920, "max_height": 1088, "max_fps": 60,
         "profiles": ["baseline", "main", "high"]},
        {"mime": "video/hevc", "name": "OMX.MTK.VIDEO.DECODER.HEVC", "hw": True,
         "max_width": 3840, "max_height": 2160, "max_fps": 60,
         "profiles": ["main"]},
    ],
}


def names(ladder):
    return [rung.name for rung in ladder]


class CeilingTest(unittest.TestCase):
    def test_living_room_patio_protocol_and_no_caps(self):
        living = ceiling(LIVING, {"max_height": 2160, "codec": "auto"})
        self.assertEqual(living[0].name, "2160p-hevc")
        self.assertEqual(names(living), ["2160p-hevc", "1440p-hevc", "1080p-hevc", "720p-hevc"])
        patio = ceiling(PATIO, None)
        self.assertEqual(patio[0].name, "1080p-hevc")
        self.assertNotIn("2160p-hevc", names(patio))
        protocol = ceiling(PROTOCOL, None)
        self.assertEqual(protocol[0].name, "1080p-hevc")
        self.assertEqual(names(protocol), ["1080p-hevc", "720p-hevc"])
        bare = ceiling(None, None)
        self.assertEqual(names(bare), ["1080p-h264", "720p-h264"])
        self.assertEqual(names(ceiling({}, None)), names(bare))

    def test_room_limits_bitrate_and_failed_hevc(self):
        tall = ceiling(LIVING, {"max_height": 1440, "codec": "auto"})
        self.assertEqual(tall[0].name, "1440p-hevc")
        forced = ceiling(LIVING, {"codec": "h264", "max_height": 2160})
        self.assertEqual(names(forced), ["1080p-h264", "720p-h264"])
        clamped = ceiling(LIVING, {"max_height": 2160, "codec": "auto", "max_bitrate_k": 8000})
        self.assertEqual(clamped[0].bitrate_k, 8000)
        self.assertEqual(clamped[-1].bitrate_k, 4000)
        overridden = ceiling(LIVING, None, tv_rungs={"2160p-hevc": 20000})
        self.assertEqual(overridden[0].bitrate_k, 20000)
        failed = ceiling(LIVING, {"codec": "auto", "max_height": 2160}, hevc_failed=True)
        self.assertEqual(names(failed), ["1080p-h264", "720p-h264"])

    def test_decoder_limits(self):
        # A software decoder that claims 4K is ignored once any hardware decoder exists.
        caps = {"display": {"height": 2160}, "decoders": [
            {"mime": "video/hevc", "hw": False, "max_width": 3840, "max_height": 2160,
             "max_fps": 60, "profiles": ["main"]},
            {"mime": "video/hevc", "hw": True, "max_width": 1280, "max_height": 720,
             "max_fps": 30, "profiles": ["main"]},
        ]}
        self.assertEqual(ceiling(caps, None)[0].name, "720p-hevc")
        slow = {"display": {"height": 1080}, "decoders": [
            {"mime": "video/hevc", "hw": True, "max_width": 1920, "max_height": 1080,
             "max_fps": 24, "profiles": ["main"]},
            {"mime": "video/avc", "hw": True, "max_width": 1920, "max_height": 1080,
             "profiles": ["high"]},
        ]}
        self.assertEqual(ceiling(slow, None)[0].codec, "h264")
        portrait = {"display": {"height": 2160}, "decoders": [
            {"mime": "video/hevc", "hw": True, "max_width": 2160, "max_height": 3840,
             "profiles": ["main"]},
        ]}
        self.assertEqual(ceiling(portrait, None)[0].name, "2160p-hevc")
        no_main = {"display": {"height": 2160}, "decoders": [
            {"mime": "video/hevc", "hw": True, "max_width": 3840, "max_height": 2160,
             "profiles": ["main10"]},
            {"mime": "video/avc", "hw": True, "max_width": 1920, "max_height": 1080,
             "profiles": ["high"]},
        ]}
        self.assertEqual(ceiling(no_main, None)[0].name, "1080p-h264")

    def test_viewers_share_the_smaller_ladder(self):
        shared = common_ladder([ceiling(LIVING, None), ceiling(PATIO, None)])
        self.assertEqual(shared[0].name, "1080p-hevc")
        self.assertNotIn("2160p-hevc", names(shared))


class AllocateTest(unittest.TestCase):
    def setUp(self):
        self.ladder = ceiling(LIVING, None)

    def test_one_two_and_three_rooms(self):
        one = allocate([Offer("a", self.ladder, started_at=1)])
        self.assertEqual(one["a"].name, "2160p-hevc")
        self.assertEqual(one.reasons["a"], "one room: best for this TV")

        two = allocate([
            Offer("a", self.ladder, started_at=1),
            Offer("b", self.ladder, started_at=2),
        ])
        # 2160p + 1440p is 12.0 MP: within the measured 12.5 MP. The room that came later steps down.
        self.assertEqual(two["a"].name, "2160p-hevc")
        self.assertEqual(two["b"].name, "1440p-hevc")
        self.assertIn("2 rooms share the GPU", two.reasons["b"])

        three = allocate([
            Offer("a", self.ladder, started_at=1),
            Offer("b", self.ladder, started_at=2),
            Offer("c", self.ladder, started_at=3),
        ])
        self.assertEqual([three[r].name for r in "abc"], ["1440p-hevc"] * 3)
        self.assertLessEqual(sum(rung.pixels for rung in three.values()), 12_500_000)
        self.assertIn("3 rooms share the GPU", three.reasons["c"])

        # living room (2160p) with the patio box (1080p panel): both at their best, 10.4 MP
        patio = [r for r in self.ladder if r.height <= 1080]
        mixed = allocate([Offer("a", self.ladder, started_at=1), Offer("p", patio, started_at=2)])
        self.assertEqual((mixed["a"].name, mixed["p"].name), ("2160p-hevc", "1080p-hevc"))

        # a smaller budget: two rooms share 1440p, three get 1440p + 1080p + 1080p
        two = allocate([Offer("a", self.ladder, started_at=1), Offer("b", self.ladder, started_at=2)], 9.0)
        self.assertEqual((two["a"].name, two["b"].name), ("1440p-hevc", "1440p-hevc"))
        three = allocate([Offer(r, self.ladder, started_at=i) for i, r in enumerate("abc")], 9.0)
        self.assertEqual([three[r].name for r in "abc"], ["1440p-hevc", "1080p-hevc", "1080p-hevc"])

    def test_a_health_cap_is_the_best_a_room_may_start_at(self):
        plan = allocate([Offer("a", self.ladder, health_cap=2, started_at=1)])
        self.assertEqual(plan["a"].name, "1080p-hevc")


def _quiet(dropped=0, fps=30.0, reanchors=0):
    return Sample(fps=fps, reanchors=reanchors, clients=[_Client(dropped_frames=dropped, media_queued=0.0)])


class HealthTest(unittest.TestCase):
    # These tests are written against a 6 s settling window (the hub uses IGNORE_S, 12 s).
    def setUp(self):
        patcher = mock.patch("portal.stream_policy.IGNORE_S", 6.0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_settling_window_covers_two_tv_reports(self):
        from portal import stream_policy
        self.assertGreaterEqual(stream_policy.STEP_GAP_S, 6.0)
        with mock.patch("portal.stream_policy.IGNORE_S", 12.0):
            health = Health()
            health.ensure("room", ceiling(LIVING, None), 0)
            health.note_switch("room", 0)
            health.feed("room", 1, Sample(tvs=[("v", {"shown": 10, "dropped_late": 0})]))
            # the switch's own drops arrive in the report 6.5 s after it: still settling
            health.feed("room", 6.5, Sample(tvs=[("v", {"shown": 150, "dropped_late": 12})]))
            health.feed("room", 11.5, Sample(tvs=[("v", {"shown": 300, "dropped_late": 12})]))
            self.assertEqual(health.room_state("room")["cap"], 0)

    def test_steps_down_fast_and_climbs_after_a_quiet_minute(self):
        health = Health()
        ladder = ceiling(LIVING, None)
        health.ensure("room", ladder, 0)
        health.note_switch("room", 0)
        dropped = 0
        for t in range(0, 6):
            dropped += 1
            health.feed("room", t, _quiet(dropped))
            health.finish(t)
            health.decide(t)
        self.assertEqual(health.rooms["room"].cap, 0)  # the opening seconds are ignored
        dropped += 1
        health.feed("room", 6, _quiet(dropped))
        health.finish(6)
        plan = health.decide(6)
        self.assertEqual(plan["room"].name, "1440p-hevc")
        self.assertEqual(plan.reasons["room"], "link could not carry 25 Mbit/s")
        # Hold the lower rung. A climb is one step, and only after a quiet minute.
        climbed = None
        for t in range(7, int(UP_AFTER_S) + 30):
            health.feed("room", t, _quiet(dropped))
            health.finish(t)
            plan = health.decide(t)
            if plan["room"].name == "2160p-hevc":
                climbed = t
                break
            self.assertEqual(plan["room"].name, "1440p-hevc")
        self.assertIsNotNone(climbed)
        self.assertGreaterEqual(climbed, UP_AFTER_S)
        self.assertLessEqual(climbed, UP_AFTER_S + 15)
        self.assertEqual(health.rooms["room"].up_after, UP_AFTER_S)

    def test_a_link_that_only_carries_one_rung_does_not_oscillate(self):
        health = Health()
        ladder = ceiling(LIVING, None)
        health.ensure("room", ladder, 1)
        health.note_switch("room", 0)
        dropped = 0
        failures = []
        seen = health.rooms["room"].failed_climbs
        for t in range(0, int(UP_AFTER_S * 7)):
            index = health.rooms["room"].applied
            index = 0 if index is None else index
            if index < 2:  # 2160 and 1440 do not fit; 1080 does
                dropped += 1
            health.feed("room", t, _quiet(dropped))
            health.finish(t)
            health.decide(t)
            now = health.rooms["room"].failed_climbs
            if now != seen:
                # The wait that follows is the doubled up_after.
                failures.append((t, health.rooms["room"].up_after))
                seen = now
        # Settled on the rung that fits (N) aside from a climb that falls straight back.
        self.assertEqual(health.rooms["room"].applied, 2)
        self.assertGreaterEqual(len(failures), 2)
        for earlier, later in zip(failures, failures[1:]):
            gap = later[0] - earlier[0]
            self.assertGreaterEqual(gap, earlier[1])
            self.assertLess(gap, earlier[1] + 30)
        self.assertEqual(health.rooms["room"].up_after, UP_AFTER_S * 4)
        self.assertIn("link could not carry", health.rooms["room"].reason)

    def test_gpu_budget_shrinks_and_recovers(self):
        health = Health(budget_mp=9.0)
        health.ensure("room", ceiling(LIVING, None), 0)
        health.note_switch("room", 0)
        for t in range(0, 6):
            health.feed("room", t, _quiet())
            health.finish(t)
            health.decide(t)
        health.feed("room", 6, _quiet(fps=20))
        health.finish(6)
        health.decide(6)
        self.assertEqual(health.budget_mp, 9.0)  # one slow second is not trouble
        health.feed("room", 7, _quiet(fps=20))
        health.finish(7)
        plan = health.decide(7)
        self.assertLess(health.budget_mp, 8.0)
        self.assertEqual(plan["room"].name, "1440p-hevc")
        self.assertEqual(plan.reasons["room"], "engine fell behind")
        reduced = health.budget_mp
        recovered = None
        for t in range(8, 160):
            health.feed("room", t, _quiet())
            health.finish(t)
            plan = health.decide(t)
            if health.budget_mp > reduced + 0.01:
                recovered = t
                break
            self.assertEqual(plan["room"].name, "1440p-hevc")
        self.assertIsNotNone(recovered)
        # The two slow samples stay in the five-second window, then 120 s of quiet.
        self.assertGreaterEqual(recovered, 120)
        self.assertLessEqual(recovered, 140)
        self.assertEqual(plan["room"].name, "2160p-hevc")
        self.assertLess(health.budget_mp, 9.0)
        restored = None
        for t in range(recovered + 1, recovered + 130):
            health.feed("room", t, _quiet())
            health.finish(t)
            health.decide(t)
            if health.budget_mp == 9.0:
                restored = t
                break
        self.assertIsNotNone(restored)
        self.assertGreaterEqual(restored - recovered, 120)

    def test_reanchor_queue_socket_and_tv(self):
        health = Health()
        health.ensure("room", ceiling(LIVING, None), 0)
        health.note_switch("room", 0)
        health.feed("room", 7, _quiet(reanchors=1))
        health.finish(7)
        health.decide(7)
        health.feed("room", 8, _quiet(reanchors=2))   # the same stall, reported a second later
        health.finish(8)
        health.decide(8)
        self.assertEqual(health.budget_mp, 12.5)       # one stall alone is not GPU trouble
        for t in range(9, 30):
            health.feed("room", t, _quiet(reanchors=2))
            health.finish(t)
            health.decide(t)
        health.feed("room", 30, _quiet(reanchors=3))  # a second stall within a minute
        health.finish(30)
        health.decide(30)
        self.assertLess(health.budget_mp, 12.5)

        other = Health()
        other.ensure("room", ceiling(LIVING, None), 0)
        other.note_switch("room", 0)
        for t, queued in ((7, 0.0), (8, 0.6), (9, 0.6)):
            other.feed("room", t, Sample(fps=30, reanchors=0, clients=[
                _Client(dropped_frames=0, media_queued=queued)]))
            other.finish(t)
            other.decide(t)
        self.assertEqual(other.rooms["room"].cap, 0)
        other.feed("room", 10, Sample(fps=30, reanchors=0, clients=[
            _Client(dropped_frames=0, media_queued=0.6)]))
        other.finish(10)
        other.decide(10)
        self.assertEqual(other.rooms["room"].cap, 1)
        self.assertEqual(other.rooms["room"].trouble_last, "network")

        drained = Health()
        drained.ensure("room", ceiling(LIVING, None), 0)
        drained.feed("room", 1, Sample(fps=30, clients=[_Client(dropped_frames=0, not_draining=True)]))
        drained.finish(1)
        drained.decide(1)
        self.assertEqual(drained.rooms["room"].trouble_last, "network")

        tv = Health()
        tv.ensure("room", ceiling(LIVING, None), 0)
        tv.feed("room", 1, Sample(tvs=[("v", {"shown": 0, "dropped_late": 0, "resets": 0})]))
        tv.finish(1)
        tv.decide(1)
        tv.feed("room", 6, Sample(tvs=[("v", {"shown": 100, "dropped_late": 10, "resets": 0})]))
        tv.finish(6)
        tv.decide(6)
        self.assertIsNone(tv.rooms["room"].trouble_last)   # one mild report (9 %) is not enough
        tv.feed("room", 7, Sample(tvs=[("v", {"shown": 100, "dropped_late": 10, "resets": 0})]))
        self.assertIsNone(tv.rooms["room"].trouble_last)   # the same report again is not a new one
        tv.feed("room", 11, Sample(tvs=[("v", {"shown": 200, "dropped_late": 20, "resets": 0})]))
        tv.finish(11)
        tv.decide(11)
        self.assertEqual(tv.rooms["room"].trouble_last, "tv")
        self.assertEqual(tv.rooms["room"].reason, "TV dropped frames")
        # A severe report (over 25 %) counts at once.
        severe = Health()
        severe.ensure("room", ceiling(LIVING, None), 0)
        severe.feed("room", 1, Sample(tvs=[("v", {"shown": 0, "dropped_late": 0})]))
        severe.feed("room", 6, Sample(tvs=[("v", {"shown": 100, "dropped_late": 50})]))
        self.assertEqual(severe.rooms["room"].trouble_last, "tv")
        # Late frames right after a stall are the stall's.
        shadow = Health()
        shadow.ensure("room", ceiling(LIVING, None), 0)
        shadow.feed("room", 1, Sample(reanchors=0, tvs=[("v", {"shown": 0, "dropped_late": 0})]))
        shadow.feed("room", 2, Sample(reanchors=1, tvs=[("v", {"shown": 0, "dropped_late": 0})]))
        shadow.feed("room", 6, Sample(reanchors=1, tvs=[("v", {"shown": 100, "dropped_late": 60})]))
        self.assertEqual(shadow.rooms["room"].cap, 0)
        # Ten late frames out of a thousand is under 5% and does not count.
        fine = Health()
        fine.ensure("room", ceiling(LIVING, None), 0)
        fine.feed("room", 1, Sample(tvs=[("v", {"shown": 0, "dropped_late": 0})]))
        fine.feed("room", 6, Sample(tvs=[("v", {"shown": 1000, "dropped_late": 10})]))
        self.assertIsNone(fine.rooms["room"].trouble_last)

    def test_hevc_failure_marks_the_viewer(self):
        health = Health()
        health.ensure("room", ceiling(LIVING, None), 0)
        health.feed("room", 1, Sample(tvs=[("v", {"resets": 0, "shown": 0, "dropped_late": 0})]))
        health.finish(1)
        health.decide(1)
        self.assertEqual(health.rooms["room"].ladder[0].codec, "hevc")
        health.feed("room", 10, Sample(tvs=[("v", {"resets": 2, "shown": 200, "dropped_late": 0})]))
        self.assertIn("v", health.hevc_failed)
        flagged = ceiling(LIVING, None, hevc_failed=True)
        self.assertEqual(flagged[0].codec, "h264")
        boom = Health()
        boom.ensure("room", ceiling(LIVING, None), 0)
        boom.decide(0)   # the room is on its HEVC rung
        boom.feed("room", 1, Sample(tvs=[("v", {"decoder_failed": True, "shown": 1, "dropped_late": 0})]))
        self.assertIn("v", boom.hevc_failed)
        self.assertTrue(boom.rooms["room"].hevc_gave_up)
        # a decoder failure while on H.264 is not an HEVC problem
        plain = Health()
        plain.ensure("room", ceiling(LIVING, None, hevc_failed=True), 0)
        plain.decide(0)
        plain.feed("room", 1, Sample(tvs=[("w", {"decoder_failed": True, "shown": 1, "dropped_late": 0})]))
        self.assertNotIn("w", plain.hevc_failed)

    def test_a_ladder_change_alone_is_not_called_an_hevc_failure(self):
        health = Health()
        health.ensure("room", ceiling(LIVING, None), 0)
        health.decide(0)
        health.ensure("room", ceiling(None, None), 0)   # e.g. the TVs left; a browser stayed
        plan = health.decide(1)
        self.assertNotIn("HEVC", plan.reasons["room"])

    def test_stream_line_uses_the_rung_and_the_reason_only(self):
        rung = ceiling(LIVING, None)[0]
        self.assertEqual(
            stream_line(rung, "one room: best for this TV"),
            "3840x2160 HEVC 25 Mbit/s 30 fps - one room: best for this TV",
        )


BEDROOM = {"model": "AFTKMST12", "decoder": "OMX.MS.HEVC.Decoder", "sdk": 25}
CLEAN = {"ok": True, "psnr": 51.0, "bad_blocks": 0, "worst_block": None,
         "reason": "clean", "conclusive": True}
GREEN = {"ok": False, "psnr": 23.6, "bad_blocks": 60, "worst_block": {"dist": 29.8},
         "reason": "green blocks", "conclusive": True}
MOTION = {"ok": False, "psnr": 19.3, "bad_blocks": 3, "worst_block": None,
          "reason": "motion", "conclusive": False}


class DeviceRulesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = DeviceRules(Path(self.tmp.name) / "device_rules.json")
        self.ladder = ceiling(LIVING, None)

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_failed_rung_is_dropped_and_an_unknown_one_stays(self):
        record_check(BEDROOM, "2160p-hevc", GREEN, 1_000.0, store=self.store)
        kept = ladder_filter(BEDROOM, self.ladder, store=self.store)
        self.assertNotIn("2160p-hevc", names(kept))
        self.assertEqual(names(kept)[0], "1440p-hevc")
        # A different sdk is a different device, so the failure does not follow it.
        other = dict(BEDROOM, sdk=28)
        self.assertIn("2160p-hevc", names(ladder_filter(other, self.ladder, store=self.store)))
        self.assertNotEqual(device_key(BEDROOM), device_key(other))

    def test_blank_captures_never_ban_and_stop_the_requests(self):
        blank = {"ok": False, "conclusive": False, "reason": "capture_blank", "bad_blocks": 0}
        for i in range(3):
            record_check(BEDROOM, "1080p-hevc", blank, 1_000.0 + i, store=self.store)
        self.assertIn("1080p-hevc", names(ladder_filter(BEDROOM, ceiling(LIVING, None), store=self.store)))
        self.assertIsNone(needs_check(BEDROOM, "1080p-h264", 5_000.0, store=self.store))
        self.assertIsNone(needs_check(BEDROOM, "2160p-hevc", 5_000.0, store=self.store))

    def test_bedroom_fire_tv_gets_hevc_through_the_texture_path(self):
        from portal.stream_policy import decoder_options
        hello = {"client": {"model": "AFTKMST12", "sdk": 25}}
        knobs, why = decoder_options(hello, "hevc", 2160)
        self.assertEqual(knobs, {"view": "texture"})
        self.assertIn("texture", why)
        self.assertEqual(decoder_options(hello, "h264", 1080), ({}, None))
        self.assertEqual(decoder_options({"client": {"model": "AFTMM", "sdk": 28}}, "hevc", 2160), ({}, None))

    def test_builtin_denial_applies_before_a_clean_store_verdict(self):
        record_check(BEDROOM, "2160p-hevc", CLEAN, 1_000.0, store=self.store)
        rule = BuiltinRule(
            reason="lab: green lines at 2160p", model="AFTKMST12",
            decoder="OMX.MS.HEVC.Decoder", sdk=25, deny=("2160p-hevc",),
        )
        kept = ladder_filter(BEDROOM, self.ladder, store=self.store, builtin=(rule,))
        self.assertNotIn("2160p-hevc", names(kept))
        forced = BuiltinRule(reason="lab: HEVC misrenders", model="AFTKMST12", sdk=25, force_codec="h264")
        h264 = ladder_filter(BEDROOM, self.ladder, store=self.store, builtin=(forced,))
        self.assertEqual(h264, [])

    def test_probe_then_sample_then_a_daily_recheck(self):
        self.assertEqual(needs_check(BEDROOM, "2160p-hevc", 1_000.0, store=self.store)["kind"], "probe")
        mark_requested(BEDROOM, "2160p-hevc", 1_000.0, store=self.store)
        self.assertIsNone(needs_check(BEDROOM, "2160p-hevc", 1_005.0, store=self.store))
        record_check(BEDROOM, "2160p-hevc", CLEAN, 1_010.0, store=self.store, kind="probe")
        self.assertIsNone(needs_check(BEDROOM, "2160p-hevc", 1_010.0 + 14 * 60, store=self.store))
        sample = needs_check(BEDROOM, "2160p-hevc", 1_010.0 + 15 * 60, playing=True, store=self.store)
        self.assertEqual(sample["kind"], "sample")
        self.assertEqual(sample["count"], 1)
        self.assertIsNone(needs_check(BEDROOM, "2160p-hevc", 1_010.0 + 15 * 60, playing=False, store=self.store))
        record_check(BEDROOM, "2160p-hevc", CLEAN, 1_010.0 + 15 * 60, store=self.store, kind="sample")
        # The sample did not move the 24 h clock.
        day = needs_check(BEDROOM, "2160p-hevc", 1_010.0 + 24 * 3600, store=self.store)
        self.assertEqual(day["kind"], "recheck")
        self.assertEqual(day["count"], 3)

    def test_a_failure_steps_the_rung_out_and_two_misses_stay_offered(self):
        record_check(BEDROOM, "2160p-hevc", GREEN, 50.0, store=self.store)
        self.assertIsNone(needs_check(BEDROOM, "2160p-hevc", 60.0, store=self.store))
        text = describe(BEDROOM, "2160p-hevc", "1080p-h264", store=self.store)
        self.assertEqual(
            text,
            "HEVC 2160p failed the decoder check (green blocks); using 1080p H.264",
        )
        fresh = DeviceRules(Path(self.tmp.name) / "other.json")
        record_check(BEDROOM, "1440p-hevc", MOTION, 10.0, store=fresh)
        self.assertEqual(needs_check(BEDROOM, "1440p-hevc", 20.0, store=fresh)["kind"], "probe")
        record_check(BEDROOM, "1440p-hevc", MOTION, 30.0, store=fresh)
        self.assertIn("1440p-hevc", names(ladder_filter(BEDROOM, self.ladder, store=fresh)))
        self.assertIsNone(needs_check(BEDROOM, "1440p-hevc", 40.0, store=fresh))
        later = needs_check(BEDROOM, "1440p-hevc", 30.0 + 15 * 60, store=fresh)
        self.assertEqual(later["kind"], "recheck")
        clean = describe(BEDROOM, self.ladder[0], store=self.store)
        # bedroom's 2160p is the failed one on self.store; the top of LIVING is 2160p.
        self.assertIn("failed the decoder check", clean)

    def test_verified_sentence_and_the_file_round_trips(self):
        rung = self.ladder[0]
        record_check(BEDROOM, rung, CLEAN, 80.0, store=self.store)
        self.assertEqual(describe(BEDROOM, rung, store=self.store), "3840x2160 HEVC: verified clean on this TV")
        again = DeviceRules(self.store.path)
        self.assertEqual(describe(BEDROOM, rung, store=again), "3840x2160 HEVC: verified clean on this TV")
        self.assertFalse(self.store.path.with_name(self.store.path.name + ".tmp").exists())
        # No decoder name yet: a failure recorded for this model and sdk still applies.
        bare = {"model": "AFTKMST12", "sdk": 25}
        record_check(BEDROOM, "2160p-hevc", GREEN, 90.0, store=self.store)
        self.assertNotIn("2160p-hevc", names(ladder_filter(bare, self.ladder, store=self.store)))


if __name__ == "__main__":
    unittest.main()
