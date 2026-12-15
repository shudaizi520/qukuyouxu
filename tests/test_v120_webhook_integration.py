import tempfile
import unittest
from pathlib import Path

from helper.behavior_store import BehaviorRepository
from helper.profiles import ProfileRegistry
from helper.scoped_store import ScopedStore
from helper.store import Store


def payload(event, track="1", *, player="phone", duration=200000, offset=0,
            account="10", machine="machine-a", library="15", rating=None):
    metadata = {
        "ratingKey": str(track),
        "type": "track",
        "title": f"Song {track}",
        "duration": duration,
        "viewOffset": offset,
        "librarySectionID": library,
    }
    if rating is not None:
        metadata["userRating"] = rating
    return {
        "event": event,
        "Account": {"id": account, "title": "owner"},
        "Server": {"uuid": machine, "title": "Main"},
        "Player": {"uuid": player, "title": "Phone"},
        "Metadata": metadata,
    }


class WebhookIntegrationV120Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name))
        self.registry = ProfileRegistry(self.store)
        self.registry.update(
            "default",
            token="owner-secret",
            account={"id": "10", "username": "owner"},
            server={"machine": "machine-a", "name": "Main", "url": "http://plex:32400"},
            library={"id": "15", "name": "Music"},
        )
        self.repo = BehaviorRepository(self.store)

    def tearDown(self):
        self.temp.cleanup()

    def test_stop_is_recorded_only_after_same_player_starts_next_track(self):
        from helper.plex_webhook import apply_webhook_event

        apply_webhook_event(self.store, self.registry, payload("media.play"), now=0)
        apply_webhook_event(
            self.store, self.registry,
            payload("media.stop", offset=20000), now=20,
        )
        self.assertEqual([], self.repo.list_events("default", 20))

        apply_webhook_event(self.store, self.registry, payload("media.play", "2"), now=25)

        rows = self.repo.list_events("default", 25)
        self.assertEqual("confirmed_skip", rows[0]["kind"])
        self.assertEqual(0.45, rows[0]["value"])

    def test_webhook_duration_falls_back_to_matching_profile_catalog_only(self):
        from helper.plex_webhook import apply_webhook_event

        ScopedStore(self.store, "default").set("catalog", [{"id": "1", "duration": 200}])
        apply_webhook_event(self.store, self.registry, payload("media.play", duration=0), now=0)
        apply_webhook_event(
            self.store, self.registry,
            payload("media.stop", duration=0, offset=20000), now=20,
        )
        apply_webhook_event(self.store, self.registry, payload("media.play", "2"), now=25)

        row = self.repo.list_events("default", 25)[0]
        self.assertEqual(200.0, row["duration"])
        self.assertEqual("confirmed_skip", row["kind"])

    def test_missing_library_id_uses_the_uniquely_matched_profile_session(self):
        from helper.plex_webhook import active_session_count, apply_webhook_event

        self.registry.create_for_library(
            "default", {"id": "16", "name": "Classical"}, profile_id="classical",
        )
        ScopedStore(self.store, "default").set("catalog", [
            {"id": "1", "duration": 200}, {"id": "2", "duration": 200},
        ])
        ScopedStore(self.store, "classical").set("catalog", [
            {"id": "9", "duration": 200},
        ])

        apply_webhook_event(self.store, self.registry, payload("media.play", "1"), now=0)
        apply_webhook_event(
            self.store, self.registry,
            payload("media.stop", "1", library="", offset=20000), now=20,
        )
        sessions = ScopedStore(self.store, "default").get("behavior_sessions")
        self.assertEqual(0, active_session_count(sessions, now=21))

        apply_webhook_event(self.store, self.registry, payload("media.play", "2"), now=55)

        self.assertEqual([], self.repo.list_events("default", 55))
        self.assertEqual([], self.repo.list_events("classical", 55))

    def test_scrobble_and_rating_update_relational_aggregates(self):
        from helper.plex_webhook import apply_webhook_event

        complete = apply_webhook_event(
            self.store, self.registry,
            payload("media.scrobble", offset=190000), now=100,
        )
        avoid = apply_webhook_event(
            self.store, self.registry,
            payload("media.rate", "2", rating=2), now=110,
        )

        states = self.repo.load_track_states("default")
        self.assertEqual("recorded", complete["status"])
        self.assertEqual("recorded", avoid["status"])
        self.assertGreater(states["1"]["positive_evidence"], 0)
        self.assertTrue(states["2"]["hard_avoid"])

    def test_clearing_a_plex_rating_is_neutral_not_a_hard_avoid(self):
        from helper.plex_webhook import apply_webhook_event

        result = apply_webhook_event(
            self.store, self.registry,
            payload("media.rate", "2", rating=0), now=110,
        )

        self.assertEqual("accepted", result["status"])
        self.assertEqual([], self.repo.list_events("default", 110))
        self.assertEqual({}, self.repo.load_track_state("default", "2"))

    def test_changed_rating_clears_only_rating_exclusion_even_within_one_session(self):
        from helper.plex_webhook import apply_webhook_event

        for i, rating in enumerate([2, 6, 2, 0]):
            apply_webhook_event(self.store, self.registry, payload("media.rate", rating=rating), now=100+i)
            state = self.repo.load_track_state("default", "1")
            self.assertEqual(rating == 2, state["hard_avoid"])
            self.assertEqual(0, state["skip_evidence"])

    def test_legacy_rating_block_can_be_cleared_without_touching_explicit_blocks(self):
        from helper.plex_webhook import apply_webhook_event

        for tid, kind in [("1", "low_rating"), ("2", "explicit_avoid"), ("3", None)]:
            if kind:
                self.repo.append_event("default", {"event_key": tid, "track_id": tid,
                                       "kind": kind, "at": 100, "value": -1})
            self.repo.save_track_state("default", tid, {
                "hard_avoid": True, "skip_evidence": 3, "updated_at": 100})
            apply_webhook_event(self.store, self.registry, payload("media.rate", tid, rating=0), now=120)
        states = self.repo.load_track_states("default")
        self.assertFalse(states["1"]["hard_avoid"])
        self.assertEqual(0, states["1"]["skip_evidence"])
        self.assertTrue(states["2"]["hard_avoid"])
        self.assertTrue(states["3"]["hard_avoid"])

    def test_published_discovery_track_updates_discovery_baseline(self):
        from helper.plex_webhook import apply_webhook_event

        ScopedStore(self.store, "default").set("daily_published_view", {
            "published_at": 90,
            "items": [{"id": "1", "bucket": "新鲜发现"}],
        })

        apply_webhook_event(self.store, self.registry, payload("media.play"), now=100)
        apply_webhook_event(
            self.store, self.registry,
            payload("media.scrobble", offset=190000), now=290,
        )

        user = self.repo.load_user_state("default")
        self.assertEqual(1, user["discovery_valid"])
        self.assertEqual(1, user["discovery_completed"])

    def test_load_snapshot_migrates_legacy_once_and_keeps_profiles_isolated(self):
        from helper.plex_webhook import load_behavior_snapshot

        owner = ScopedStore(self.store, "default")
        owner.set("behavior_events", [{"track_id": "7", "kind": "completed", "value": 1, "at": 100}])
        first = load_behavior_snapshot(owner, 100)
        second = load_behavior_snapshot(owner, 100)

        self.assertIn("7", first)
        self.assertEqual(first, second)
        self.assertEqual([], self.repo.list_events("friend", 100))

    def test_migration_rebuild_does_not_double_count_existing_v2_evidence(self):
        from helper.plex_webhook import load_behavior_snapshot

        owner = ScopedStore(self.store, "default")
        owner.set("behavior_events", [
            {"track_id": "7", "kind": "completed", "value": 1, "at": 90},
        ])
        current = {
            "event_key": "already-v2",
            "track_id": "8",
            "kind": "completed",
            "value": 1,
            "at": 100,
        }
        self.repo.record_evidence("default", current, 100)

        snapshot = load_behavior_snapshot(owner, 100)

        self.assertAlmostEqual(1.0, snapshot["7"]["positive_evidence"], places=6)
        self.assertEqual(1.0, snapshot["8"]["positive_evidence"])
        self.assertEqual(2, self.repo.load_user_state("default")["valid_outcomes"])

    def test_incomplete_migration_marker_is_rebuilt_on_next_read(self):
        from helper.plex_webhook import load_behavior_snapshot

        owner = ScopedStore(self.store, "default")
        self.repo.append_event("default", {
            "event_key": "migrated-before-restart",
            "track_id": "7",
            "kind": "completed",
            "value": 1,
            "at": 100,
        })
        self.store.set("profile:default:behavior_v2_migration", {
            "complete": True,
            "aggregates_complete": False,
            "at": 100,
        })

        snapshot = load_behavior_snapshot(owner, 100)

        self.assertEqual(1.0, snapshot["7"]["positive_evidence"])
        marker = self.store.get("profile:default:behavior_v2_migration")
        self.assertTrue(marker["aggregates_complete"])


if __name__ == "__main__":
    unittest.main()
