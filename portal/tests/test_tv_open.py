"""The TV opener, with a fake adb and a fake wake. No real device is contacted."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from portal.tv_open import TvOpener


DEVICES = {
    "living-room": {"host": "192.0.2.69", "wake": {"service": "remote.send_command", "data": {"command": "x"}},
                    "broadcast": {"action": "com.example.launcher.COMMAND",
                                  "receiver": "com.example.launcher/.CommandReceiver"}},
    "bedroom": {"host": "192.0.2.88", "wake": {"service": "remote.send_command", "data": {"command": "y"}}},
    "patio": {"host": None},
}


class OpenerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.devices = Path(self.tmp.name) / "devices.json"
        self.devices.write_text(json.dumps(DEVICES), encoding="utf-8")
        self.cache = Path(self.tmp.name) / "hosts.json"
        self.runs = []
        self.tcp = {}
        self.pings = {}
        self.wakes = []
        self.fired = []

    def opener(self, **kwargs):
        async def runner(args, timeout):
            self.runs.append(list(args))
            text = kwargs.get("output", "")
            if any(part == "am" and "start" in args for part in args) and "start" in args:
                text = kwargs.get("start_output", text)
            return kwargs.get("code", 0), text

        async def tcp(host, timeout):
            return self.tcp.get(host, False)

        async def ping(host, timeout):
            return self.pings.get(host, False)

        async def wake(spec):
            self.wakes.append(spec["service"])
            return True

        async def fire():
            self.fired.append("open")

        return TvOpener(
            devices_path=str(self.devices), hub_url="http://hub.example:8787",
            cache_path=self.cache, runner=runner, tcp_open=tcp, ping=ping, wake=wake,
            adb=kwargs.get("adb", True), ir_wake=kwargs.get("ir_wake", True),
        ), fire

    async def test_adb_starts_the_activity_when_the_port_is_open(self):
        self.tcp["192.0.2.69"] = True
        opener, fire = self.opener()
        report = await opener.open_room("living_room", fire)
        self.assertTrue(report.ok)
        self.assertEqual(report.reason, "opened")
        self.assertEqual(self.fired, ["open"])
        self.assertEqual(self.wakes, [])
        flat = [" ".join(args) for args in self.runs]
        self.assertTrue(any("connect 192.0.2.69:5555" in line for line in flat))
        self.assertTrue(any("KEYCODE_WAKEUP" in line for line in flat))
        self.assertTrue(any("am start" in line and "VisualizerActivity" in line and "http://hub.example:8787" in line
                            for line in flat))

    async def test_denied_activity_without_a_broadcast_fails(self):
        self.tcp["192.0.2.88"] = True
        opener, fire = self.opener(start_output="Permission Denial: not exported")
        report = await opener.open_room("bedroom", fire)
        self.assertFalse(report.ok)
        self.assertEqual(report.reason, "launcher_not_running")

    async def test_denied_activity_falls_back_to_the_broadcast(self):
        self.tcp["192.0.2.69"] = True
        opener, fire = self.opener(start_output="Permission Denial: not exported")
        report = await opener.open_room("living_room", fire)
        self.assertTrue(report.ok)
        self.assertIn("broadcast", report.steps)
        flat = [" ".join(args) for args in self.runs]
        self.assertTrue(any("am broadcast" in line and "visualizer" in line for line in flat))

    async def test_no_network_wakes_once_then_starts(self):
        opener, fire = self.opener()

        async def tcp(host, timeout):
            return bool(self.wakes)

        opener._tcp = tcp
        report = await opener.open_room("bedroom", fire)
        self.assertEqual(self.wakes, ["remote.send_command"])
        self.assertTrue(report.ok)
        self.assertIn("wake", report.steps)
        steps: list[str] = []
        await opener._wake_once("bedroom", {"service": "remote.send_command"}, steps)
        self.assertEqual(steps, ["wake_skipped"])
        self.assertEqual(self.wakes, ["remote.send_command"])

    async def test_ping_without_adb_does_not_wake(self):
        self.pings["192.0.2.69"] = True
        opener, fire = self.opener()
        report = await opener.open_room("living_room", fire)
        self.assertFalse(report.ok)
        self.assertEqual(report.reason, "unreachable")
        self.assertEqual(self.wakes, [])

    async def test_asleep_when_wake_is_disabled(self):
        opener, fire = self.opener(ir_wake=False)
        report = await opener.open_room("bedroom", fire)
        self.assertEqual(report.reason, "asleep")
        self.assertEqual(self.wakes, [])
        self.assertEqual(self.fired, ["open"])

    async def test_patio_uses_a_cached_host(self):
        self.cache.write_text(json.dumps({"patio": "192.0.2.50"}), encoding="utf-8")
        self.tcp["192.0.2.50"] = True
        opener, fire = self.opener()

        async def scan(_skip):
            raise AssertionError("scan")

        opener._scan = scan
        report = await opener.open_room("patio", fire)
        self.assertTrue(report.ok)
        self.assertIn("cached_host", report.steps)

    async def test_an_available_ha_entity_starts_through_ha(self):
        self.devices.write_text(json.dumps({
            "bedroom": {"host": "192.0.2.88", "haEntity": "media_player.bedroom_tv",
                        "wake": {"service": "remote.send_command", "data": {}}},
        }), encoding="utf-8")
        commands = []

        async def ha_state(entity):
            self.assertEqual(entity, "media_player.bedroom_tv")
            return "off"

        async def ha_adb(entity, command):
            commands.append((entity, command))
            return True

        self.pings["192.0.2.88"] = True   # on the network; HA holds the one ADB slot
        opener, fire = self.opener()
        opener._ha_state = ha_state
        opener._ha_adb = ha_adb
        report = await opener.open_room("bedroom", fire)
        self.assertTrue(report.ok)
        self.assertEqual(report.reason, "opened")
        self.assertEqual(self.runs, [])
        self.assertEqual(self.wakes, [])
        self.assertEqual(commands[0][1], "input keyevent KEYCODE_WAKEUP")
        self.assertIn("am start -n io.github.tvlyricviz/.VisualizerActivity", commands[1][1])
        self.assertIn("--es reason ha", commands[1][1])
        self.assertIn("http://hub.example:8787", commands[1][1])

    async def test_stale_ha_state_without_network_still_sends_the_ir_wake(self):
        # HA can say "off" for a while after a Fire TV's panel went off and took its network
        # with it; an adb_command then reaches nothing. No ping -> IR wake, then HA once it is up.
        self.devices.write_text(json.dumps({
            "bedroom": {"host": "192.0.2.88", "haEntity": "media_player.bedroom_tv",
                        "wake": {"service": "remote.send_command", "data": {}}},
        }), encoding="utf-8")
        states = iter(["off", "off", "idle"])
        commands = []

        async def ha_state(_entity):
            return next(states, "idle")

        async def ha_adb(entity, command):
            commands.append(command)
            return True

        opener, fire = self.opener()
        opener._ha_state = ha_state
        opener._ha_adb = ha_adb
        with mock.patch("portal.tv_open.asyncio.sleep", new=mock.AsyncMock()):
            report = await opener.open_room("bedroom", fire)
        self.assertEqual(self.wakes, ["remote.send_command"])
        self.assertTrue(report.ok)
        self.assertIn("ha_after_wake", report.steps)
        self.assertTrue(any(c.startswith("am start") for c in commands))

    async def test_unavailable_ha_entity_uses_direct_adb(self):
        self.tcp["192.0.2.88"] = True

        async def ha_state(_entity):
            return "unavailable"

        opener, fire = self.opener()
        opener._ha_state = ha_state
        opener._ha_adb = self._fail_ha
        report = await opener.open_room("bedroom", fire)
        self.assertTrue(report.ok)
        self.assertIn("am_start", report.steps)
        flat = [" ".join(args) for args in self.runs]
        self.assertTrue(any("connect 192.0.2.88:5555" in line for line in flat))

    async def test_a_failed_adb_connect_tries_ha(self):
        self.tcp["192.0.2.69"] = True
        commands = []

        async def ha_state(_entity):
            return "unavailable"

        async def ha_adb(entity, command):
            commands.append(command)
            return True

        async def runner(args, timeout):
            self.runs.append(list(args))
            if "connect" in args:
                return 1, "failed to connect"
            return 0, ""

        opener, fire = self.opener()
        opener._runner = runner
        opener._ha_state = ha_state
        opener._ha_adb = ha_adb
        report = await opener.open_room("living_room", fire)
        self.assertTrue(report.ok)
        self.assertIn("adb_connect_failed", report.steps)
        self.assertIn("ha_am_start", report.steps)
        self.assertTrue(any("KEYCODE_WAKEUP" in command for command in commands))
        self.assertEqual(self.wakes, [])

    async def test_an_offline_serial_tries_ha(self):
        self.tcp["192.0.2.69"] = True
        commands = []

        async def ha_state(_entity):
            return None

        async def ha_adb(_entity, command):
            commands.append(command)
            return True

        async def runner(args, timeout):
            self.runs.append(list(args))
            if args[-1:] == ["devices"] or (len(args) >= 2 and args[1] == "devices"):
                return 0, "List of devices attached\n192.0.2.69:5555\toffline\n"
            return 0, ""

        opener, fire = self.opener()
        opener._runner = runner
        opener._ha_state = ha_state
        opener._ha_adb = ha_adb
        report = await opener.open_room("living_room", fire)
        self.assertTrue(report.ok)
        self.assertIn("adb_offline", report.steps)
        self.assertIn("ha_am_start", report.steps)
        self.assertTrue(commands)

    async def test_after_ir_the_ha_entity_wakes_before_the_port(self):
        commands = []

        async def ha_state(_entity):
            return "idle" if self.wakes else "unavailable"

        async def ha_adb(_entity, command):
            commands.append(command)
            return True

        async def tcp(_host, _timeout):
            return False

        opener, fire = self.opener()
        opener._tcp = tcp
        opener._ha_state = ha_state
        opener._ha_adb = ha_adb
        report = await opener.open_room("bedroom", fire)
        self.assertTrue(report.ok)
        self.assertEqual(self.wakes, ["remote.send_command"])
        self.assertIn("ha_after_wake", report.steps)
        self.assertEqual(self.runs, [])
        self.assertTrue(any("KEYCODE_WAKEUP" in command for command in commands))

    async def test_the_ha_token_is_not_logged(self):
        secret = "super-secret-ha-token-value"
        path = Path(self.tmp.name) / "secrets.json"
        path.write_text(json.dumps({"homeAssistant": {"token": secret}}), encoding="utf-8")
        opener, _fire = self.opener()
        opener.token_file = str(path)
        seen = {}

        class Resp:
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def json(self, content_type=None):
                return {"state": "off"}

        class Session:
            def __init__(self, *args, **kwargs):
                seen["headers"] = dict(kwargs.get("headers") or {})

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def get(self, url, headers=None, allow_redirects=False):
                seen["auth"] = (headers or {}).get("Authorization")
                seen["url"] = url
                return Resp()

            def post(self, url, json=None, headers=None, allow_redirects=False):
                seen["post_auth"] = (headers or {}).get("Authorization")
                seen["body"] = json
                return Resp()

        with mock.patch("portal.tv_open.aiohttp.ClientSession", Session):
            with self.assertLogs("portal.tv_open", level="DEBUG") as logs:
                log = __import__("logging").getLogger("portal.tv_open")
                log.info("tv open token check")
                state = await opener._rest_state("media_player.fire_tv_bedroom")
                ok = await opener._rest_adb("media_player.fire_tv_bedroom", "input keyevent KEYCODE_WAKEUP")
        self.assertEqual(state, "off")
        self.assertTrue(ok)
        self.assertEqual(seen["auth"], f"Bearer {secret}")
        self.assertEqual(seen["body"]["command"], "input keyevent KEYCODE_WAKEUP")
        self.assertNotIn(secret, "\n".join(logs.output))

    async def _fail_ha(self, _entity, _command):
        raise AssertionError("HA adb")


if __name__ == "__main__":
    unittest.main()
