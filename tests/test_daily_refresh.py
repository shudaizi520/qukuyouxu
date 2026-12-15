"""Daily recommendation calibration, rotation and artist exploration."""
import copy
import unittest
from unittest.mock import patch

from helper.daily_mix_v2 import recommend_rotating_v2, select_daily_mix_v2
from helper.preference_model import apply_evidence, materialize_track_state
from tests.test_v120_daily_mix import track, NOW, DAY
from tests.test_v120_sonic_fallback import Engine, legacy


class DailyRefreshTests(unittest.TestCase):
    def test_history_calibration_is_a_projection_and_respects_decay(self):
        from helper.daily_learning import calibrated_preferences
        at = NOW - 10 * DAY
        events = [dict(track_id=str(i), at=at+i, kind="completed", progress=p, value=1)
                  for i, p in enumerate([.55, .85, .9, None])]
        states = {}
        for e in events:
            state, _ = apply_evidence({}, {}, e, e["at"])
            states[e["track_id"]] = materialize_track_state(state, NOW)
        outcomes = [{"at": e["at"], "completed": True} for e in events]
        outcomes.append({"at": at, "track_id": "other", "completed": True})
        user = {"discovery_outcomes": outcomes}
        before = copy.deepcopy((states, user, events))
        adjusted, projected, stats = calibrated_preferences(states, user, events, NOW)
        for i, weight in enumerate([.35, .75, 1, .35]):
            self.assertAlmostEqual(adjusted[str(i)]["positive_evidence"],
                                   states[str(i)]["positive_evidence"] * weight)
        self.assertEqual([.35, .75, 1, .35, 1], [x.get("credit", 1) for x in projected["discovery_outcomes"]])
        self.assertEqual(3, stats["calibrated_listens"])
        self.assertEqual(3, stats["calibrated_outcomes"])
        self.assertEqual(before, (states, user, events))
        self.assertFalse(adjusted["0"].get("last_positive_at"))
        self.assertEqual(at+2, adjusted["2"]["last_positive_at"])

    def test_ambiguous_receipts_dont_rewrite_samples_or_erase_new_listen(self):
        from helper.daily_learning import calibrated_preferences
        events = [dict(track_id=i, at=NOW-60, kind="completed", progress=.52, value=1) for i in ("1","2")]
        states = {"1": {"positive_evidence": 2, "updated_at": NOW, "last_positive_at": NOW}}
        user = {"discovery_outcomes": [{"at": NOW-60, "completed": True}]}
        adjusted, projected, _ = calibrated_preferences(states, user, events, NOW)
        self.assertEqual(NOW, adjusted["1"]["last_positive_at"])
        self.assertEqual(user, projected)

    def test_adapter_uses_adjusted_preferences_and_preserves_play_block(self):
        rows = [track(i) for i in range(1, 30)]
        engine = Engine(None)
        event = dict(track_id="1", at=NOW-10, progress=.53, value=1, kind="completed")
        state, _ = apply_evidence({}, {}, event, NOW-10)
        with patch("helper.daily_mix_v2.resolve_profile_playback_account",return_value=("a", {})), \
             patch("helper.daily_mix_v2.read_plex_history_cached",
                   return_value=([{"id":"1","viewed_at":NOW-11}], {}, "cache")), \
             patch("helper.daily_mix_v2.read_plex_similar", return_value=["2"]) as sonic:
            result = recommend_rotating_v2(engine, legacy, rows, {}, {}, {"size": 20}, [], [], NOW,
                                           "test", behavior={"1": state}, learning_events=[event])
        self.assertNotIn("1", [x["id"] for x in result["items"]])
        self.assertEqual(1, result["stats"]["calibrated_listens"])
        sonic.assert_not_called()

    def test_partial_play_before_history_sync_is_blocked_but_not_a_seed(self):
        rows = [track(i) for i in range(1, 10)]
        engine = Engine(None)
        event = dict(track_id="1", at=NOW-10, progress=.53, value=.35, kind="effective_listen")
        state, _ = apply_evidence({}, {}, event, NOW-10)
        with patch("helper.daily_mix_v2.resolve_profile_playback_account", return_value=("a", {})), \
             patch("helper.daily_mix_v2.read_plex_history_cached", return_value=([], {}, "cache")), \
             patch("helper.daily_mix_v2.read_plex_similar") as sonic:
            result = recommend_rotating_v2(engine, legacy, rows, {}, {}, {"size": 9}, [], [], NOW,
                                           "test", behavior={"1": state}, learning_events=[event])
        self.assertNotIn("1", [x["id"] for x in result["items"]])
        self.assertEqual(1, result["stats"]["excluded_recent_plays"])
        sonic.assert_not_called()

    def rotation(self, count=150, keep=96, refresh=True):
        rows = [track(i) for i in range(1, count+1)]
        ids = [str(i) for i in range(1, 101)]
        history = [{"created_at": NOW - i*DAY, "ids": ids[:18] if i>1 else ids}
                   for i in range(1, 8)]
        return select_daily_mix_v2(rows, {}, {}, {"size": 100}, history, [], NOW, "rolling",
                                   preserve_ids=ids[:keep], refresh=refresh)

    def test_daily_floor_counts_consumption_and_rotates_stale_first(self):
        result = self.rotation()
        ids = [int(x["id"]) for x in result["items"]]
        self.assertEqual(100, len(set(ids)))
        self.assertEqual(18, sum(i > 100 for i in ids))
        self.assertEqual(14, result["stats"]["rotated_unplayed"])
        self.assertTrue(set(range(19,97)).issubset(ids))
        self.assertEqual(96, self.rotation(refresh=False)["stats"]["rolling_retained"])
        self.assertEqual(75, self.rotation(keep=75)["stats"]["rolling_retained"])
        self.assertEqual(result, self.rotation())

    def test_shortage_keeps_unplayed_instead_of_shortening_playlist(self):
        result = self.rotation(count=103, keep=100)
        self.assertEqual(100, len(result["items"]))
        self.assertEqual(97, result["stats"]["rolling_retained"])

    def test_unfamiliar_artist_needs_style_evidence_not_a_generic_tag(self):
        rows = [track(i) for i in range(1, 151)]
        events = [{"id":str(i), "viewed_at":NOW-i} for i in range(1, 31)]
        for i in range(1,31):
            rows.append(track(i+200, count=0, last=0, artist=f"Artist {i}"))
        rows += [track(i, count=0, last=0) for i in range(301, 311)]
        for t in rows:
            t["genres"] = ["Pop"]
            if int(t["id"]) in {1,2,3,4,301,302,303,304}:
                t["styles"] = ["Dream pop"]
        result = select_daily_mix_v2(rows, {}, {}, {"size":50}, [], [], NOW, "new",
                                     play_events=events, behavior={"301":{"cooldown_until":NOW+DAY}})
        self.assertEqual(3, result["stats"]["unfamiliar_matched_added"])
        self.assertEqual({"302","303","304"}, {x["id"] for x in result["items"]
                                               if "新歌手，风格或歌单相近" in x["reasons"]})
        self.assertLessEqual(result["stats"]["discovery_selected_count"],18)

    def test_new_artist_reserve_reuses_existing_quota_and_respects_collaborations(self):
        rows = [track(i) for i in range(1, 90)]
        rows.extend(track(i, count=0, last=0) for i in range(101, 126))
        rows[-1]["artist"] = "Artist 1 / Newcomer"
        events = [{"id": str(i), "viewed_at": NOW - i} for i in range(1, 8)]
        result = select_daily_mix_v2(
            rows, {}, {}, {"size": 50}, [], [], NOW, "sonic", play_events=events,
            similar_ids={"1": [str(i) for i in range(101, 126)]}, sonic_seeds={"1"},
        )
        self.assertEqual(18, result["stats"]["discovery_selected_count"])
        self.assertGreaterEqual(result["stats"]["unheard_matched_added"], 16)
        for row in result["items"]:
            if row["id"] == "125":
                self.assertFalse(any(reason.startswith("新歌手") for reason in row["reasons"]))

    def test_artist_cap_conflict_cannot_shorten_a_full_playlist(self):
        rows = [track(i) for i in range(1, 11)]
        rows.append(track(11, artist="Artist 1 / Artist 2"))
        history = [{"created_at": NOW - i * DAY, "ids": ["1", "2"]} for i in range(1, 6)]
        result = select_daily_mix_v2(
            rows, {}, {}, {"size": 10, "artist_cap": 1}, history, [], NOW, "cap",
            preserve_ids=[str(i) for i in range(1, 11)], refresh=True,
        )
        self.assertEqual(10, result["stats"]["rolling_retained"])
        self.assertFalse(result["stats"]["rule_relaxed"])

    def test_daily_preview_only_requests_extra_rotation_across_calendar_days(self):
        import tempfile
        from pathlib import Path
        from helper.library_engine import LibraryEngine
        from helper.store import Store
        from tests.test_daily_fixed_playlist import _DailyPlex, _recommendation

        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root))
            store.set("settings", dict(store.get("settings"), plex_url="http://plex",
                                       plex_token="test-token", section="11"))
            plex = _DailyPlex(existing=True)
            engine = LibraryEngine(store, plex_factory=lambda _: plex)
            for age, expected in [(10, False), (DAY, True)]:
                store.set("daily_history", [{"ids":["4","5"], "created_at":NOW-age}])
                with patch("helper.daily.recommend_rotating", side_effect=_recommendation) as select:
                    engine.preview_daily(now=NOW)
                self.assertIs(expected, select.call_args.kwargs["refresh"])
