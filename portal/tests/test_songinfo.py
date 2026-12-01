"""Song facts for preset selection. No network and no lyric text."""

import json
import socket
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from portal.ma import MAClient
from portal.songinfo import (DESCRIPTION_KEYWORDS, FAMILIES, GATHER_BUDGET, GENRE_MAP, MA_GENRES_BEFORE_SKIP,
                             MOODS, NEGATIVE_TTL, POSITIVE_TTL, USER_AGENT, gather, load_cached, map_genre,
                             matched_keywords, track_key)
import portal.songinfo as songinfo


def _track(**kwargs):
    base = {
        "title": "Windowseat",
        "first_artist": "Ada",
        "artist": "Ada",
        "album": "Bench",
        "duration": 180.9,
        "item_id": "t1",
        "provider": "library",
        "media_type": "track",
    }
    base.update(kwargs)
    return base


def _facts(*, track_genres=(), album_genres=(), artist_genres=(), track_moods=(), album_moods=(),
           artist_moods=(), album_styles=(), year=None, album_type=None, popularity=None,
           explicit=None, bpm=None, keywords=(), track_ids=None, artist_ids=None, status="ok"):
    return {
        "status": status,
        "track": {
            "genres": list(track_genres), "moods": list(track_moods), "styles": [],
            "popularity": popularity, "explicit": explicit, "bpm": bpm,
            "external_ids": dict(track_ids or {}), "name": "Windowseat",
        },
        "album": {
            "genres": list(album_genres), "moods": list(album_moods), "styles": list(album_styles),
            "year": year, "album_type": album_type, "release_date": None, "name": "Bench",
            "keywords": list(keywords),
        },
        "artist": {
            "genres": list(artist_genres), "moods": list(artist_moods), "styles": [],
            "external_ids": dict(artist_ids or {}), "name": "Ada", "keywords": [],
        },
        "keywords": list(keywords),
    }


class FakeMA:
    def __init__(self, facts=None, error=None):
        self.facts = facts if facts is not None else _facts()
        self.error = error
        self.calls = 0

    async def get_item_facts(self, track):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.facts


class Resp:
    def __init__(self, status, payload):
        self.status = status
        self.payload = payload

    async def json(self, content_type=None):
        if isinstance(self.payload, str):
            raise ValueError("not json")
        return self.payload

    async def text(self):
        return self.payload if isinstance(self.payload, str) else json.dumps(self.payload)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeMB:
    """aiohttp-like session. ``handler(url, params)`` -> (status, payload)."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def get(self, url, *, params=None, headers=None, timeout=None):
        self.calls.append({"url": url, "params": dict(params or {}), "headers": dict(headers or {})})
        status, payload = self.handler(url, params or {})
        return Resp(status, payload)


class BoomSession:
    def get(self, *args, **kwargs):
        raise AssertionError("MusicBrainz was called")


def _artist_then_recording(url, params):
    if url.rstrip("/").endswith("/artist"):
        return 200, {"artists": [{"name": "Ada", "tags": [
            {"name": "jazz", "count": 4},
            {"name": "seen live", "count": 12},
            {"name": "british", "count": 3},
        ]}]}
    return 200, {"recordings": [{"title": "Windowseat", "first-release-date": "1998-05-01", "tags": []}]}


class SongInfoTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._interval = songinfo.MB_INTERVAL
        songinfo.MB_INTERVAL = 0
        songinfo._DNS_DOWN = False
        songinfo._LIMITER._next = 0.0

    def tearDown(self):
        songinfo.MB_INTERVAL = self._interval
        songinfo._DNS_DOWN = False
        songinfo._LIMITER._next = 0.0

    def test_track_key_and_tables(self):
        self.assertEqual(track_key(_track()), "ada|windowseat|180")
        self.assertEqual(track_key({"artist": "Ada, Bea", "title": "Windowseat", "duration": None}), "ada|windowseat|0")
        self.assertEqual(map_genre("rap"), {"hip-hop": 1.0})
        self.assertEqual(map_genre("stage & screen"), {"classical": 1.0})
        self.assertEqual(map_genre("new wave"), {"electronic": 0.5, "rock": 0.5})
        self.assertEqual(map_genre("pop/rock"), {"pop": 0.5, "rock": 0.5})
        self.assertEqual(map_genre("r&b"), {"soul": 1.0})
        self.assertEqual(map_genre("christmas"), {"holiday": 1.0})
        self.assertEqual(map_genre("not-a-real-genre-xyz"), {})
        self.assertEqual(set(FAMILIES), {
            "hip-hop", "edm", "electronic", "pop", "rock", "hard", "indie", "folk", "soul",
            "jazz", "classical", "ambient", "world", "holiday"})
        for key, weights in GENRE_MAP.items():
            self.assertAlmostEqual(sum(weights.values()), 1.0, places=5, msg=key)
            self.assertTrue(set(weights) <= set(FAMILIES), key)
        self.assertGreaterEqual(len(MOODS), 80)
        for pair in MOODS.values():
            self.assertGreaterEqual(pair[0], 0.0)
            self.assertLessEqual(pair[0], 1.0)
            self.assertGreaterEqual(pair[1], 0.0)
            self.assertLessEqual(pair[1], 1.0)
        self.assertEqual(matched_keywords("An acoustic christmas evening"), ["christmas", "acoustic"])
        self.assertEqual(songinfo._mood_average(["Calm/Peaceful"])["n"], 1)
        self.assertEqual(songinfo._mood_average(["Bravado"])["n"], 1)
        self.assertEqual(matched_keywords("soulful"), [])
        self.assertGreaterEqual(MA_GENRES_BEFORE_SKIP, 2)
        self.assertLessEqual(GATHER_BUDGET, 8.0)

    async def test_families_from_album_and_artist_when_track_is_empty(self):
        facts = _facts(album_genres=["Pop/Rock"], artist_genres=["Rap"], year=2018, album_type="single")
        with TemporaryDirectory() as tmp:
            info = await gather(_track(), FakeMA(facts), cache_dir=Path(tmp) / "songinfo", session=BoomSession())
        self.assertEqual(info["v"], 1)
        self.assertEqual(info["key"], "ada|windowseat|180")
        self.assertEqual(info["genres"], ["pop/rock", "rap"])
        self.assertEqual(info["year"], 2018)
        self.assertEqual(info["album_type"], "single")
        self.assertEqual(info["album"], "Bench")
        self.assertEqual(set(info["families"]), {"pop", "rock", "hip-hop"})
        self.assertAlmostEqual(info["families"]["pop"], info["families"]["rock"], places=3)
        self.assertGreater(info["families"]["pop"], info["families"]["hip-hop"])
        self.assertAlmostEqual(sum(info["families"].values()), 1.0, places=3)
        self.assertEqual(info["sources"], {"ma": "ok", "musicbrainz": "skipped"})
        json.dumps(info)

    async def test_musicbrainz_only_when_ma_lacks_genres(self):
        rich = _facts(track_genres=["Rock"], album_genres=["Jazz"])
        poor = _facts()
        with TemporaryDirectory() as tmp:
            cache = Path(tmp) / "songinfo"
            skipped = FakeMB(_artist_then_recording)
            info = await gather(_track(), FakeMA(rich), cache_dir=cache, session=skipped)
            self.assertEqual(skipped.calls, [])
            self.assertEqual(info["sources"]["musicbrainz"], "skipped")
            self.assertEqual(info["genres"], ["rock", "jazz"])

            asked = FakeMB(_artist_then_recording)
            info = await gather(_track(title="Other Seat"), FakeMA(poor), cache_dir=cache, session=asked)
        self.assertGreaterEqual(len(asked.calls), 1)
        artist_calls = [call for call in asked.calls if call["url"].rstrip("/").endswith("/artist")]
        self.assertEqual(len(artist_calls), 1)
        self.assertNotIn("Other Seat", artist_calls[0]["params"]["query"])
        self.assertIn("Ada", artist_calls[0]["params"]["query"])
        self.assertEqual(artist_calls[0]["headers"]["User-Agent"], USER_AGENT)
        self.assertNotIn("seen live", info["genres"])
        self.assertIn("jazz", info["genres"])
        self.assertEqual(info["families"].get("jazz"), 1.0)
        self.assertEqual(info["year"], 1998)
        self.assertEqual(info["sources"]["musicbrainz"], "ok")
        for call in asked.calls:
            self.assertEqual(call["headers"]["User-Agent"], USER_AGENT)
            self.assertNotIn("authorization", {key.lower() for key in call["headers"]})

    async def test_one_ma_genre_still_asks_musicbrainz(self):
        asked = FakeMB(lambda url, params: (503, "The server is busy"))
        with TemporaryDirectory() as tmp:
            info = await gather(_track(), FakeMA(_facts(album_genres=["Jazz"])),
                                cache_dir=Path(tmp) / "songinfo", session=asked)
        self.assertEqual(len(asked.calls), 1)  # busy: give up, no second request
        self.assertEqual(info["sources"]["musicbrainz"], "error")
        self.assertEqual(info["genres"], ["jazz"])

    async def test_offline_and_env_skip_musicbrainz(self):
        with TemporaryDirectory() as tmp:
            cache = Path(tmp) / "songinfo"
            info = await gather(_track(), FakeMA(_facts()), cache_dir=cache, session=BoomSession(), offline=True)
            self.assertEqual(info["sources"]["musicbrainz"], "offline")
            self.assertEqual(info["sources"]["ma"], "ok")
            with mock.patch.dict("os.environ", {"VIZ_OFFLINE": "1"}):
                info = await gather(_track(title="Second"), FakeMA(_facts()), cache_dir=cache, session=BoomSession())
            self.assertEqual(info["sources"]["musicbrainz"], "offline")

    async def test_dns_failure_skips_the_rest(self):
        class DNS:
            def __init__(self):
                self.calls = 0

            def get(self, *args, **kwargs):
                self.calls += 1
                raise socket.gaierror(-2, "Name or service not known")

        dns = DNS()
        with TemporaryDirectory() as tmp:
            info = await gather(_track(), FakeMA(_facts()), cache_dir=Path(tmp) / "songinfo", session=dns)
        self.assertEqual(dns.calls, 1)
        self.assertEqual(info["sources"]["musicbrainz"], "offline")
        self.assertTrue(songinfo._DNS_DOWN)

    async def test_cache_round_trip_and_negative_expiry(self):
        with TemporaryDirectory() as tmp:
            cache = Path(tmp) / "songinfo"
            ma = FakeMA(_facts(track_genres=["Soul", "Funk"]))
            first = await gather(_track(), ma, cache_dir=cache, session=BoomSession())
            self.assertEqual(ma.calls, 1)
            again = await gather(_track(), ma, cache_dir=cache, session=BoomSession())
            self.assertEqual(ma.calls, 1)
            self.assertEqual(again["genres"], first["genres"])
            self.assertEqual(load_cached(_track(), cache)["key"], first["key"])

            path = songinfo._song_path(cache, first["key"])
            stored = json.loads(path.read_text("utf-8"))
            stored["fetched"] = int(time.time() - POSITIVE_TTL - 5)
            path.write_text(json.dumps(stored), "utf-8")
            self.assertIsNone(load_cached(_track(), cache))

            busy = FakeMB(lambda url, params: (503, "busy"))
            negative = await gather(_track(title="Quiet"), FakeMA(_facts()), cache_dir=cache, session=busy)
            self.assertEqual(negative["sources"]["musicbrainz"], "error")
            self.assertEqual(len(busy.calls), 1)
            held = await gather(_track(title="Quiet"), FakeMA(_facts()), cache_dir=cache, session=busy)
            self.assertEqual(held["sources"]["musicbrainz"], "error")
            self.assertEqual(len(busy.calls), 1)
            self.assertIsNotNone(load_cached(_track(title="Quiet"), cache))

            neg_path = songinfo._song_path(cache, negative["key"])
            body = json.loads(neg_path.read_text("utf-8"))
            body["fetched"] = int(time.time() - NEGATIVE_TTL - 5)
            neg_path.write_text(json.dumps(body), "utf-8")
            self.assertIsNone(load_cached(_track(title="Quiet"), cache))
            await gather(_track(title="Quiet"), FakeMA(_facts()), cache_dir=cache, session=busy)
            self.assertEqual(len(busy.calls), 2)

    async def test_mood_average_and_audio_cache(self):
        facts = _facts(track_genres=["Rock", "Pop"], album_moods=["Aggressive", "Cheerful", "NotAMood"],
                       popularity=56, explicit=False, bpm=128.5, year=2001, album_type="album")
        with TemporaryDirectory() as tmp:
            cache = Path(tmp) / "songinfo"
            key = track_key(_track())
            audio = {"energy": 0.2, "bands": [1, 2]}
            audio_path = songinfo._audio_path(cache, key)
            audio_path.parent.mkdir(parents=True)
            audio_path.write_text(json.dumps(audio), "utf-8")
            info = await gather(_track(), FakeMA(facts), cache_dir=cache, session=BoomSession())
        self.assertEqual(info["moods"], ["aggressive", "cheerful", "notamood"])
        self.assertEqual(info["mood_av"], {"energy": 0.8, "valence": 0.53, "n": 2})
        self.assertEqual(info["popularity"], 56)
        self.assertIs(info["explicit"], False)
        self.assertEqual(info["bpm"], 128.5)
        self.assertEqual(info["audio"], audio)
        self.assertEqual(info["sources"]["musicbrainz"], "skipped")

    async def test_keywords_holiday_and_failing_ma(self):
        facts = _facts(album_genres=["Christmas"], keywords=["acoustic"])
        with TemporaryDirectory() as tmp:
            info = await gather(_track(), FakeMA(facts), cache_dir=Path(tmp) / "songinfo",
                                session=BoomSession(), offline=True)
        self.assertEqual(info["families"], {"holiday": 1.0})
        self.assertEqual(info["keywords"], ["acoustic", "christmas"])
        self.assertIn("christmas", DESCRIPTION_KEYWORDS)

        with TemporaryDirectory() as tmp:
            info = await gather(_track(), FakeMA(error=ConnectionError("nope")),
                                cache_dir=Path(tmp) / "songinfo", session=BoomSession(), offline=True)
        self.assertIsInstance(info, dict)
        self.assertEqual(info["sources"]["ma"], "error")
        self.assertEqual(info["album"], "Bench")
        self.assertEqual(info["genres"], [])
        json.dumps(info)

        with TemporaryDirectory() as tmp:
            info = await gather(_track(), None, cache_dir=Path(tmp) / "songinfo", offline=True)
        self.assertEqual(info["sources"]["ma"], "off")


class _API:
    def __init__(self, fail=()):
        self.fail = set(fail)
        self.calls = []

    async def command(self, command, **args):
        self.calls.append((command, dict(args)))
        if args.get("media_type") in self.fail:
            raise RuntimeError("down")
        if args.get("media_type") == "track":
            return {
                "name": "Windowseat",
                "duration": 180,
                "metadata": {"genres": [], "mood": None, "style": None, "explicit": False, "popularity": 56},
                "audio_metadata": {"bpm": 96},
                "external_ids": [["isrc", "ZZ0000000001"], ["musicbrainz_recordingid",
                                 "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"]],
                "album": {"item_id": "a1", "provider": "library", "media_type": "album", "name": "Bench"},
                "artists": [{
                    "item_id": "r1", "provider": "library", "media_type": "artist", "name": "Ada",
                    "external_ids": [["musicbrainz_artistid", "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"]],
                }],
            }
        if args.get("media_type") == "album":
            return {
                "name": "Bench", "year": 2018, "album_type": "Single",
                "metadata": {
                    "genres": ["Pop/Rock"],
                    "mood": "Cheerful, Reflective",
                    "style": "Alternative Pop/Rock",
                    "release_date": "2018-04-01T00:00:00",
                    "description": "Recorded in a small room with an acoustic guitar, this christmas set stays quiet.",
                },
            }
        if args.get("media_type") == "artist":
            return {
                "name": "Ada",
                "external_ids": [["musicbrainz_artistid", "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"]],
                "metadata": {
                    "genres": [],
                    "mood": "Mellow",
                    "style": None,
                    "artist_entity_type": "Person",
                    "life_span": {"begin": "1970", "end": None, "ended": False},
                    "description": "A singer who likes long walks and never quotes a song.",
                },
            }
        raise AssertionError(args)


class ItemFactsTest(unittest.IsolatedAsyncioTestCase):
    async def test_album_level_genres_and_no_description_text(self):
        api = _API()
        got = await MAClient.get_item_facts(api, _track())
        self.assertEqual(got["status"], "ok")
        self.assertEqual(got["track"]["genres"], [])
        self.assertEqual(got["album"]["genres"], ["Pop/Rock"])
        self.assertEqual(got["album"]["moods"], ["Cheerful", "Reflective"])
        self.assertEqual(got["album"]["styles"], ["Alternative Pop/Rock"])
        self.assertEqual(got["album"]["year"], 2018)
        self.assertEqual(got["album"]["album_type"], "single")
        self.assertEqual(got["album"]["release_date"], "2018-04-01")
        self.assertEqual(got["keywords"], ["christmas", "acoustic"])
        self.assertEqual(got["track"]["explicit"], False)
        self.assertEqual(got["track"]["popularity"], 56)
        self.assertEqual(got["track"]["bpm"], 96.0)
        self.assertEqual(got["track"]["external_ids"]["musicbrainz_recordingid"],
                         "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
        self.assertEqual(got["artist"]["artist_entity_type"], "person")
        self.assertEqual(got["artist"]["life_span"], {"begin": "1970", "ended": False})
        self.assertEqual(got["artist"]["external_ids"]["musicbrainz_artistid"],
                         "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
        blob = json.dumps(got)
        self.assertNotIn("small room", blob)
        self.assertNotIn("long walks", blob)
        self.assertNotIn("description", blob)
        self.assertTrue(api.calls)
        self.assertTrue(all(name == "music/item" for name, _ in api.calls))
        self.assertTrue(all(args["allow_update_metadata"] is False for _, args in api.calls))
        self.assertEqual([args["media_type"] for _, args in api.calls], ["track", "album", "artist"])

    async def test_failed_calls_stay_partial(self):
        missing = await MAClient.get_item_facts(_API(), {"title": "Windowseat"})
        self.assertEqual(missing["status"], "none")
        self.assertEqual(missing["album"]["genres"], [])

        failed = await MAClient.get_item_facts(_API(fail={"track"}), _track())
        self.assertEqual(failed["status"], "error")

        partial = await MAClient.get_item_facts(_API(fail={"artist"}), _track())
        self.assertEqual(partial["status"], "ok")
        self.assertEqual(partial["album"]["genres"], ["Pop/Rock"])
        self.assertEqual(partial["artist"]["genres"], [])
        self.assertIn("christmas", partial["keywords"])
