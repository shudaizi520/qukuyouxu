"""Regression cases for the two listening-based smart playlists."""
from helper.smart_mixes import select_smart_mix
from tests.test_v047_smart_mixes import DAY, NOW, track


def play(i, days, kind="completed", progress=.95, **extra):
    return dict(track_id=str(i), kind=kind, progress=progress, at=NOW-days*DAY, **extra)


def mix(rows, events=(), kind="weekly", **kwargs):
    return select_smart_mix(kind, rows, events, kwargs.pop("options", {"size": 10}),
                            NOW, "stable", **kwargs)["items"]


def ids(items):
    return [row["id"] for row in items]


def test_weekly_can_fill_fifty_without_artist_or_lifetime_filler():
    rows = [track(i, view_count=80, last_viewed_at=NOW-60*DAY) for i in range(1, 53)]
    events = [play(i, 1) for i in range(1, 51)] + [play(51, -1), play(52, 8)]
    result = mix(rows, events, options={"size": 50, "recent_days": 7})
    assert set(ids(result)) == {str(i) for i in range(1, 51)}
    assert all("7天" in r["reasons"][0] for r in result)
    assert mix(rows) == []


def test_weekly_reconciles_live_upgrades_receipts_and_legacy_partial_plays():
    rows = [track(i, last_viewed_at=NOW-DAY) for i in range(1, 6)]
    start = NOW-DAY-88
    events = [
        play(1, 1, first_listen_at=start), {"id": "1", "viewed_at": start-1},
        play(1, 1, "history_play", None, first_listen_at=None),
        play(2, 1, progress=.53), play(2, 1, "history_play", None),
        play(3, 1, "confirmed_skip", .05), play(3, 1, "history_play", None),
        play(4, 1), play(4, 2, "substantial_listen", .81),
        play(5, 1, "high_rating", None),
    ]
    result = mix(rows, events)
    assert ids(result) == ["4", "1", "2"]
    assert "2次" in result[0]["reasons"][0]
    assert "1次" in result[1]["reasons"][0]
    assert "听完" in "".join(result[1]["reasons"])
    assert "听完" not in "".join(result[2]["reasons"])
    assert result == mix(rows, reversed(events))


def test_weekly_values_distinct_days_and_recent_listening_over_same_day_loops():
    rows = [track(i, user_rating=None) for i in range(1, 5)]
    events = ([play(1, 1), play(1, 2), play(2, 1), play(3, 27)]
              + [play(4, 1 + n/144) for n in range(12)])
    order = ids(mix(rows, events))
    assert order[0] == "1"
    assert order.index("2") < order.index("3")


def test_capsule_needs_a_real_play_and_checks_recent_activity_across_copies():
    rows = [track(i, view_count=5, last_viewed_at=NOW-300*DAY) for i in range(1, 9)]
    rows[0].update(title=rows[1]["title"], artist=rows[1]["artist"])
    rows[5].update(view_count=0, last_viewed_at=None)
    rows[6].update(view_count=0, last_viewed_at=None)
    events = [play(1, 2), play(3, 2, "effective_listen", .51),
              play(4, 10, "confirmed_skip", .1), {"id": "5", "viewed_at": NOW-12*DAY},
              {"id": "6", "viewed_at": NOW-180*DAY}, play(7, 290, "confirmed_skip", .05)]
    result = mix(rows, events, "time_capsule", behavior={"8": {"last_effective_at": NOW-DAY}})
    assert ids(result) == ["6"]
    assert "180天" in result[0]["reasons"][0]


def test_both_mixes_respect_feedback_ratings_and_cooldowns_including_other_copies():
    rows = [track(i, view_count=2, user_rating=None, last_viewed_at=NOW-220*DAY)
            for i in range(1, 9)]
    rows[0].update(user_rating=4)
    rows[1].update(title=rows[0]["title"], artist=rows[0]["artist"])
    rows[7].update(user_rating=10)
    behavior = {"5": {"hard_avoid": True}, "6": {"cooldown_until": NOW+1},
                "8": {"hard_avoid": True, "rating_avoid": True}}
    feedback = {"tracks": {"3": {"value": "avoid"}}, "artists": {"Artist 4": {"value": "avoid"}}}
    for kind, events in [("weekly", [play(i, 1) for i in range(1, 9)]), ("time_capsule", [])]:
        assert set(ids(mix(rows, events, kind, feedback=feedback, behavior=behavior))) == {"7", "8"}


def test_capsule_prefers_liked_or_replayed_tracks_and_rotates_equivalent_alternatives():
    rows = [track(i, view_count=1, user_rating=None, last_viewed_at=NOW-500*DAY)
            for i in range(1, 35)]
    rows[0].update(user_rating=10, last_viewed_at=NOW-200*DAY)
    rows[1].update(view_count=6, last_viewed_at=NOW-190*DAY)
    first = mix(rows, kind="time_capsule")
    assert set(ids(first)[:2]) == {"1", "2"}
    rotated = mix(rows, kind="time_capsule", previous_ids=ids(first))
    assert len(rotated) == 10
    assert not (set(ids(rotated)) & set(ids(first)) - {"1", "2"})
    assert len(mix(rows[:10], kind="time_capsule", previous_ids=ids(first))) == 10
