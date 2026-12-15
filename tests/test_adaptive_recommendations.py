"""Offline playback and ranking regressions. No Plex connection required."""
import unittest
from unittest.mock import patch

from helper.daily import rolling_preserve_ids
from helper.daily_mix_v2 import discovery_target, recommend_rotating_v2, select_daily_mix_v2
from helper.preference_model import apply_evidence, materialize_track_state
from helper.recommend import recommend
from tests.test_v120_daily_mix import DAY, NOW, track
from tests.test_v120_sonic_fallback import Engine


def mix(rows, size=100, **options):
    return select_daily_mix_v2(rows, {}, {}, {"size": size}, [], [], NOW, "fixed", **options)


class AdaptiveRecommendationTests(unittest.TestCase):
    def test_rolling_gaps_reserve_unheard_matches_even_with_discovery_carryover(self):
        # 38 discoveries already on the list used to leave only two places,
        # both of which could be occupied by tracks played once before.
        keep = [str(i) for i in range(1, 89)]
        rows = [track(i, count=0, last=0) for i in range(1, 35)]
        rows += [track(i, count=1) for i in range(35, 39)]
        rows += [track(i) for i in range(39, 150)]
        rows += [track(i + 200, count=0, last=0, artist=f"Artist {i}") for i in range(89, 109)]
        events = [{"id": str(i), "viewed_at": NOW - DAY} for i in range(89, 109)]
        user = {"discovery_valid": 100, "discovery_completed": 42, "discovery_early_skips": 20}
        result = mix(rows, preserve_ids=keep, play_events=events, user_state=user)
        self.assertEqual(keep, [r["id"] for r in result["items"][:88]])
        new = [r for r in result["items"][88:] if int(r["id"]) >= 289]
        self.assertEqual(5, len(new))
        self.assertEqual(5, result["stats"]["unheard_matched_added"])
        self.assertEqual(0, result["stats"]["discovery_overflow_added"])
        self.assertTrue(all("暂无播放记录" in r["reasons"] for r in new))

    def test_no_play_count_alone_does_not_make_a_song_unheard(self):
        rows = [track(i, count=None, last=0) for i in range(1, 9)]
        rows[0]["last_viewed_at"] = NOW - 60 * DAY
        rows[1].update(view_count=1, added_at=NOW - DAY)
        rows.append(dict(rows[6], id="70", view_count=1))
        events = [{"id": "3", "viewed_at": NOW - 70 * DAY}]
        state = {"4": {"last_positive_at": NOW - 50 * DAY},
                 "5": {"skip_evidence": 0.1}, "6": {"fatigue": 0.1}}
        result = mix(rows, size=8, play_events=events, behavior=state)
        self.assertEqual(8, len(result["items"]))
        self.assertEqual(["8"], [r["id"] for r in result["items"] if "暂无播放记录" in r["reasons"]])
        self.assertEqual(1, result["stats"]["unheard_added"])

    def test_matched_unheard_beats_already_played_recent_import(self):
        rows = [track(i) for i in range(1, 36)]
        rows += [dict(track(i, added=NOW - DAY), user_rating=10) for i in range(36, 46)]
        rows += [track(i + 50, count=0, last=0, artist=f"Artist {i}") for i in range(1, 11)]
        events = [{"id": str(i), "viewed_at": NOW - DAY} for i in range(1, 11)]
        result = mix(rows, size=20, play_events=events)
        self.assertGreaterEqual(result["stats"]["unheard_matched_added"], 5)

    def test_reserved_discovery_requires_evidence_and_honors_existing_limits(self):
        rows = [dict(track(i, count=0, last=0), genres=["pop"]) for i in range(1, 51)]
        rows += [dict(track(i), genres=["pop"]) for i in range(51, 101)]
        keep = [str(i) for i in range(1, 21)]
        result = mix(rows, size=50, preserve_ids=keep)
        self.assertEqual(0, result["stats"]["unheard_added"])
        self.assertEqual(0, result["stats"]["unheard_matched_added"])
        self.assertEqual(50, len(result["items"]))

    def test_many_early_skips_prevent_extra_discoveries_over_target(self):
        rows = [track(i, count=0, last=0) for i in range(1, 15)]
        rows += [track(i) for i in range(15, 75)]
        rows += [track(100 + i, artist=f"Artist {i}", count=0, last=0) for i in range(15, 36)]
        options = dict(preserve_ids=[str(i) for i in range(1, 15)],
                       play_events=[{"id": str(i), "viewed_at": NOW - DAY} for i in range(15, 36)])
        reluctant = mix(rows, size=50, **options,
                        user_state={"discovery_valid": 40, "discovery_early_skips": 35})
        self.assertEqual(0, reluctant["stats"]["unheard_added"])
        self.assertEqual(14, reluctant["stats"]["discovery_selected_count"])
        willing = mix(rows, size=50, **options)
        self.assertEqual(24, willing["stats"]["discovery_selected_count"])
        self.assertEqual(10, willing["stats"]["unheard_matched_added"])

    def test_cached_matched_genres_support_new_artists_and_respect_exclusions(self):
        rows = [track(i) for i in range(1, 100)]
        rows += [track(i, count=0, last=0) for i in range(100, 107)]
        for row in rows:
            if int(row["id"]) < 6 or int(row["id"]) >= 100:
                row["_qq_single"] = {"fields": {"genres": ["民谣"]}}
        rows[-1]["user_rating"] = 2
        result = select_daily_mix_v2(
            rows, {}, {"tracks": {"100": {"value": "avoid"}}}, {"size": 20},
            [{"created_at": NOW - DAY, "ids": ["101"]}], [], NOW, "offline",
            play_events=[{"id": str(i), "viewed_at": NOW - DAY} for i in range(1, 6)],
            behavior={"102": {"cooldown_until": NOW + DAY}},
        )
        unheard = [r for r in result["items"] if int(r["id"]) >= 100]
        self.assertEqual({"103", "104", "105"}, {r["id"] for r in unheard})
        self.assertEqual(3, result["stats"]["unheard_matched_added"])
        self.assertEqual(20, len(result["items"]))

    def test_single_gap_varies_between_batches_but_retries_are_deterministic(self):
        rows = [track(i) for i in range(1, 60)]
        rows += [track(60, count=0, last=0, artist="Artist 59")]
        keep = [str(i) for i in range(1, 50)]
        def last(seed):
            result = select_daily_mix_v2(
                rows, {}, {}, {"size": 50}, [], [], NOW, seed, preserve_ids=keep,
                play_events=[{"id": "59", "viewed_at": NOW - DAY}],
                behavior={"50": {"affinity": 0.9, "confidence": 1}},
            )
            return result["items"][-1]["id"]
        self.assertEqual({"50", "60"}, {last(str(i)) for i in range(16)})
        self.assertEqual(last("again"), last("again"))

    def test_same_catalog_different_discovery_outcomes(self):
        rows = [track(i, count=0, last=0) for i in range(1, 151)]
        rows.extend(track(i) for i in range(151, 301))
        for completed, skipped, expected in [(5, 55, 28), (0, 0, 36), (55, 5, 48)]:
            user = {"discovery_valid": completed + skipped, "discovery_early_skips": skipped,
                    "discovery_completed": completed}
            result = mix(rows, user_state=user)
            counts = result["stats"]["bucket_counts"]
            self.assertEqual(100, len(result["items"]))
            self.assertEqual(expected, counts["新鲜发现"] + counts["跨口味探索"])
            self.assertEqual(100 - expected, counts["普通熟歌"])

    def test_retention_spends_discovery_quota_and_sparse_library_can_fill(self):
        fresh = [track(i, count=0, last=0) for i in range(1, 121)]
        keep = [str(i) for i in range(1, 42)]
        rows = fresh + [track(i) for i in range(121, 241)]
        result = mix(rows, preserve_ids=keep)
        self.assertEqual(keep, [r["id"] for r in result["items"][:41]])
        self.assertEqual(41, result["stats"]["bucket_counts"]["新鲜发现"])
        self.assertEqual(0, result["stats"]["discovery_overflow_added"])
        sparse = mix(fresh)
        self.assertEqual(100, len(sparse["items"]))
        self.assertEqual(64, sparse["stats"]["discovery_overflow_added"])

    def test_cooled_unplayed_songs_do_not_bypass_recovery_limit(self):
        state, _ = apply_evidence({}, {}, {"kind": "confirmed_skip", "value": 0.45}, NOW - 22 * DAY)
        state = materialize_track_state(state, NOW)
        rows = [track(i, count=0, last=0) for i in range(1, 101)]
        rows.extend(track(i) for i in range(101, 201))
        result = mix(rows, behavior={str(i): state for i in range(1, 101)})
        self.assertEqual(2, sum(int(r["id"]) <= 100 for r in result["items"]))
        self.assertEqual(100, len(result["items"]))

    def test_discovery_replay_is_positive_but_not_another_exposure(self):
        event = {"kind": "completed", "track_id": "1", "discovery": True, "discovery_batch": "a"}
        state, user = apply_evidence({}, {}, event, NOW)
        state, user = apply_evidence(state, user, event, NOW + 30)
        self.assertFalse(user["discovery_outcomes"][0].get("replayed"))
        state, user = apply_evidence(state, user, event, NOW + DAY)
        self.assertEqual(1, user["discovery_valid"])
        self.assertTrue(user["discovery_outcomes"][0]["replayed"])
        self.assertGreater(state["positive_evidence"], 2)
        _, user = apply_evidence(state, user, dict(event, discovery_batch="b"), NOW + 2 * DAY)
        self.assertEqual(2, user["discovery_valid"])

    def test_replays_raise_target_within_existing_bounds(self):
        outcomes = [{"completed": i % 2 == 0, "early_skip": i % 2 != 0 and i < 20}
                    for i in range(60)]
        baseline = discovery_target({"discovery_outcomes": outcomes})
        boosted = discovery_target({"discovery_outcomes": [dict(r, replayed=r["completed"]) for r in outcomes]})
        self.assertGreater(boosted, baseline)
        self.assertLessEqual(boosted, 24)

    def test_unheard_neighbors_follow_ratings_and_repeated_listens(self):
        rows = [dict(track(i, count=0, last=0), genres=["folk" if i == 1 else "rock"])
                for i in range(1, 21)]
        seed = dict(track(21, last=NOW - DAY), genres=["folk"])
        for rating, learned in [(10, {}), (0, {"affinity": 0.9, "positive_evidence": 6})]:
            result = mix(rows + [dict(seed, user_rating=rating)], size=1,
                         behavior={"21": learned}, play_events=[{"id": "21", "viewed_at": NOW - DAY}])
            self.assertEqual("1", result["items"][0]["id"])

    def test_rating_is_not_a_listen_and_old_low_rating_blocks_selection(self):
        rows = [dict(track(1), user_rating=2), track(2)]
        self.assertEqual(["2"], [r["id"] for r in mix(rows)["items"]])
        keep = rolling_preserve_ids({"items": rows}, rows, [
            {"track_id": "2", "at": NOW, "kind": "high_rating"}], NOW - DAY)
        self.assertIn("2", keep)

    def test_history_timeout_still_honors_recent_plays(self):
        rows = [track(1, last=NOW - 3600), track(2, artist="Artist 1")]
        with patch("helper.daily_mix_v2.resolve_profile_playback_account", return_value=("1", {})), \
             patch("helper.daily_mix_v2.read_plex_history_cached", side_effect=TimeoutError):
            result = recommend_rotating_v2(Engine(None), recommend, rows, {}, {}, {"size": 10},
                                           [], [], NOW, "fallback")
        self.assertEqual(["2"], [r["id"] for r in result["items"]])
        self.assertGreater(result["stats"]["recent_seed_count"], 0)
        self.assertFalse(result["stats"]["plex_history_account_scoped"])

    def test_recent_taste_breaks_tie_between_equally_liked_artists(self):
        seeds = [dict(track(i, artist=name), user_rating=10) for i, name in [(1, "A"), (2, "B")]]
        unheard = [track(i, count=0, artist=name, last=0) for i, name in [(3, "A"), (4, "B")]]
        for recent, expected in [("1", "3"), ("2", "4")]:
            result = mix(seeds + unheard, size=1, play_events=[{"id": recent, "viewed_at": NOW - DAY}])
            self.assertEqual(expected, result["items"][0]["id"])

    def test_missing_rating_does_not_cancel_low_rating_and_explicit_block_wins(self):
        rows = [dict(track(1), user_rating=None), track(2), dict(track(3), user_rating=10)]
        low = {"hard_avoid": True, "rating_avoid": True}
        result = mix(rows, behavior={"1": low, "2": low, "3": {"hard_avoid": True}})
        self.assertEqual(["2"], [r["id"] for r in result["items"]])

    def _genre_scores(self, events=(), **kwargs):
        # Both genres used to hit the same ceiling despite a 5:1 preference.
        rows = [dict(track(i, count=6 if i <= 150 else 2), genres=["A" if i <= 150 else "B"])
                for i in range(1, 301)]
        candidates = [dict(track(i, count=0, last=0), genres=[genre])
                      for i, genre in [(301, "A"), (302, "B")]]
        base = mix(candidates, size=2)
        result = mix(rows + candidates, size=10, play_events=events, **kwargs)
        scores = {r["id"]: r["score"] for r in result["items"]}
        return {r["id"]: scores[r["id"]] - r["score"] for r in base["items"]}

    def test_dense_history_distinguishes_favorite_genre(self):
        scores = self._genre_scores()
        self.assertGreater(scores["301"], scores["302"] + 0.3)
        self.assertGreater(scores["302"], 0)

    def test_recent_genre_switch_can_outweigh_dense_history_then_fades(self):
        events = [{"id": str(i), "viewed_at": NOW - i} for i in range(151, 167)]
        recent = self._genre_scores(events)
        self.assertGreater(recent["302"], recent["301"] + 1)
        faded = self._genre_scores([dict(r, viewed_at=NOW - 35 * DAY) for r in events])
        self.assertGreater(faded["301"], faded["302"])

    def test_repeated_or_skipped_event_does_not_create_a_trend(self):
        event = {"id": "151", "viewed_at": NOW - 60}
        self.assertEqual(self._genre_scores([event]), self._genre_scores([event] * 80))
        self.assertEqual(self._genre_scores(), self._genre_scores([dict(event, kind="confirmed_skip")]))

    def test_recency_distinguishes_similar_songs_even_after_multiple_hits(self):
        rows = [track(i) for i in range(1, 9)]
        events = [{"id": str(i), "viewed_at": NOW - (DAY if i <= 3 else 20 * DAY)}
                  for i in range(1, 7)]
        def gap(new_id, old_id):
            neighbors = {str(i): [new_id if i <= 3 else old_id] for i in range(1, 7)}
            result = mix(rows, size=2, play_events=events, similar_ids=neighbors)
            scores = {r["id"]: r["score"] for r in result["items"]}
            return scores[new_id] - scores[old_id]
        self.assertGreater(min(gap("7", "8"), gap("8", "7")), 0.5)

    def test_equal_taste_prefers_more_artists_without_dropping_retained_tracks(self):
        rows = [track(i, artist=f"Singer {i // 2}", count=0, last=0) for i in range(20)]
        result = mix(rows, size=10, preserve_ids=["1"])
        self.assertEqual("1", result["items"][0]["id"])
        self.assertEqual(10, len({row["artist"] for row in result["items"]}))

    def test_ubiquitous_tag_does_not_flatten_other_preferences(self):
        rows = [dict(track(i, count=0, last=0), genres=["A" if i <= 8 else "B"])
                for i in range(1, 17)]
        rows.extend(dict(track(i, last=NOW - DAY), genres=["A"]) for i in range(17, 35))
        events = [{"id": str(i), "viewed_at": NOW - DAY} for i in range(17, 35)]
        first = mix(rows, size=10, play_events=events)
        second = mix([dict(row, styles=["common"]) for row in rows], size=10, play_events=events)
        self.assertEqual(first["items"], second["items"])

    def test_negative_and_invalid_events_cannot_act_as_recent_votes(self):
        events = [{"id": str(151+i), "viewed_at": NOW-1, "value": value}
                  for i, value in enumerate([-1, "invalid", float("nan")])]
        self.assertEqual(self._genre_scores(), self._genre_scores(events))

    def test_latest_run_of_songs_matters_even_in_a_single_session(self):
        # Same tracks, just reverse the order within a 48-minute session.
        hits = [str(i) for i in range(151, 157)] + [str(i) for i in range(1, 7)]
        def scores(order):
            return self._genre_scores([{"id": tid, "viewed_at": NOW - index * 240}
                                       for index, tid in enumerate(order)])
        latest = scores(hits)
        earlier = scores(reversed(hits))
        self.assertGreater(latest["302"], earlier["302"] + 0.25)

    def test_strong_new_trend_reduces_but_preserves_long_term_bonus(self):
        baseline = self._genre_scores()["301"]
        events = [{"id": str(i), "viewed_at": NOW - i} for i in range(151, 167)]
        one = self._genre_scores(events[:1])["301"]
        many = self._genre_scores(events)["301"]
        self.assertGreater(one, 0.8 * baseline)
        self.assertLess(many, 0.8 * baseline)
        self.assertGreater(many, baseline / 3)
