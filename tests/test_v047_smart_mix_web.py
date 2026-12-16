import sys
import tempfile
import types
import fastapi
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
if "fastapi" not in sys.modules:
    fastapi = types.ModuleType("fastapi")
    fastapi.Request = object
    sys.modules["fastapi"] = fastapi
NOW = 1_800_000_000


def tracks():
    return [
        {
            "id": str(index), "title": f"Song {index}", "artist": f"Artist {index}",
            "album": f"Album {index}", "duration": 180, "available": True,
            "view_count": index, "last_viewed_at": NOW - index * 86400,
            "added_at": NOW - index * 86400, "user_rating": 8, "genres": ["流行"],
            "guid": f"guid:{index}", "paths": [f"/{index}.flac"],
        }
        for index in range(1, 21)
    ]


class FakePlex:
    def __init__(self, foreign_title=None):
        self.rows = tracks()
        self.states = {}
        self.created = 0
        self.foreign_title = foreign_title

    def identity(self):
        return {"machine": "machine-a", "server": "Main"}

    def tracks(self, section):
        return [dict(row) for row in self.rows]

    def playlists(self):
        rows = [
            {"ratingKey": key, "title": state["title"], "summary": state.get("summary", "")}
            for key, state in self.states.items()
        ]
        if self.foreign_title:
            rows.append({"ratingKey": "999", "title": self.foreign_title})
        return rows

    def create(self, title, ids, marker, description=None):
        self.created += 1
        pid = str(100 + self.created)
        self.states[pid] = {
            "id": pid, "title": title, "summary": marker + "\n" + (description or ""),
            "items": [{"id": str(value), "item_id": str(i + 1)} for i, value in enumerate(ids)],
        }
        return self.playlist_state(pid)

    def playlist_state(self, pid):
        state = self.states[str(pid)]
        return {**state, "items": [dict(row) for row in state["items"]]}

    def read_playlist_until(self, pid, predicate, attempts=8, delay=0.25):
        state = self.playlist_state(pid)
        if not predicate(state):
            raise AssertionError("Plex did not confirm the expected state")
        return state

    def delete_playlist(self, pid):
        del self.states[str(pid)]

    def append(self, pid, ids):
        state = self.states[str(pid)]
        next_item = max([int(row["item_id"]) for row in state["items"]] or [0]) + 1
        state["items"].extend(
            {"id": str(value), "item_id": str(next_item + index)}
            for index, value in enumerate(ids)
        )

    def remove_items(self, pid, item_ids):
        removed = set(map(str, item_ids))
        state = self.states[str(pid)]
        state["items"] = [row for row in state["items"] if row["item_id"] not in removed]


class SmartMixLifecycleV047Tests(unittest.TestCase):
    def setUp(self):
        from helper.engine import Engine
        from helper.store import Store

        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name))
        cfg = self.store.get("settings")
        cfg.update(plex_url="http://plex:32400", plex_token="owner-secret", section="15", account_label="owner")
        self.store.set("settings", cfg)
        self.plex = FakePlex()
        self.engine = Engine(self.store, plex_factory=lambda _cfg: self.plex)

    def tearDown(self):
        self.temp.cleanup()

    def test_preview_is_read_only_then_publish_creates_owned_playlist_and_snapshot(self):
        from helper.smart_mix_web import preview_smart_mix, publish_smart_mix

        plan = preview_smart_mix(self.engine, "recent_additions", {"size": 10}, now=NOW)
        self.assertEqual(0, self.plex.created)
        self.assertEqual(10, len(plan["items"]))

        result = publish_smart_mix(self.engine, plan["id"], now=NOW + 1)
        self.assertEqual(1, self.plex.created)
        self.assertEqual(10, result["written"])
        managed = self.store.get("smart_mix_managed")
        self.assertIn("recent_additions", managed)
        self.assertEqual("applied", self.store.get("snapshots")[-1]["status"])

    def test_new_song_in_plex_is_not_dropped_by_yesterdays_catalog(self):
        from helper.smart_mix_web import preview_smart_mix, publish_smart_mix

        self.store.set("catalog", self.plex.rows[1:])
        plan = preview_smart_mix(self.engine, "recent_additions", {"size": 10}, now=NOW)
        expected = {row["id"] for row in plan["items"]}
        self.assertIn("1", expected)
        result = publish_smart_mix(self.engine, plan["id"], now=NOW + 1)
        actual = self.plex.playlist_state(result["playlist_id"])["items"]
        self.assertEqual(expected, {row["id"] for row in actual})
        self.assertEqual(len(expected), result["written"])

    def test_new_song_disappearing_after_preview_blocks_the_entire_write(self):
        from helper.engine import SafetyError
        from helper.smart_mix_web import preview_smart_mix, publish_smart_mix

        plan = preview_smart_mix(self.engine, "recent_additions", {"size": 10}, now=NOW)
        self.plex.rows.pop(0)
        with self.assertRaises(SafetyError):
            publish_smart_mix(self.engine, plan["id"], now=NOW + 1)
        self.assertEqual(0, self.plex.created)

    def test_next_smart_publish_restores_app_removed_song_despite_legacy_exclusion(self):
        from helper.playlist_hub import edit_playlist_track
        from helper.smart_mix_web import preview_smart_mix, publish_smart_mix

        kind = "recent_additions"
        plan = preview_smart_mix(self.engine, kind, {"size": 10}, now=NOW)
        result = publish_smart_mix(self.engine, plan["id"], now=NOW + 1)
        playlist_id = result["playlist_id"]
        desired = [row["id"] for row in plan["items"]]
        removed = desired[0]
        self.store.set("catalog", self.plex.tracks("15"))
        edit_playlist_track(self.engine, "smart", kind, removed, "remove")
        self.assertNotIn(removed, [row["id"] for row in self.plex.playlist_state(playlist_id)["items"]])
        self.store.set("playlist_manual_edits", {"smart:" + kind: {"exclude": [removed]}})
        second = preview_smart_mix(self.engine, kind, {"size": 10}, now=NOW + 86400)
        published = publish_smart_mix(self.engine, second["id"], now=NOW + 86401)

        self.assertEqual(playlist_id, published["playlist_id"])
        self.assertEqual(set(desired), {row["id"] for row in self.plex.playlist_state(playlist_id)["items"]})
        self.assertEqual(1, self.plex.created)

    def test_preview_uses_verified_single_evidence_before_selecting(self):
        from helper.library_engine import LibraryEngine
        from helper.metadata import identity_fingerprint, prepare_catalog
        from helper.single import SINGLE_POLICY, match_fingerprint
        from helper.smart_mix_web import preview_smart_mix

        original = self.plex.rows[0]
        corrected_title = "已纠正的儿歌标题"
        self.store.set("metadata_overrides", {
            "1": {"fingerprint": identity_fingerprint(original), "title": corrected_title},
        })
        effective = prepare_catalog(
            [original], self.store.get("metadata_overrides"),
        )[0][0]
        engine = LibraryEngine(self.store, plex_factory=lambda _cfg: self.plex)
        scope = engine._single_scope("machine-a")
        self.store.set("single_result:" + scope + ":1", {
            "id": "1", "status": "matched", "policy": SINGLE_POLICY,
            "fingerprint": match_fingerprint(effective), "checked_at": NOW,
            "detail": {"genre_values": ["儿童音乐"]},
            "fields": {"genres": ["儿童音乐"], "languages": []},
        })

        plan = preview_smart_mix(engine, "recent_additions", {"size": 10}, now=NOW)

        self.assertNotIn("1", [row["id"] for row in plan["items"]])
        self.assertEqual(1, plan["stats"]["childrens_excluded_count"])

    def test_publish_rejects_preview_when_verified_single_evidence_changes(self):
        from helper.engine import SafetyError
        from helper.smart_mix_web import preview_smart_mix, publish_smart_mix

        plan = preview_smart_mix(self.engine, "recent_additions", {"size": 10}, now=NOW)
        self.store.set("single_revision", int(self.store.get("single_revision", 0)) + 1)

        with self.assertRaisesRegex(SafetyError, "单曲资料"):
            publish_smart_mix(self.engine, plan["id"], now=NOW + 1)

    def test_publish_rejects_preview_when_helper_metadata_corrections_change(self):
        from helper.engine import SafetyError
        from helper.metadata import identity_fingerprint
        from helper.smart_mix_web import preview_smart_mix, publish_smart_mix

        plan = preview_smart_mix(self.engine, "recent_additions", {"size": 10}, now=NOW)
        original = self.plex.rows[0]
        self.store.set("metadata_overrides", {
            "1": {"fingerprint": identity_fingerprint(original), "album": "宝宝巴士儿歌大全"},
        })

        with self.assertRaisesRegex(SafetyError, "元数据"):
            publish_smart_mix(self.engine, plan["id"], now=NOW + 1)

    def test_same_title_foreign_playlist_blocks_preview_and_publish(self):
        from helper.engine import SafetyError
        from helper.smart_mix_web import preview_smart_mix, publish_smart_mix

        self.plex.foreign_title = "最近新增"
        plan = preview_smart_mix(self.engine, "recent_additions", {"size": 10}, now=NOW)
        self.assertTrue(plan["blocked"])
        with self.assertRaises(SafetyError):
            publish_smart_mix(self.engine, plan["id"], now=NOW + 1)
        self.assertEqual(0, self.plex.created)

    def test_next_update_restores_a_manually_changed_owned_playlist(self):
        from helper.smart_mix_web import preview_smart_mix, publish_smart_mix

        plan = preview_smart_mix(self.engine, "recent_additions", {"size": 10}, now=NOW)
        publish_smart_mix(self.engine, plan["id"], now=NOW + 1)
        pid = self.store.get("smart_mix_managed")["recent_additions"]["id"]
        self.plex.states[pid]["items"].append({"id": "999", "item_id": "999"})

        next_plan = preview_smart_mix(self.engine, "recent_additions", {"size": 10}, now=NOW + 2)
        self.assertEqual([], next_plan["blocked"])
        publish_smart_mix(self.engine, next_plan["id"], now=NOW + 3)
        self.assertNotIn("999", {row["id"] for row in self.plex.states[pid]["items"]})

    def test_new_smart_mix_can_be_rolled_back_without_touching_other_playlists(self):
        from helper.smart_mix_web import preview_smart_mix, publish_smart_mix

        plan = preview_smart_mix(self.engine, "recent_additions", {"size": 10}, now=NOW)
        publish_smart_mix(self.engine, plan["id"], now=NOW + 1)
        snapshot_id = self.store.get("smart_mix_managed")["recent_additions"]["snapshot_id"]
        result = self.engine.restore(snapshot_id)
        self.assertIn("恢复", result["message"])
        self.assertEqual({}, self.store.get("smart_mix_managed"))
        self.assertEqual({}, self.plex.states)

    def test_weekly_reads_only_cache_scoped_to_the_verified_account(self):
        from helper.smart_mix_web import _history_events

        self.store.set("product_settings", {"behavior_enabled": True, "behavior_account_id": "10"})
        self.store.set("plex_history_cache", {
            "scope": self.engine.daily_scope() + ":15:1",
            "verification_version": 2,
            "account_id": "1",
            "profile_account_id": "10",
            "profile_username": "owner",
            "events": [{"id": "1", "viewed_at": NOW - 10, "account_id": "1"},
                       {"id": "2", "viewed_at": NOW - 10, "account_id": "2"}],
        })
        self.assertEqual(["1"], [row["id"] for row in _history_events(self.engine)])
        self.store.set("product_settings", {"behavior_enabled": False, "behavior_account_id": "10"})
        self.assertEqual([], _history_events(self.engine))
        self.store.set("product_settings", {"behavior_enabled": True, "behavior_account_id": "11"})
        self.assertEqual([], _history_events(self.engine))

    def test_capsule_rotates_only_after_publication_and_a_new_week(self):
        from helper.smart_mix_web import preview_smart_mix, public_plan, publish_smart_mix

        for row in self.plex.rows:
            row.update(view_count=2, last_viewed_at=NOW-300*86400)

        def preview(at):
            return preview_smart_mix(self.engine, "time_capsule", {"size": 10}, now=at)

        first = preview(NOW)
        self.assertNotIn("rotation", public_plan(first))
        publish_smart_mix(self.engine, first["id"], now=NOW+1)
        ids = {row["id"] for row in first["items"]}
        self.assertEqual(ids, {row["id"] for row in preview(NOW+86400)["items"]})
        week = NOW + 7*86400
        second = preview(week)
        self.assertFalse(ids & {row["id"] for row in second["items"]})
        self.assertEqual(second["items"], preview(week)["items"])

    def test_no_recent_plays_keeps_last_weekly_playlist_without_backfilling(self):
        from helper.smart_mix_web import preview_smart_mix, publish_smart_mix, run_smart_mix_auto

        plan = preview_smart_mix(self.engine, "weekly", {"size": 10}, now=NOW)
        published = publish_smart_mix(self.engine, plan["id"], now=NOW+1)
        state = self.plex.playlist_state(published["playlist_id"])
        self.store.set("smart_mix_settings", {"auto_enabled": True})
        result = run_smart_mix_auto(self.engine, NOW+40*86400, due_kinds=["weekly"])
        self.assertEqual("unchanged", result["items"]["weekly"]["status"])
        self.assertEqual(state, self.plex.playlist_state(published["playlist_id"]))


class SmartMixCrossLibraryTests(unittest.TestCase):
    def setUp(self):
        from helper.engine import Engine
        from helper.profiles import ProfileRegistry
        from helper.scoped_store import ScopedStore
        from helper.store import Store

        self.temp = tempfile.TemporaryDirectory()
        self.base = Store(Path(self.temp.name))
        self.registry = ProfileRegistry(self.base)
        self.registry.update(
            "default", name="owner", kind="owner",
            account={"id": "10", "username": "owner"},
            server={"machine": "machine-a", "url": "http://plex:32400"},
            library={"id": "11", "name": "音乐"}, token="owner-secret",
        )
        second = self.registry.create_for_library(
            "default", {"id": "15", "name": "经典音乐"}
        )
        self.plex = FakePlex()
        # Keep ten recent tracks and ten old tracks for the two distinct mixes.
        for row in self.plex.rows[10:]:
            row["last_viewed_at"] = NOW - 220 * 86400
        self.first = Engine(
            ScopedStore(self.base, "default", registry=self.registry),
            plex_factory=lambda _cfg: self.plex,
        )
        self.second = Engine(
            ScopedStore(self.base, second["id"], registry=self.registry),
            plex_factory=lambda _cfg: self.plex,
        )
        for engine, section in ((self.first, "11"), (self.second, "15")):
            settings = engine.store.get("settings", {}) or {}
            settings.update(
                plex_url="http://plex:32400", plex_token="owner-secret",
                section=section, account_label="owner",
            )
            engine.store.set("settings", settings)

    def tearDown(self):
        self.temp.cleanup()

    def test_live_plays_and_exclusions_are_profile_local_and_respect_learning_switch(self):
        from helper.behavior_store import BehaviorRepository
        from helper.smart_mix_web import preview_smart_mix

        repo = BehaviorRepository(self.base)
        for engine, tid in ((self.first, "11"), (self.second, "12")):
            repo.append_event(engine.store.profile_id, {
                "event_key": "play", "track_id": tid, "kind": "completed",
                "at": NOW-5, "progress": .96, "value": 1,
            })
        repo.save_track_state(self.first.store.profile_id, "1", {"hard_avoid": True})
        repo.append_event(self.first.store.profile_id, {
            "event_key": "wrong-section", "track_id": "13", "kind": "completed",
            "at": NOW-10, "progress": 1, "library_id": "15",
        })

        def selected(engine, kind):
            plan = preview_smart_mix(engine, kind, {"size": 50}, now=NOW)
            return {row["id"] for row in plan["items"]}

        recent = {str(i) for i in range(1, 11)}
        self.assertEqual(recent - {"1"} | {"11"}, selected(self.first, "weekly"))
        self.assertEqual(recent | {"12"}, selected(self.second, "weekly"))
        self.assertNotIn("11", selected(self.first, "time_capsule"))
        self.assertIn("11", selected(self.second, "time_capsule"))
        self.first.store.set("product_settings", {"behavior_enabled": False})
        self.assertEqual(recent, selected(self.first, "weekly"))
        self.assertIn("11", selected(self.first, "time_capsule"))
        self.assertEqual(2, len(repo.list_events(self.first.store.profile_id, NOW)))

    def test_same_account_other_library_can_publish_its_own_weekly_playlist(self):
        from helper.smart_mix_web import preview_smart_mix, publish_smart_mix

        first_plan = preview_smart_mix(self.first, "weekly", {"size": 10}, now=NOW)
        self.assertTrue(first_plan["items"])
        publish_smart_mix(self.first, first_plan["id"], now=NOW + 1)
        first_id = self.first.store.get("smart_mix_managed")["weekly"]["id"]
        first_state = self.plex.playlist_state(first_id)

        second_plan = preview_smart_mix(self.second, "weekly", {"size": 10}, now=NOW + 2)
        self.assertTrue(second_plan["items"])
        self.assertEqual([], second_plan["blocked"])
        publish_smart_mix(self.second, second_plan["id"], now=NOW + 3)

        second_id = self.second.store.get("smart_mix_managed")["weekly"]["id"]
        self.assertNotEqual(first_id, second_id)
        self.assertEqual(first_state, self.plex.playlist_state(first_id))
        self.assertEqual("每周常听", self.plex.playlist_state(second_id)["title"])

    def test_other_library_owned_time_capsule_does_not_block_new_profile(self):
        from helper.smart_mix_web import preview_smart_mix, publish_smart_mix

        first = preview_smart_mix(self.first, "time_capsule", {"size": 10}, now=NOW)
        self.assertTrue(first["items"])
        publish_smart_mix(self.first, first["id"], now=NOW + 1)

        second = preview_smart_mix(self.second, "time_capsule", {"size": 10}, now=NOW + 2)
        self.assertEqual([], second["blocked"])
        publish_smart_mix(self.second, second["id"], now=NOW + 3)
        ids = [
            engine.store.get("smart_mix_managed")["time_capsule"]["id"]
            for engine in (self.first, self.second)
        ]
        self.assertNotEqual(ids[0], ids[1])

    def test_manual_same_title_still_blocks_when_other_library_has_owned_mix(self):
        from helper.smart_mix_web import preview_smart_mix, publish_smart_mix

        first = preview_smart_mix(self.first, "weekly", {"size": 10}, now=NOW)
        publish_smart_mix(self.first, first["id"], now=NOW + 1)
        self.plex.foreign_title = "每周常听"

        second = preview_smart_mix(self.second, "weekly", {"size": 10}, now=NOW + 2)
        self.assertTrue(any("同名" in reason for reason in second["blocked"]))
        self.assertEqual(1, self.plex.created)

    def test_manual_same_title_appearing_after_preview_still_blocks_publish(self):
        from helper.engine import SafetyError
        from helper.smart_mix_web import preview_smart_mix, publish_smart_mix

        first = preview_smart_mix(self.first, "weekly", {"size": 10}, now=NOW)
        publish_smart_mix(self.first, first["id"], now=NOW + 1)
        second = preview_smart_mix(self.second, "weekly", {"size": 10}, now=NOW + 2)
        self.assertEqual([], second["blocked"])
        self.plex.foreign_title = "每周常听"

        with self.assertRaisesRegex(SafetyError, "同名"):
            publish_smart_mix(self.second, second["id"], now=NOW + 3)
        self.assertEqual(1, self.plex.created)

    def test_removed_mix_can_be_restored_while_other_library_keeps_its_mix(self):
        from helper.smart_mix_web import (
            preview_smart_mix, publish_smart_mix, remove_smart_mix,
            restore_removed_smart_mix,
        )

        for engine, at in ((self.first, NOW), (self.second, NOW + 2)):
            plan = preview_smart_mix(engine, "weekly", {"size": 10}, now=at)
            publish_smart_mix(engine, plan["id"], now=at + 1)
        second_id = self.second.store.get("smart_mix_managed")["weekly"]["id"]
        second_state = self.plex.playlist_state(second_id)
        removed = remove_smart_mix(self.first, "weekly", "每周常听", now=NOW + 4)

        restored = restore_removed_smart_mix(self.first, removed["snapshot_id"])

        self.assertNotEqual(second_id, restored["playlist_id"])
        self.assertEqual(second_state, self.plex.playlist_state(second_id))

    def test_changed_sibling_mix_is_not_treated_as_verified_ownership(self):
        from helper.smart_mix_web import preview_smart_mix, publish_smart_mix

        first = preview_smart_mix(self.first, "weekly", {"size": 10}, now=NOW)
        publish_smart_mix(self.first, first["id"], now=NOW + 1)
        first_id = self.first.store.get("smart_mix_managed")["weekly"]["id"]
        self.plex.states[first_id]["items"].append({"id": "20", "item_id": "999"})

        second = preview_smart_mix(self.second, "weekly", {"size": 10}, now=NOW + 2)

        self.assertTrue(any("同名" in reason for reason in second["blocked"]))
        self.assertEqual(1, self.plex.created)

    def test_sibling_modified_after_preview_blocks_publication(self):
        from helper.engine import SafetyError
        from helper.smart_mix_web import preview_smart_mix, publish_smart_mix

        first = preview_smart_mix(self.first, "weekly", {"size": 10}, now=NOW)
        publish_smart_mix(self.first, first["id"], now=NOW + 1)
        second = preview_smart_mix(self.second, "weekly", {"size": 10}, now=NOW + 2)
        self.assertEqual([], second["blocked"])
        first_id = self.first.store.get("smart_mix_managed")["weekly"]["id"]
        self.plex.states[first_id]["items"].append({"id": "20", "item_id": "999"})

        with self.assertRaisesRegex(SafetyError, "同名"):
            publish_smart_mix(self.second, second["id"], now=NOW + 3)
        self.assertEqual(1, self.plex.created)

    def test_manual_same_title_still_blocks_cross_library_restore(self):
        from helper.engine import SafetyError
        from helper.smart_mix_web import (
            preview_smart_mix, publish_smart_mix, remove_smart_mix,
            restore_removed_smart_mix,
        )

        for engine, at in ((self.first, NOW), (self.second, NOW + 2)):
            plan = preview_smart_mix(engine, "weekly", {"size": 10}, now=at)
            publish_smart_mix(engine, plan["id"], now=at + 1)
        removed = remove_smart_mix(self.first, "weekly", "每周常听", now=NOW + 4)
        self.plex.foreign_title = "每周常听"

        with self.assertRaisesRegex(SafetyError, "同名"):
            restore_removed_smart_mix(self.first, removed["snapshot_id"])
        self.assertEqual(2, self.plex.created)


if __name__ == "__main__":
    unittest.main()
