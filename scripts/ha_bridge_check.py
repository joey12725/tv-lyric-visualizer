#!/usr/bin/env python3
"""Publish one throwaway Home Assistant device, or delete it.

The real rooms are never published. --prefix-test is required: device ids and
topics are suffixed with _test, entity names are prefixed with "TEST ", and
only the fake room test_room is registered. --remove clears those retained
discovery and state messages.

This tool never fires a launcher event. The bridge is given a token path that
does not exist; the Home Assistant token is read here only for GET /api/states.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from portal.ha_bridge import HABridge, USER_AGENT  # noqa: E402

MARKERS = ("visualizer_test_room", "tv_visualizer_hub_test", "tv_visualizer_test_room")


def _token(path: Path) -> str | None:
    from portal.ha_bridge import _read_token
    return _read_token(str(path))


def _matches(states: list) -> list[tuple[str, str]]:
    found = []
    for item in states:
        if not isinstance(item, dict):
            continue
        entity_id = str(item.get("entity_id") or "")
        if any(marker in entity_id for marker in MARKERS):
            found.append((entity_id, str(item.get("state"))))
    return sorted(found)


async def _states(session: aiohttp.ClientSession, base: str, token: str):
    try:
        async with session.get(
            f"{base}/api/states",
            headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT},
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status != 200:
                return None, resp.status
            data = await resp.json()
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
        return None, 0
    if not isinstance(data, list):
        return None, 0
    return _matches(data), 200


async def _poll(session, base: str, token: str, want_present: bool) -> list[tuple[str, str]] | None:
    last: list[tuple[str, str]] | None = None
    for _ in range(20):
        found, status = await _states(session, base, token)
        if found is None:
            print(f"HA states request failed: HTTP {status}")
            return None
        last = found
        if want_present and found:
            return found
        if not want_present and not found:
            return []
        await asyncio.sleep(1)
    return last


def _safety(bridge: HABridge) -> str | None:
    if bridge.topic_root != "tv_visualizer_test":
        return "topic root is not tv_visualizer_test"
    if bridge.availability_topic != "tv_visualizer_test/hub/availability":
        return "availability topic would collide with the real hub"
    if set(bridge._rooms) != {"test_room"}:
        return "refusing to publish a real room"
    for entry in bridge.entity_index():
        if not entry["name"].startswith("TEST "):
            return f"entity name is not prefixed TEST: {entry['name']}"
        if "_test" not in entry["config_topic"] or not entry["state_topic"].startswith("tv_visualizer_test/"):
            return f"topic is not suffixed _test: {entry['config_topic']}"
        command = entry.get("command_topic")
        if command and not command.startswith("tv_visualizer_test/"):
            return f"command topic is not suffixed _test: {command}"
    return None


async def run(args: argparse.Namespace) -> int:
    login = Path(args.login_file)
    cache = Path(tempfile.mkdtemp(prefix="ha-bridge-check-")) / "settings.json"
    bridge = HABridge(
        args.host, args.port, str(login), args.hub_url,
        lambda _room, _values: None,
        str(cache),
        token_file=str(ROOT / "cache" / "ha-bridge-check-does-not-fire.json"),
        rooms={"test_room": "Test Room"},
        id_suffix="_test",
        name_prefix="TEST ",
        ha_url="http://127.0.0.1:9",
    )
    problem = _safety(bridge)
    if problem:
        print(f"refusing to connect: {problem}", file=sys.stderr)
        return 2
    print(f"topic root {bridge.topic_root}")
    print(f"availability {bridge.availability_topic}")
    for entry in bridge.entity_index():
        command = entry["command_topic"] or "-"
        print(f"{entry['default_entity_id']}  {entry['name']}")
        print(f"  config {entry['config_topic']}")
        print(f"  state  {entry['state_topic']}")
        print(f"  set    {command}")
    await bridge.start()
    if not bridge.connected:
        print("MQTT broker was not reached; nothing was confirmed")
        await bridge.stop()
        return 1
    print("launcher not called")
    if args.remove:
        cleared = await bridge.wipe()
        print(f"cleared retained test topics: {cleared}")
    await bridge.stop()

    token_path = Path(args.token_file)
    token = _token(token_path)
    base = (args.ha_url or f"http://{args.host}:8123").rstrip("/")
    if token is None:
        print("could not read the Home Assistant token file; skipped the states check")
        return 1
    async with aiohttp.ClientSession(headers={"User-Agent": USER_AGENT}) as session:
        found = await _poll(session, base, token, want_present=not args.remove)
    if found is None:
        return 1
    if args.remove:
        if found:
            print("test entities still present:")
            for entity_id, state in found:
                print(f"  {entity_id} = {state}")
            return 1
        print("no test entities remain")
        return 0
    if not found:
        print("HA did not register the test entities")
        return 1
    print("HA has the test entities:")
    for entity_id, state in found:
        print(f"  {entity_id} = {state}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Publish or remove one TEST visualizer device on your MQTT broker.")
    parser.add_argument("--prefix-test", action="store_true", help="required; suffix ids and topics with _test")
    parser.add_argument("--remove", action="store_true", help="delete the test device's retained discovery and state")
    parser.add_argument("--host", default="homeassistant.local", help="MQTT broker host")
    parser.add_argument("--port", type=int, default=1883)
    parser.add_argument("--login-file", default=str(ROOT / "config" / "mqtt_login"))
    parser.add_argument("--hub-url", default="http://127.0.0.1:8787")
    parser.add_argument("--token-file", default=str(ROOT / "config" / "ha_token"))
    parser.add_argument("--ha-url", default=None)
    args = parser.parse_args()
    if not args.prefix_test:
        print("refusing to run without --prefix-test; this tool never publishes the real rooms", file=sys.stderr)
        return 2
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
