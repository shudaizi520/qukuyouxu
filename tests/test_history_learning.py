"""History receipts complement, but never invent, playback preference evidence."""
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET

from helper.behavior_store import BehaviorRepository, EVENT_MAX_AGE
from helper.store import Store
from helper.scoped_store import ScopedStore
from helper.daily import rolling_preserve_ids
from helper.daily_mix_v2 import save_v2_plan
from helper.daily_mix_v035 import read_plex_history_cached

NOW = 2_000_000_000.0


def receipt(tid="7", at=NOW - 60, key="4587", account="1"):
    return {"id": tid, "viewed_at": at, "account_id": account,
            "history_key": "/status/sessions/history/" + key, "device_id": "92"}


def evidence(at=NOW - 60, key="live", tid="7"):
    return {"event_key": key, "track_id": tid, "kind": "completed",
            "value": 1.0, "at": at, "player_id": "phone", "playback_id": key}


class HistoryLearningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Store(Path(self.temp.name))
        self.repo = BehaviorRepository(self.base)

    def tearDown(self):
        self.temp.cleanup()

    def sync(self, rows, profile="default", now=NOW):
        return self.repo.reconcile_history(profile, rows, "scope:11:1", now)

    def test_offline_receipt_is_neutral_original_time_and_idempotent(self):
        self.sync([receipt()])
        self.sync([receipt()])
        rows = self.repo.list_events("default", NOW)
        self.assertEqual(1, len(rows))
        self.assertEqual(("history_play", 0.0, NOW - 60),
                         (rows[0]["kind"], rows[0]["value"], rows[0]["at"]))
        self.assertIsNone(rows[0]["progress"])
        self.assertIsNone(rows[0]["duration"])
        self.assertEqual({}, self.repo.load_track_states("default"))
        self.assertEqual({}, self.repo.load_user_state("default"))

    def test_realtime_first_is_not_duplicated_or_rescored(self):
        self.repo.record_evidence("default", evidence(at=NOW - 59.4), NOW - 59.4)
        before = self.repo.load_track_state("default", "7")
        self.sync([receipt()])
        self.sync([receipt()])
        self.assertEqual(1, len(self.repo.list_events("default", NOW)))
        self.assertEqual(before, self.repo.load_track_state("default", "7"))

    def test_late_realtime_replaces_neutral_once_and_repeat_sync_does_not_restore_it(self):
        self.sync([receipt()])
        self.assertTrue(self.repo.record_evidence("default", evidence(at=NOW - 59.4), NOW))
        self.assertFalse(self.repo.record_evidence("default", evidence(at=NOW - 59.4), NOW))
        self.sync([receipt()])
        rows = self.repo.list_events("default", NOW)
        self.assertEqual(["completed"], [r["kind"] for r in rows])
        self.assertEqual(1, self.repo.load_user_state("default")["valid_outcomes"])
        self.assertEqual(1.0, self.repo.load_track_state("default", "7")["positive_evidence"])

    def test_repeat_plays_and_same_time_different_history_ids_are_not_collapsed(self):
        self.repo.record_evidence("default", evidence(), NOW - 60)
        self.sync([receipt(key="a"), receipt(key="b"), receipt(at=NOW - 10, key="c")])
        self.sync([receipt(key="a"), receipt(key="b"), receipt(at=NOW - 10, key="c")])
        self.assertEqual(3, len(self.repo.list_events("default", NOW)))

    def test_ambiguous_realtime_matches_are_not_guessed(self):
        self.repo.record_evidence("default", evidence(key="phone"), NOW - 60)
        self.repo.record_evidence("default", evidence(key="desktop"), NOW - 60)
        self.sync([receipt()])
        self.assertEqual(3, len(self.repo.list_events("default", NOW)))
        self.assertEqual(2, self.repo.load_user_state("default")["valid_outcomes"])

    def test_profiles_and_library_scopes_are_isolated(self):
        self.sync([receipt()])
        self.sync([receipt()], profile="friend")
        self.repo.reconcile_history("default", [receipt()], "other-machine:15:1", NOW)
        self.assertEqual(2, len(self.repo.list_events("default", NOW)))
        self.assertEqual(1, len(self.repo.list_events("friend", NOW)))

    def test_legacy_cached_receipt_gets_history_id_without_duplicate(self):
        legacy = receipt()
        legacy.pop("history_key")
        legacy.pop("device_id")
        self.sync([legacy])
        self.sync([receipt()])
        self.sync([legacy, receipt()])
        self.assertEqual(1, len(self.repo.list_events("default", NOW)))

    def test_neutral_from_different_library_does_not_replace_live_outcome(self):
        r = dict(receipt(), library_id="15", machine="server")
        self.sync([r])
        e = dict(evidence(), library_id="11", machine="server")
        self.repo.record_evidence("default", e, NOW)
        self.assertEqual(2, len(self.repo.list_events("default", NOW)))

    def test_large_sync_keeps_event_limit(self):
        self.repo._event_limit = 3
        self.sync([receipt(tid=str(i), at=NOW-i, key=str(i)) for i in range(1, 8)])
        self.assertEqual(3, len(self.repo.list_events("default", NOW)))

    def test_legacy_live_link_remains_idempotent_after_history_cache_enrichment(self):
        self.repo.record_evidence("default", evidence(), NOW - 60)
        legacy = receipt()
        legacy.pop("history_key")
        self.sync([legacy])
        self.sync([receipt()])
        self.sync([legacy, receipt()])
        self.assertEqual(1, len(self.repo.list_events("default", NOW)))
        self.assertEqual(1.0, self.repo.load_track_state("default", "7")["positive_evidence"])

    def test_real_outcome_is_not_replaced_by_history_and_ambiguous_late_matches_stay_neutral(self):
        self.sync([receipt(key="a"), receipt(key="b")])
        self.repo.record_evidence("default", evidence(), NOW)
        self.assertEqual(3, len(self.repo.list_events("default", NOW)))
        self.assertEqual(1, self.repo.load_user_state("default")["valid_outcomes"])

    def test_live_explicit_dislike_does_not_count_as_playback_match(self):
        self.repo.record_evidence("default", dict(evidence(), kind="explicit_avoid"), NOW)
        self.sync([receipt()])
        self.assertEqual(2, len(self.repo.list_events("default", NOW)))
        self.assertTrue(self.repo.load_track_state("default", "7")["hard_avoid"])

    def test_neutral_receipt_does_not_erase_existing_aggregate_during_rebuild(self):
        self.repo.save_track_state("default", "7", {"positive_evidence": 2.5, "updated_at": NOW-100})
        self.sync([receipt()])
        self.repo.rebuild_aggregates("default", NOW)
        self.assertEqual(2.5, self.repo.load_track_state("default", "7")["positive_evidence"])

    def test_partial_failure_rolls_back_receipts_and_links(self):
        self.repo.record_evidence("default", evidence(), NOW-60)
        with self.assertRaises(AttributeError):
            self.sync([receipt(), None])
        self.assertEqual(1, len(self.repo.list_events("default", NOW)))
        self.assertNotIn("history_receipt", self.repo.list_events("default", NOW)[0])

    def test_history_reader_preserves_distinct_occurrences_and_upgrades_old_cache(self):
        from types import SimpleNamespace
        store = ScopedStore(self.base, "default")
        store.set("plex_history_cache", {"scope": "scope:11:1", "verification_version": 2,
            "updated_at": NOW-86400, "events": [{"id": "7", "viewed_at": NOW-60, "account_id": "1"}]})
        class Plex:
            def _xml(self, path, params=None):
                return ET.fromstring(f'<MediaContainer totalSize="2">'
                    f'<Track ratingKey="7" viewedAt="{int(NOW-60)}" accountID="1" '
                    f'historyKey="/status/sessions/history/a" deviceID="92" />'
                    f'<Track ratingKey="7" viewedAt="{int(NOW-60)}" accountID="1" '
                    f'historyKey="/status/sessions/history/b" deviceID="93" /></MediaContainer>')
        rows, state, mode = read_plex_history_cached(
            SimpleNamespace(store=store, daily_scope=lambda: "scope"), Plex(), "11", NOW, "1")
        self.assertEqual(2, len(rows))
        self.assertEqual({"92", "93"}, {r["device_id"] for r in rows})
        self.assertEqual("incremental", mode)

    def test_invalid_future_and_expired_receipts_are_not_imported(self):
        self.sync([receipt(tid="bad"), receipt(at=NOW + 1),
                   receipt(at=NOW - EVENT_MAX_AGE - 1), receipt(at=float("nan"))])
        self.assertEqual([], self.repo.list_events("default", NOW))

    def test_rebuild_does_not_turn_neutral_receipt_into_a_learned_preference(self):
        self.sync([receipt()])
        self.repo.rebuild_aggregates("default", NOW)
        self.assertEqual({}, self.repo.load_track_states("default"))
        self.assertEqual({}, self.repo.load_user_state("default"))

    def test_old_receipt_does_not_remove_unplayed_new_daily_member(self):
        self.sync([receipt(at=NOW - 3600)])
        kept = rolling_preserve_ids({"items": [{"id": "7"}]}, [],
                                   self.repo.list_events("default", NOW), NOW - 300, [])
        self.assertEqual(["7"], kept)

    def test_existing_sync_saves_receipts_only_when_learning_enabled_and_identity_verified(self):
        store = ScopedStore(self.base, "default")
        class Engine:
            def daily_scope(self):
                return "scope"
        engine = Engine()
        engine.store = store
        store.set("settings", {"section": "11"})
        def values(account="1"):
            return {"daily_plan": {"stats": {"plex_history_account_scoped": True},
                    "_v2_state": {"generation": 1, "similarity_cache": {}, "diagnostics": {"created_at": NOW},
                    "history_cache": {"verification_version": 2, "scope": "scope:11:1",
                        "section": "11", "account_id": account, "events": [receipt()]}}}}
        store.set("product_settings", {"behavior_enabled": False})
        save_v2_plan(engine, values())
        self.assertEqual([], self.repo.list_events("default", NOW))
        store.set("product_settings", {"behavior_enabled": True})
        save_v2_plan(engine, values(account="other"))
        self.assertEqual([], self.repo.list_events("default", NOW))
        save_v2_plan(engine, values())
        self.assertEqual(["history_play"], [r["kind"] for r in self.repo.list_events("default", NOW)])


if __name__ == "__main__":
    unittest.main()
