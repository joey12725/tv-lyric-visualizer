# Android TV client

`android/` is a small app for Android TV, Google TV and Fire TV (Android 7.1, API 25, and newer;
32-bit boxes with 2 GB RAM work). It shows one room's stream full screen, decoded in hardware,
each frame at the moment the hub stamped on it. It plays no audio. A side menu (OK or Menu on the
remote) changes the preset, overlay, colours, brightness, lyric offset and music source for the
room; the hub writes those to Home Assistant when the bridge is on.

## Build and install

JDK 17 and the Android SDK (platform 35, build tools):

```sh
export JAVA_HOME=/path/to/jdk-17 ANDROID_HOME=/path/to/android-sdk
echo "sdk.dir=$ANDROID_HOME" > android/local.properties
./android/gradlew -p android assembleDebug
adb connect <tv-ip>:5555                   # Developer options > ADB debugging (network) on the TV
adb install -r android/app/build/outputs/apk/debug/app-debug.apk
```

Unit tests: `./android/gradlew -p android testDebugUnitTest`.

The debug build is signed with your SDK's debug key. For a release build, add your own signing
config to `android/app/build.gradle.kts`.

## Set it up

Open "TV Lyric Visualizer" from the TV's apps. Enter the hub address (`http://<hub>:8787`) and
the room id from the hub's `config/rooms.json`, press **Test**, then **Start**. Back leaves.

Or set it from a computer, which also starts it:

```sh
adb shell am start -n io.github.tvlyricviz/.VisualizerActivity \
  --es hub http://192.0.2.10:8787 --es room living_room
```

The `hub` extra is only accepted for `http://` to a private or loopback address (or the
`100.64.0.0/10` range VPNs such as Tailscale use) with an explicit port, so another app cannot
point the TV somewhere else.

## Opening it from Home Assistant

The hub can wake a TV and start the client when the room's Visualizer switch is turned on. List
the TV in `config/tvs.json` on the hub ([configuration.md](configuration.md#configtvsjson)) and
make sure the hub machine has `adb` and the TV has accepted its key once (`adb connect <tv-ip>`,
then allow it on the TV). On Fire TV, where Home Assistant's Android TV integration usually holds
the only ADB slot, set `haEntity` and the hub sends the same commands through Home Assistant.

Android 10 and newer block an app from bringing itself to the front while another app is
showing. Starting over ADB is not affected. If you start the client some other way while another
app is in front, grant it the overlay permission once:

```sh
adb shell appops set io.github.tvlyricviz SYSTEM_ALERT_WINDOW allow
```

## What it does on the TV

- Finds the hub (the address it was given, the last one that worked, the configured one) and
  connects to `ws://<hub>/tv/stream?room=<room>`. The protocol is in [tv-protocol.md](tv-protocol.md).
- Reports its decoders and panel so the hub picks codec, size and bitrate for it (up to 2160p
  HEVC), and switches the panel's refresh rate to match the stream where the TV allows it.
- Keeps a short jitter buffer and shows frames by the hub's clock (clock sync over the socket), so
  several TVs in a house show the same frame at the same time.
- Sends frame statistics every 5 s; the hub steps a room down when its TV drops frames.
- Runs in its own task: Back or Home returns to the app that was in front, and the room's
  Visualizer switch in Home Assistant turns off.

`scripts/tv_client_sim.py` is a reference client in Python for testing the hub without a TV.
