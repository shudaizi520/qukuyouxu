"""Automatic Daily Mix rotation follows consumption of this profile's playlist."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helper.behavior_store import BehaviorRepository
from helper.daily import day_at
from helper.library_engine import LibraryEngine
from helper.profiles import ProfileRegistry
from helper.scoped_store import ScopedStore
from helper.store import Store
from tests.test_daily_fixed_playlist import _DailyPlex
from tests.test_v120_daily_mix import DAY, NOW, track


class MusicPlex(_DailyPlex):
    def __init__(self):
        super().__init__(existing=False)
        self.catalog = [dict(track(i), guid=f"music-{i}", paths=[]) for i in range(1, 241)]
        self.item_id = 10000

    def tracks(self, section):
        return self.catalog

    def append(self, playlist_id, ids):
        # Each Plex playlist item has a unique identity across updates.
        for tid in ids:
            self.item_id += 1
            self.playlists_by_id[str(playlist_id)]["items"].append(
                {"id": tid, "item_id": str(self.item_id)}
            )


class DailyInactivityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Store(Path(tmp.name))
        registry = ProfileRegistry(base)
        registry.update("default", account={"id": "10", "username": "owner"},
                        server={"machine": "machine-a"}, library={"id": "15"})
        self.store = ScopedStore(base, "default")
        self.repo = BehaviorRepository(base)
        self.store.set("settings", dict(self.store.get("settings"), plex_url="http://plex",
                                        plex_token="test-token", section="15"))
        self.store.set("daily_settings", {"size": 100, "enabled": True})
        self.plex = MusicPlex()
        self.engine = LibraryEngine(self.store, plex_factory=lambda _: self.plex)
        self.history = []
        for name, value in (("resolve_profile_playback_account", ("10", {})),
                            ("read_plex_history_cached", (self.history, {}, "cache")),
                            ("read_plex_similar", {})):
            mocked = patch("helper.daily_mix_v2." + name, return_value=value)
            mocked.start()
            self.addCleanup(mocked.stop)
        self.engine.daily_auto(scheduled=True, now=NOW)
        self.initial = self.members()
        self.assertEqual(100, len(self.initial))

    def members(self):
        return [x["id"] for x in self.plex.playlist_state(self.store.get("daily_managed")["id"])["items"]]

    def test_first_generation_and_later_previews_use_one_track_list_each(self):
        self.assertEqual(240, self.store.get("sonic_status")["total"])
        self.plex.catalog[0]["music_analysis_version"] = 1
        with patch.object(self.plex, "tracks", wraps=self.plex.tracks) as tracks, \
             patch.object(self.plex, "sonic_mode", create=True, side_effect=TimeoutError):
            self.engine.preview_daily(now=NOW + DAY)
        tracks.assert_called_once_with("15")
        status = self.store.get("sonic_status")
        self.assertEqual(("unknown", 1, 240), (status["mode"], status["analyzed"], status["total"]))
        self.assertEqual(self.initial, self.members())

    def test_idle_checks_preserve_order_history_and_learning_until_playback_resumes(self):
        keys = ("daily_history", "daily_managed", "daily_published_view", "snapshots")
        before = {k: self.store.get(k) for k in keys}
        for day in (1, 2, 7, 30):
            at = NOW + day * DAY
            result = self.engine.daily_auto(scheduled=True, now=at)
            self.assertEqual(self.initial, self.members())
            self.assertEqual(0, result["written"])
            self.assertEqual(day_at(at), self.store.get("daily_auto_checked_date"))
        self.assertEqual(before, {k: self.store.get(k) for k in keys})
        self.assertEqual([], self.repo.list_events("default", at))
        self.assertEqual({}, self.repo.load_track_states("default"))
        self.assertEqual({}, self.repo.load_user_state("default"))

        self.history.append({"id": self.initial[0], "viewed_at": at + 100})
        self.engine.daily_auto(scheduled=True, now=at + DAY)
        self.assertNotIn(self.initial[0], self.members())
        self.assertEqual(2, len(set(self.members()) - set(self.initial)))
        resumed = self.members()
        self.engine.daily_auto(scheduled=True, now=at + 2 * DAY)
        self.assertEqual(resumed, self.members())

    def test_light_use_counts_distinct_members_across_all_sources(self):
        a, b, c, other = self.initial[:4]
        self.plex.catalog[int(a)-1]["last_viewed_at"] = NOW + 100
        for index, (tid, kind) in enumerate([(a, "completed"), (a, "completed"),
                                             (b, "confirmed_skip"), (other, "high_rating")]):
            at = NOW + 100 + index
            self.repo.record_evidence("default", dict(track_id=tid, kind=kind, at=at,
                                      event_key=str(index), value=1, progress=1), at)
        outside = next(t["id"] for t in self.plex.catalog if t["id"] not in self.initial)
        self.history.extend([{"id": tid, "viewed_at": NOW + seconds}
                             for tid, seconds in [(a, 100), (c, 200), (outside, 300),
                                                  (other, -10), (other, DAY+10)]])
        self.engine.daily_auto(scheduled=True, now=NOW + DAY)
        plan = self.store.get("daily_plan")
        self.assertEqual(3, plan["rolling"]["consumed"])
        self.assertEqual(3, plan["rolling"]["rotated_unplayed"])
        self.assertEqual(6, len(set(self.members()) - set(self.initial)))
        self.assertTrue({a, b, c}.isdisjoint(self.members()))

    def test_active_days_keep_normal_rotation_and_replace_all_consumed(self):
        for count, expected in [(9, 18), (25, 25)]:
            self.history[:] = [{"id": tid, "viewed_at": NOW + 100} for tid in self.initial[:count]]
            plan = self.engine._preview_daily(NOW + DAY, origin="auto")
            selected = {r["id"] for r in plan["items"]}
            self.assertEqual(expected, len(selected - set(self.initial)))
            self.assertTrue(selected.isdisjoint(self.initial[:count]))

    def test_first_song_after_long_break_is_not_reselected_as_its_own_replacement(self):
        tid = self.initial[0]
        self.plex.catalog[int(tid)-1].update(last_viewed_at=NOW + 30 * DAY - 100, user_rating=10)
        self.engine.daily_auto(scheduled=True, now=NOW + 30 * DAY)
        self.assertNotIn(tid, self.members())
        self.assertEqual(2, len(set(self.members()) - set(self.initial)))

    def test_idle_still_honors_exclusions_and_manual_refresh(self):
        excluded = self.initial[0]
        self.store.set("feedback", {"tracks": {excluded: {"value": "avoid"}}})
        self.engine.daily_auto(scheduled=True, now=NOW + DAY)
        self.assertNotIn(excluded, self.members())
        self.assertEqual(1, len(set(self.members()) - set(self.initial)))
        self.assertEqual(0, self.store.get("daily_plan")["rolling"]["consumed"])
        manual = self.engine.preview_daily(now=NOW + 2 * DAY)
        self.assertEqual(18, manual["rolling"]["rotated_unplayed"])
        full = self.engine.preview_daily(now=NOW + 2 * DAY, force_full=True)
        self.assertTrue(set(self.members()).isdisjoint(r["id"] for r in full["items"]))
