"""Regression coverage for unplayed retention and the shared favorite quota."""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helper.daily_mix_v2 import select_daily_mix_v2
from tests.test_v120_daily_mix import DAY, NOW, track


class DailyFavoriteQuotaTests(unittest.TestCase):
    def select(self, rows=None, **overrides):
        values = dict(tracks=rows or [track(i) for i in range(1, 61)], features={},
                      feedback={}, settings={'size': 10, 'favorite_percent': 20},
                      history=[], seed_ids=[], now=NOW, seed='favorite-quota')
        values.update(overrides)
        return select_daily_mix_v2(**values)

    def test_rating_feedback_and_seed_favorites_share_one_count_and_cap(self):
        rows = [track(i) for i in range(1, 81)]
        for row in rows[:20]:
            row['user_rating'] = 8 if int(row['id']) % 2 else 10
        favorites = {str(i) for i in range(1, 41)}
        result = self.select(rows, seed_ids=[str(i) for i in range(11, 31)],
                             feedback={'tracks': {str(i): {'value': 'like'} for i in range(21, 41)}})
        selected = {row['id'] for row in result['items']}
        self.assertEqual(10, len(selected))
        self.assertEqual(2, len(selected & favorites))
        self.assertEqual(2, result['stats']['favorite_selected_count'])
        self.assertEqual(2, result['stats']['favorite_limit'])
        self.assertEqual(40, result['stats']['favorite_candidate_count'])
        self.assertEqual(20, result['stats']['favorite_playlist_seed_count'])

    def test_zero_and_full_percent_are_effective(self):
        rows = [track(i) for i in range(1, 81)]
        for row in rows[:40]:
            row['user_rating'] = 10
        for percent, expected in [(0, 0), (20, 2), (100, 10)]:
            with self.subTest(percent=percent):
                result = self.select(rows, settings={'size': 10, 'favorite_percent': percent})
                self.assertEqual(expected, result['stats']['favorite_selected_count'])
                self.assertEqual(10, len(result['items']))

    def test_quota_rounds_down_for_small_lists(self):
        result = self.select(seed_ids=[str(i) for i in range(1, 31)],
                             settings={'size': 7, 'favorite_percent': 20})
        self.assertEqual(1, result['stats']['favorite_selected_count'])
        self.assertEqual(1, result['stats']['favorite_limit'])

    def test_favorite_quota_is_not_relaxed_to_fill_a_short_list(self):
        rows = [dict(track(i), user_rating=10) for i in range(1, 41)]
        result = self.select(rows)
        self.assertEqual(2, len(result['items']))
        self.assertEqual(2, result['stats']['favorite_selected_count'])
        self.assertTrue(result['warnings'])

    def test_unplayed_favorites_above_cap_survive_but_no_more_are_added(self):
        rows = [dict(track(i), user_rating=10 if i <= 30 else 0) for i in range(1, 71)]
        keep = ['5', '2', '9', '1']
        result = self.select(rows, preserve_ids=keep)
        self.assertEqual(keep, [row['id'] for row in result['items'][:4]])
        self.assertEqual(4, result['stats']['favorite_selected_count'])
        self.assertEqual(4, result['stats']['favorite_retained_count'])
        self.assertEqual(set(keep), {row['id'] for row in result['items'] if int(row['id']) <= 30})
        self.assertEqual(10, len(result['items']))

    def test_retained_favorites_use_up_the_new_favorite_allowance(self):
        result = self.select(seed_ids=[str(i) for i in range(1, 31)], preserve_ids=['1'])
        self.assertEqual(2, result['stats']['favorite_selected_count'])
        self.assertEqual(1, result['stats']['favorite_retained_count'])

    def test_hard_exclusions_override_retention(self):
        result = self.select(seed_ids=['1', '2'], preserve_ids=['1', '2', '3'],
                             feedback={'tracks': {'1': {'value': 'avoid'}}},
                             behavior={'2': {'cooldown_until': NOW + DAY}})
        selected = [row['id'] for row in result['items']]
        self.assertNotIn('1', selected)
        self.assertNotIn('2', selected)
        self.assertIn('3', selected)

    def test_retained_tracks_do_not_overfill_the_requested_size(self):
        result = self.select(preserve_ids=[str(i) for i in range(1, 21)])
        self.assertEqual(10, len(result['items']))
        self.assertEqual(10, result['stats']['rolling_retained'])

    def test_selection_does_not_mutate_its_inputs(self):
        rows = [dict(track(i), user_rating=10 if i < 20 else 0) for i in range(1, 61)]
        before = copy.deepcopy(rows)
        first = self.select(rows)
        self.assertEqual(first, self.select(rows))
        self.assertEqual(before, rows)


class DailyRetentionTests(unittest.TestCase):
    def test_real_preview_keeps_unplayed_members_despite_many_previous_batches(self):
        from helper.library_engine import LibraryEngine
        from helper.store import Store
        from tests.test_daily_fixed_playlist import _DailyPlex, _recommendation

        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root))
            store.set('settings', dict(store.get('settings'), plex_url='http://plex',
                                       plex_token='test-token', section='11'))
            store.set('daily_history', [{'ids': ['4', '5'], 'created_at': NOW - i * DAY}
                                        for i in range(30, 0, -1)])
            plex = _DailyPlex(existing=True)
            engine = LibraryEngine(store, plex_factory=lambda _: plex)
            with patch('helper.daily.recommend_rotating', side_effect=_recommendation) as select:
                plan = engine.preview_daily(now=NOW)
            self.assertEqual(['4', '5'], select.call_args.kwargs['preserve_ids'])
            self.assertEqual(0, plan['rolling']['consumed'])
            self.assertEqual(0, plex.create_calls)


class DailyFavoriteProjectionTests(unittest.TestCase):
    def setUp(self):
        from helper.store import Store
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name))
        self.rows = [dict(track(i), user_rating=8 if i == 1 else 0) for i in range(1, 6)]
        self.store.set_many({'catalog': self.rows, 'daily_settings': {'size': 10, 'favorite_percent': 20,
                            'seed_playlist_ids': []}, 'feedback': {'tracks': {'2': {'value': 'like'}}},
                            'daily_published_view': {'plan_id': 'old', 'playlist_id': '99',
                                                     'items': self.rows[:3], 'count': 3},
                            'daily_plan': {'id': 'old', 'items': self.rows[:3],
                                           'stats': {'favorite_selected_count': 0}, 'applied': True}})

    def test_old_draft_and_published_view_show_the_same_real_count_without_writes(self):
        from helper.extra_web import public_daily, public_daily_published
        before = self.store.path.read_bytes()
        for view in [public_daily(self.store), public_daily_published(self.store)]:
            self.assertEqual(2, view['stats']['favorite_selected_count'])
            self.assertEqual(2, view['stats']['favorite_limit'])
        self.assertEqual(before, self.store.path.read_bytes())

    def test_projection_reads_only_selected_catalog_members(self):
        from helper.extra_web import public_daily_published
        with patch.object(self.store, 'catalog_tracks', wraps=self.store.catalog_tracks) as read:
            public_daily_published(self.store)
        self.assertEqual({'1', '2', '3'}, set(read.call_args.args[0]))

    def test_playlist_id_is_not_misinterpreted_as_a_favorite_track_id(self):
        from helper.extra_web import public_daily_published
        self.store.set('daily_settings', {'seed_playlist_ids': ['3']})
        self.assertIsNone(public_daily_published(self.store)['stats']['favorite_selected_count'])

    def test_resolved_seed_membership_survives_publication_without_plex_queries(self):
        from helper.daily import published_daily_view
        from helper.extra_web import public_daily_published
        items = [dict(row, favorite_seed=row['id'] == '3') for row in self.rows[:3]]
        self.store.set('daily_settings', {'size': 10, 'favorite_percent': 20,
                                          'seed_playlist_ids': ['playlist-99']})
        self.store.set('daily_published_view', published_daily_view(
            {'id': 'new', 'items': items}, {'id': '99'}, NOW))
        self.assertEqual(3, public_daily_published(self.store)['stats']['favorite_selected_count'])

    def test_missing_catalog_does_not_claim_zero_favorites(self):
        from helper.extra_web import public_daily_published
        self.store.set('catalog', [])
        self.assertIsNone(public_daily_published(self.store)['stats']['favorite_selected_count'])

    def test_profile_projection_cannot_read_another_profiles_ratings(self):
        from helper.extra_web import public_daily_published
        from helper.scoped_store import ScopedStore
        owner, friend = ScopedStore(self.store, 'default'), ScopedStore(self.store, 'friend')
        for target, rating in [(owner, 10), (friend, 0)]:
            target.set_many({'catalog': [dict(track(1), user_rating=rating)],
                             'daily_published_view': {'items': [track(1)]}})
        self.assertEqual(1, public_daily_published(owner)['stats']['favorite_selected_count'])
        self.assertEqual(0, public_daily_published(friend)['stats']['favorite_selected_count'])


if __name__ == '__main__':
    unittest.main()
