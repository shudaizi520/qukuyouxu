"""Daily Plex matches must recover from incomplete analysis without editing playlists."""
from unittest import TestCase
from unittest.mock import patch
from xml.etree import ElementTree as ET

from helper.clients import PlexNotFound, parse_plex_track
from helper.daily_mix_v2 import recommend_rotating_v2
from helper.plex_similarity import read_plex_similar
from tests.test_v120_sonic_fallback import Engine, NOW, legacy, track


HOUR = 3600


class MusicServer:
    def __init__(self):
        self.calls = []
        self.results = {"nearest": [], "similar": PlexNotFound()}

    def _xml(self, path, params):
        suffix = path.rsplit("/", 1)[-1]
        self.calls.append(suffix)
        result = self.results[suffix]
        if isinstance(result, Exception):
            raise result
        root = ET.Element("MediaContainer")
        for key in result:
            ET.SubElement(root, "Track", ratingKey=key)
        return root


class PlexSimilarityTests(TestCase):
    def setUp(self):
        self.server = MusicServer()
        self.engine = Engine(self.server)
        self.tracks = [track(i) for i in range(1, 16)]
        self.history = [{"id": "1", "viewed_at": NOW - 60}]

    def preview(self, at=NOW):
        with patch("helper.daily_mix_v2.resolve_profile_playback_account", return_value=("1", {})), \
             patch("helper.daily_mix_v2.read_plex_history_cached", return_value=(self.history, {}, "cache")):
            result = recommend_rotating_v2(
                self.engine, legacy, self.tracks, {}, {}, {"size": 10}, [], [], at,
                "test", behavior={}, user_state={},
            )
        self.engine.store.values["daily_similarity_cache"] = result["_v2_state"]["similarity_cache"]
        return result["stats"]

    @property
    def cache(self):
        return self.engine.store.get("daily_similarity_cache")

    def test_unmarked_empty_entries_removed_only_in_current_scope(self):
        empty = {"ids": [], "fetched_at": NOW - 20}
        hit = {"ids": ["3"], "fetched_at": NOW - 20}
        self.cache.update({"scope:1": empty, "scope:2": empty, "other:1": empty, "scope:4": hit})
        self.server.results["nearest"] = ["2"]
        stats = self.preview()
        self.assertEqual(["nearest"], self.server.calls)
        self.assertEqual(1, stats["sonic_seed_count"])
        self.assertNotIn("scope:2", self.cache)
        self.assertEqual(empty, self.cache["other:1"])
        self.assertEqual(hit, self.cache["scope:4"])

    def test_empty_ttl_six_hours_and_positive_ttl_seven_days(self):
        self.preview()
        self.server.results["nearest"] = ["2"]
        self.preview(NOW + 6 * HOUR - 1)
        self.assertEqual(["nearest", "similar"], self.server.calls)
        self.assertEqual(1, self.preview(NOW + 6 * HOUR)["sonic_seed_count"])
        self.assertEqual(["nearest", "similar", "nearest"], self.server.calls)
        self.server.calls.clear()
        self.server.results["nearest"] = []
        self.assertEqual(1, self.preview(NOW + 174 * HOUR - 1)["sonic_seed_count"])
        self.assertEqual([], self.server.calls)
        self.assertEqual(0, self.preview(NOW + 174 * HOUR)["sonic_seed_count"])
        self.assertEqual(["nearest", "similar"], self.server.calls)

    def test_cached_matches_have_same_shape_without_network_access(self):
        for ids in (["2"], []):
            with self.subTest(ids=ids):
                cache = {}
                self.server.results["nearest"] = ids
                first = read_plex_similar(self.server, ["1"], self.tracks, cache, "scope", NOW)
                cached = read_plex_similar(None, ["1"], self.tracks, cache, "scope", NOW + 60)
                self.assertEqual(ids, first["1"]["ids"])
                self.assertEqual(first, cached)

    def test_analysis_completion_retries_before_six_hours(self):
        marker = parse_plex_track(ET.fromstring('<Track ratingKey="1" musicAnalysisVersion="1"/>'))
        self.assertEqual(1, marker["music_analysis_version"])
        self.tracks[0]["music_analysis_version"] = 1
        self.preview()
        self.server.results["nearest"] = ["1", "2", "2", "99999"]
        for t in self.tracks:
            t["music_analysis_version"] = 1
        stats = self.preview(NOW + 30)
        self.assertEqual(1, stats["sonic_seed_count"])
        self.assertEqual(1, stats["recent_seed_count"])
        self.assertEqual(["2"], self.cache["scope:1"]["ids"])
        self.assertEqual(1, self.preview(NOW + 40)["sonic_seed_count"])
        self.assertEqual(3, len(self.server.calls))

    def test_new_audio_refreshes_existing_neighbours_only_when_ready(self):
        for t in self.tracks:
            t["music_analysis_version"] = 1
        self.server.results["nearest"] = ["2"]
        self.preview()
        self.cache["other:1"] = dict(self.cache["scope:1"])
        self.tracks.reverse()
        self.tracks.append(track(16))
        self.server.results["nearest"] = ["16", "2"]
        self.preview(NOW + 60)
        self.assertEqual(["nearest"], self.server.calls)
        self.tracks[-1]["music_analysis_version"] = 1
        self.preview(NOW + 120)
        self.assertEqual(["16", "2"], self.cache["scope:1"]["ids"])
        self.assertEqual(["2"], self.cache["other:1"]["ids"])
        # Swapping an unrelated song for a new match leaves the total unchanged.
        self.tracks[0] = dict(track(17), music_analysis_version=1)
        self.server.results["nearest"] = ["17", "16"]
        self.preview(NOW + 180)
        self.assertEqual(["17", "16"], self.cache["scope:1"]["ids"])
        self.assertEqual(["nearest"] * 3, self.server.calls)

    def test_transient_failure_is_not_a_cached_miss(self):
        self.server.results["nearest"] = TimeoutError()
        stats = self.preview()
        self.assertNotIn("scope:1", self.cache)
        self.assertEqual("曲库关系", stats["similarity_source"])
        self.assertEqual(1, stats["similarity_error_count"])
        self.server.results["nearest"] = ["2"]
        self.assertEqual(1, self.preview(NOW + 1)["sonic_seed_count"])

    def test_generic_and_legacy_matches_are_not_reported_as_audio(self):
        self.server.results["similar"] = ["2"]
        self.history.append({"id": "3", "viewed_at": NOW - 40})
        self.cache["scope:3"] = {"ids": ["4"], "fetched_at": NOW - 60}
        stats = self.preview()
        self.assertEqual(0, stats["sonic_seed_count"])
        self.assertEqual(2, stats["plex_similar_seed_count"])
        self.assertEqual(["nearest", "similar"], self.server.calls)

    def test_generic_match_does_not_hide_newly_ready_sonic_result(self):
        self.server.results["similar"] = ["2"]
        self.preview()
        self.assertEqual(0, self.preview(NOW + 60)["sonic_seed_count"])
        self.assertEqual(2, len(self.server.calls))
        for t in self.tracks:
            t["music_analysis_version"] = 1
        self.server.results["nearest"] = ["3"]
        self.assertEqual(1, self.preview(NOW + 120)["sonic_seed_count"])
        self.assertEqual(["3"], self.cache["scope:1"]["ids"])

    def test_timeout_can_use_generic_fallback_without_caching_it(self):
        self.server.results.update(nearest=TimeoutError(), similar=["3"])
        stats = self.preview()
        self.assertEqual(1, stats["plex_similar_seed_count"])
        self.assertEqual(0, stats["sonic_seed_count"])
        self.assertNotIn("scope:1", self.cache)
        self.server.results["nearest"] = ["2"]
        self.assertEqual(1, self.preview(NOW + 1)["sonic_seed_count"])

    def test_no_recent_plays_no_queries(self):
        self.history.clear()
        stats = self.preview()
        self.assertEqual(0, stats["sonic_seed_count"])
        self.assertEqual(0, stats["recent_seed_count"])
        self.assertEqual([], self.server.calls)

    def test_negative_or_future_receipts_are_not_positive_reference_tracks(self):
        self.history[:] = [
            {"id": "1", "viewed_at": NOW - 60, "value": -1},
            {"id": "2", "viewed_at": NOW + 60},
            {"id": "3", "viewed_at": NOW - 60, "kind": "low_rating", "value": -1},
        ]
        stats = self.preview()
        self.assertEqual(0, stats["recent_seed_count"])
        self.assertEqual([], self.server.calls)
