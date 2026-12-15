"""Plexamp listening milestones, tested through the actual webhook and database."""
import tempfile
import unittest

from helper.behavior_store import BehaviorRepository
from helper.plex_webhook import apply_webhook_event
from helper.profiles import ProfileRegistry
from helper.scoped_store import ScopedStore
from helper.store import Store
from tests.test_v120_webhook_integration import payload


class ListenProgressTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Store(tmp.name)
        self.registry = ProfileRegistry(self.base)
        self.registry.update("default", account={"id": "10", "username": "owner"},
                             server={"machine": "machine-a"}, library={"id": "15"})
        self.store = ScopedStore(self.base, "default")
        self.store.set("daily_published_view", {
            "published_at": 1, "plan_id": "batch",
            "items": [{"id": "1", "bucket": "新鲜发现"}],
        })
        self.repo = BehaviorRepository(self.base)

    def send(self, event, when, offset=0, duration=200, track="1"):
        signal = payload("media." + event, track, offset=offset * 1000, duration=duration * 1000)
        return apply_webhook_event(self.base, self.registry, signal, now=1000 + when)

    def check(self, kind, weight):
        event, = self.repo.list_events("default", 100000)
        self.assertEqual(kind, event["kind"])
        self.assertEqual(weight, event["value"])
        state = self.repo.load_track_state("default", "1")
        self.assertAlmostEqual(weight, state["positive_evidence"], places=6)
        self.assertEqual(0, state["skip_evidence"])
        user = self.repo.load_user_state("default")
        self.assertEqual(1, user["valid_outcomes"])
        self.assertEqual(1, user["discovery_valid"])
        self.assertEqual(int(kind == "completed"), user.get("discovery_completed", 0))
        outcome, = user["discovery_outcomes"]
        self.assertEqual(kind == "completed", outcome["completed"])
        self.assertFalse(outcome.get("replayed"))
        return event

    def test_plexamp_midpoint_then_pause_then_finish(self):
        self.send("play", 0, duration=279.753)
        self.send("scrobble", 153.21, duration=279.753)
        event = self.check("effective_listen", 0.35)
        self.assertAlmostEqual(0.54766, event["progress"], places=4)
        self.send("pause", 258.1, duration=279.753)
        self.check("substantial_listen", 0.75)
        self.send("resume", 500, duration=279.753)
        self.send("stop", 521, duration=279.753)
        self.send("play", 522, track="2")
        self.check("completed", 1.0)
        self.repo.rebuild_aggregates("default", 1523)
        self.check("completed", 1.0)

    def test_half_then_next_has_one_weak_signal(self):
        self.send("play", 0)
        self.send("scrobble", 110, 110)
        self.send("scrobble", 111, 110)
        self.send("play", 120, track="2")
        self.check("effective_listen", 0.35)

    def test_next_track_confirms_finish_no_stop_and_no_double_credit(self):
        self.send("play", 0)
        self.send("scrobble", 110)
        self.send("play", 198, track="2")
        self.send("stop", 199, 199)
        self.check("completed", 1.0)

    def test_missing_start_or_duration_never_invents_full_progress(self):
        self.send("scrobble", 0, 199)
        self.assertIsNone(self.check("effective_listen", 0.35)["progress"])

    def test_unknown_duration(self):
        self.send("play", 0, duration=0)
        self.send("scrobble", 100, duration=0)
        self.assertIsNone(self.check("effective_listen", 0.35)["progress"])

    def test_seek_after_start_does_not_earn_completion(self):
        self.send("play", 0)
        self.send("scrobble", 5, 194)
        self.send("stop", 10, 199)
        self.send("play", 11, track="2")
        event, = self.repo.list_events("default", 1012)
        self.assertEqual("confirmed_skip", event["kind"])

    def test_pending_midpoint_cannot_turn_into_completion_after_hours(self):
        self.send("play", 0)
        self.send("scrobble", 110)
        self.send("play", 7200, track="2")
        self.check("effective_listen", 0.35)

    def test_two_pauses_without_offsets_do_not_count_idle_time(self):
        self.send("play", 0)
        self.send("scrobble", 110)
        self.send("pause", 115)
        self.send("resume", 120)
        self.send("pause", 125)
        self.send("resume", 200)
        self.send("stop", 210)
        self.check("effective_listen", 0.35)

    def test_retried_play_with_no_offset_does_not_split_at_midpoint(self):
        self.send("play", 0)
        self.send("scrobble", 110)
        self.send("play", 111)
        self.send("stop", 198)
        self.check("completed", 1.0)

    def test_loop_without_stop_upgrades_first_play_and_credits_second_once(self):
        self.send("play", 0)
        self.send("scrobble", 110)
        self.send("play", 200)
        self.send("scrobble", 310)
        self.send("stop", 398)
        events = self.repo.list_events("default", 1400)
        self.assertEqual(["completed", "completed"], [e["kind"] for e in events])
        self.assertEqual(2, len({e["playback_id"] for e in events}))
        self.assertAlmostEqual(2, self.repo.load_track_state("default", "1")["positive_evidence"], places=4)
        user = self.repo.load_user_state("default")
        self.assertEqual((2, 1, 1), (user["valid_outcomes"], user["discovery_valid"], user["discovery_completed"]))

    def test_history_at_scrobble_timestamp_merges_after_completion(self):
        self.send("play", 0)
        self.send("scrobble", 110)
        self.send("stop", 195)
        self.repo.reconcile_history("default", [{"id": "1", "viewed_at": 1110}], "scope", 1200)
        self.assertIn("history_receipt", self.check("completed", 1.0))

    def test_upgrade_preserves_history_and_original_discovery_after_rotation(self):
        self.send("play", 0)
        self.send("scrobble", 100)
        self.repo.reconcile_history("default", [{"id": "1", "viewed_at": 1100}], "scope", 1150)
        self.store.set("daily_published_view", {"published_at": 1160, "items": []})
        self.send("stop", 180)
        event = self.check("completed", 1.0)
        self.assertIn("history_receipt", event)
        self.assertEqual("batch", event["discovery_batch"])

    def test_exact_thresholds_and_no_retroactive_skip_discount_before_completion(self):
        from helper.playback_learning import classify_transition
        from helper.preference_model import apply_evidence

        for seconds, kind in [(99, "confirmed_skip"), (100, "effective_listen"),
                              (159, "effective_listen"), (160, "substantial_listen"),
                              (179, "substantial_listen"), (180, "completed")]:
            event, weight, _ = classify_transition({"active_seconds": seconds, "duration": 200})
            self.assertEqual(kind, event)
            if event != "confirmed_skip":
                state, _ = apply_evidence({"skip_evidence": 1}, {}, {"kind": event, "value": weight}, 1000)
                self.assertEqual(0.5 if kind == "completed" else 1.0, state["skip_evidence"])

    def test_partial_discovery_is_not_a_replay_or_a_second_exposure(self):
        self.send("play", 0)
        self.send("scrobble", 110)
        self.send("stop", 120, 120)
        self.send("play", 24000)
        self.send("scrobble", 24110)
        self.send("stop", 24198, 198)
        user = self.repo.load_user_state("default")
        self.assertEqual(2, user["valid_outcomes"])
        self.assertEqual(1, user["discovery_valid"])
        self.assertFalse(user["discovery_outcomes"][0].get("replayed"))
