"""Balanced, explainable Daily Mix V2 selection.

This module only builds a preview.  It never writes to Plex and it never reads
audio files.  Plex Sonic is an optional source of neighbours; metadata remains
the bounded fallback.
"""
from __future__ import annotations

from collections import Counter, defaultdict, deque
import inspect
import math

from .behavior import nonnegative_number as _number
from .behavior_store import BehaviorRepository
from .daily_learning import calibrated_preferences, mark_weak_history
from .plex_similarity import read_plex_similar
from .preference_model import DISCOVERY_BUCKETS
from .recommend import daily_favorite_ids, daily_favorite_limit
from .daily_mix_v035 import (
    DAY,
    PlexHistoryIsolationError,
    _artists,
    _history_keys,
    _jitter,
    _metadata_similarity,
    _normal,
    _recent_seed_ids,
    _song_key,
    _valid,
    read_plex_history_cached,
    resolve_profile_playback_account,
)


POLICY_VERSION = "daily-mix-v2.5.0"
BUCKETS = ("稳定偏好", "近期口味", "新鲜发现", "久未重听", "跨口味探索", "恢复观察")
BASE_TARGETS = {
    "稳定偏好": 14,
    "近期口味": 8,
    "新鲜发现": 14,
    "久未重听": 8,
    "跨口味探索": 4,
    "恢复观察": 2,
}
ORDINARY_REPEAT_DAYS = 21
STABLE_REPEAT_DAYS = 14
RECENT_HALF_LIFE = 4 * DAY
RECENT_TRACK_LIMIT = 24
RECENT_RANK_HALF_LIFE = 6
DEFAULT_DISCOVERY = 18
MAX_DISCOVERY = 24
DAILY_REFRESH_SHARE = 0.18


def discovery_target(user_state: dict | None) -> int:
    """Return the fresh-discovery share for a 50-track mix."""
    state = user_state or {}
    outcomes = [
        row for row in (state.get("discovery_outcomes") or [])
        if isinstance(row, dict)
    ][-60:]
    if outcomes:
        if len(outcomes) < 30:
            return DEFAULT_DISCOVERY
        valid = len(outcomes)
        completed_count = sum(1.0 if row.get("completed") else min(0.75, _number(row.get("credit")))
                              for row in outcomes)
        early_skip_count = sum(bool(row.get("early_skip")) for row in outcomes)
    else:
        valid = int(_number(state.get("discovery_valid")))
        completed_count = _number(state.get("discovery_completed"))
        early_skip_count = _number(state.get("discovery_early_skips"))
    if valid < 30:
        return DEFAULT_DISCOVERY
    completed = completed_count / max(1, valid)
    skipped = early_skip_count / max(1, valid)
    if completed >= 0.70 and skipped <= 0.20:
        return MAX_DISCOVERY
    if completed <= 0.20 or skipped >= 0.50:
        return 14
    # Repeated listens are corroboration, never extra samples. At most two
    # extra discoveries per 50 songs, within the existing policy bounds.
    replays = sum(bool(row.get("replayed")) for row in outcomes)
    quality = max(0.0, min(1.0, (completed - skipped + 0.5) / 1.2 + 0.2 * replays / valid))
    return max(14, min(MAX_DISCOVERY, round(14 + quality * 10)))


def _scaled_targets(size: int, user_state: dict | None) -> dict[str, int]:
    size = max(1, min(100, int(size)))
    discovery = discovery_target(user_state)
    fresh = discovery - BASE_TARGETS["跨口味探索"]
    stable = BASE_TARGETS["稳定偏好"] - (discovery - DEFAULT_DISCOVERY)
    raw50 = dict(BASE_TARGETS, **{"稳定偏好": stable, "新鲜发现": fresh})
    raw = {key: size * value / 50 for key, value in raw50.items()}
    targets = {key: int(value) for key, value in raw.items()}
    missing = size - sum(targets.values())
    order = sorted(BUCKETS, key=lambda key: (-(raw[key] - targets[key]), BUCKETS.index(key)))
    for key in order[:missing]:
        targets[key] += 1
    targets["恢复观察"] = min(2, targets["恢复观察"])
    return targets


def _is_new_or_unplayed(track: dict, now: float) -> bool:
    if _number(track.get("view_count")) <= 0:
        return True
    added = _number(track.get("added_at"))
    return bool(added and 0 <= now - added <= 30 * DAY)


def _is_recovery_candidate(learned: dict, now: float) -> bool:
    cooldown = _number(learned.get("cooldown_until"))
    return (
        _number(learned.get("skip_evidence")) >= 0.25
        and 0 < cooldown <= now
        and not learned.get("hard_avoid")
    )


def bucket_for(track: dict, learned: dict, now: float, recent_similarity: set[str],
               rediscovery_days: int = 90) -> str:
    if _is_recovery_candidate(learned, now):
        return "恢复观察"
    if _is_new_or_unplayed(track, now):
        return "新鲜发现"
    affinity = float(learned.get("affinity", learned.get("long_term_score", 0)) or 0)
    confidence = float(learned.get("confidence", 1 if learned.get("long_term_score") else 0) or 0)
    if affinity > 0.20 and confidence >= 0.20:
        return "稳定偏好"
    if str(track.get("id")) in recent_similarity:
        return "近期口味"
    last = _number(track.get("last_viewed_at"))
    was_positive = (
        affinity > 0
        or _number(learned.get("positive_evidence")) > 0
        or _number(track.get("user_rating")) >= 6
    )
    if was_positive and _number(track.get("view_count")) > 0 and last and now - last >= rediscovery_days * DAY:
        return "久未重听"
    if was_positive or _number(track.get("view_count")) >= 2:
        return "普通熟歌"
    return "跨口味探索"


def _taste_tags(row, features):
    tags = {(key, _normal(label)) for key in ("genres", "styles", "moods")
            for label in row.get(key) or [] if _normal(label)}
    # single_attach only attaches cached matches for the current track identity.
    fields = (row.get("_qq_single") or {}).get("fields") or {}
    tags.update(("genres", _normal(label)) for label in fields.get("genres") or [] if _normal(label))
    tags.update(("library", label) for label in features.get(str(row["id"]), []) if label)
    return tags


def _heard_songs(tracks, behavior, play_events, now):
    """Count play evidence across duplicate copies, including old plays outside rotation."""
    played = {
        str(event.get("id") or event.get("track_id") or "") for event in play_events or []
        if 0 < _number(event.get("viewed_at") or event.get("at")) <= now
        and event.get("kind") not in ("high_rating", "neutral_rating", "low_rating",
                                      "explicit_like", "explicit_avoid")
    }
    heard = set()
    for row in tracks:
        tid = str(row.get("id"))
        state = behavior.get(tid) or {}
        if (tid in played or _number(row.get("view_count")) > 0 or _number(row.get("last_viewed_at")) > 0
                or any(_number(state.get(key)) > 0 for key in
                       ("last_positive_at", "last_effective_at", "skip_day", "skip_evidence", "fatigue"))):
            heard.add(_song_key(row))
    return heard


def _discovery_match(row, artists, features, taste, similarity):
    """Require support beyond a generic shared label or random ranking bonus."""
    long_term, recent = taste
    if any(recent["artist", a] >= 0.10 for a in artists):
        return "来自你最近听的歌手"
    if any(long_term["artist", a] >= 0.20 for a in artists):
        return "来自你常听或收藏的歌手"
    if similarity >= 0.5:
        return "与近期播放的歌曲相近"
    if any(max(long_term[key], recent[key]) >= 0.45 for key in _taste_tags(row, features)):
        return "与你偏好的风格或歌单相近"
    return ""


def _unheard_reserve(size, gaps, carried, targets, target, seed):
    """Reserve part of the open slots while protecting skip-sensitive listeners."""
    limit = sum(targets[b] for b in DISCOVERY_BUCKETS)
    ceiling = limit
    if gaps < size and target >= DEFAULT_DISCOVERY:
        ceiling = max(limit, round(size * MAX_DISCOVERY / 50))
    # Rounding a single gap would always give zero. Vary by batch, never by retry.
    share = limit / size
    wanted = int(_jitter(seed + "|discovery", "single") < share) if gaps == 1 else round(gaps * share)
    # On a full rebuild, strong unheard matches may replace up to half the
    # generic crossover slots (often songs already played once).
    fresh_limit = targets["新鲜发现"]
    if gaps == size and target >= DEFAULT_DISCOVERY:
        fresh_limit += targets["跨口味探索"] // 2
    return min(fresh_limit, wanted, max(0, ceiling - carried))


def _recency(at, now):
    return 0.5 ** ((now - at) / RECENT_HALF_LIFE) if at and 0 <= now - at <= 28 * DAY else 0.0


def _taste_profile(rows, features, behavior, favorites, recent, now):
    """Estimate enduring and current taste relative to the available catalog."""
    coverage, long_term, short_term = Counter(), Counter(), Counter()
    supporters = Counter()
    recent_tracks = []
    total_weight = 0.0
    count = 0
    for row in rows:
        tid = str(row["id"])
        state = behavior.get(tid) or {}
        if _number(state.get("cooldown_until")) > now or _is_recovery_candidate(state, now):
            continue
        names = _artists(row.get("artist"))
        keys = _taste_tags(row, features) | {("artist", name) for name in names}
        coverage.update(keys)
        count += 1
        # The preference model already decays per-song evidence. Repetition
        # can increase long-term support, but a loop has only one recent vote.
        weight = 2.0 if tid in favorites else 0.0
        weight += min(2.0, _number(state.get("positive_evidence")) * 0.5)
        weight += min(1.0, max(0, _number(row.get("view_count")) - 1) / 5)
        weight = max(0.0, min(3.0, weight) - _number(state.get("skip_evidence")))
        total_weight += weight
        for key in keys:
            long_term[key] += weight / len(names) if key[0] == "artist" else weight
        last = max(_number(state.get("last_positive_at")), recent.get(tid, 0))
        strength = _recency(last, now)
        if weight >= .15 or strength >= .2:
            supporters.update(keys)
        if strength:
            recent_tracks.append((strength, tid, keys, len(names)))
    recent_weight = 0.0
    recent_tracks.sort(key=lambda item: (-item[0], item[1]))
    # Wall time alone barely distinguishes a change of taste in one session.
    # Decay by the number of newer distinct songs, keeping tied times equal.
    previous = None
    for index, (strength, _, keys, credits) in enumerate(recent_tracks[:RECENT_TRACK_LIMIT]):
        if strength != previous:
            rank_weight = 0.5 ** (index / RECENT_RANK_HALF_LIFE)
            previous = strength
        weight = strength * rank_weight
        recent_weight += weight
        for key in keys:
            short_term[key] += weight / credits if key[0] == "artist" else weight

    # Compare support with what random listening in this library would give.
    # One prior vote smooths sparse data. Universal tags carry no information.
    def normalize(support, total, scale=1.0):
        for key, value in support.items():
            share = coverage[key] / count
            support[key] = scale * math.sqrt(1 - share) * value / (value + 1 + total * share)
        return support

    # Only discovery ranking uses the long-term bonus. Four effective recent
    # votes give half the possible reduction; retain at least 35% even in a binge.
    long_scale = 1 - 0.65 * recent_weight / (recent_weight + 4)
    taste = normalize(long_term, total_weight, long_scale), normalize(short_term, recent_weight)
    # A common genre or a single liked song is too weak to recruit a new artist.
    specific = {
        key for key, votes in supporters.items()
        if key[0] != "artist" and votes >= 2 and coverage[key] <= count * .10
        and key[1] not in {"pop", "poprock", "流行", "流行全库"}
        and (taste[1][key] >= .30 or long_term[key] > total_weight * coverage[key] / count)
    }
    return taste, specific


def _taste_bonus(row, features, artists, profile, *, include_long=True):
    long_term, short_term = profile
    tags = _taste_tags(row, features)

    def match(weights, artist_scale, tag_scale):
        artist = max((weights["artist", name] for name in artists), default=0)
        tag = max((weights[key] for key in tags), default=0)
        return artist_scale * artist + tag_scale * tag

    # A matched artist is specific even after one play. A broad style needs
    # agreement across multiple songs before it can outweigh a favorite.
    bonus = match(short_term, 2.5, 4.0)
    if include_long:
        bonus += match(long_term, 1.5, 2.25)
    return bonus


def _history_blocked(history, now, bucket):
    days = STABLE_REPEAT_DAYS if bucket == "稳定偏好" else ORDINARY_REPEAT_DAYS
    return _history_keys(history, now, days)


def _prefer_variety(ranked, artists_used):
    """Within one point (the random tie-break range), prefer a new artist."""
    deferred = deque()
    for row in ranked:
        while deferred and deferred[0]["score"] - row["score"] > 1.0:
            yield deferred.popleft()
        if any(artists_used[name] for name in row["_artists"]):
            deferred.append(row)
        else:
            yield row
    yield from deferred


def _recent_play_blocked(play_events, by_id, now, bucket):
    days = STABLE_REPEAT_DAYS if bucket == "稳定偏好" else ORDINARY_REPEAT_DAYS
    ids, songs = set(), set()
    for event in play_events or []:
        at = _number(event.get("viewed_at") or event.get("at"))
        if not (0 <= now - at < days * DAY):
            continue
        tid = str(event.get("id") or event.get("track_id") or "")
        ids.add(tid)
        if tid in by_id:
            songs.add(_song_key(by_id[tid]))
    return ids, songs


def _ordered_mix(rows: list[dict], preserve_ids: list[str], seed: str) -> list[dict]:
    by_id = {row["id"]: row for row in rows}
    retained = [by_id[tid] for tid in preserve_ids if tid in by_id]
    rest = [row for row in rows if row["id"] not in set(preserve_ids)]
    rest.sort(key=lambda row: (-_jitter(seed + "|order", row["id"]), row["id"]))
    ordered = list(retained)
    while rest:
        previous = ordered[-1] if ordered else None
        index = next((
            idx for idx, row in enumerate(rest)
            if previous is None or (
                not (row["_artists"] & previous["_artists"])
                and row["bucket"] != previous["bucket"]
            )
        ), 0)
        ordered.append(rest.pop(index))
    return ordered


def _rotation_candidates(retained, history, size, now, auto_consumed):
    """Existing gaps count toward the daily refresh. Favor older, weaker rows."""
    target = round(size * DAILY_REFRESH_SHARE)
    if auto_consumed is not None:
        # One distinct consumed track allows at most one extra replacement.
        # No catch-up debt accrues across inactive days.
        target = min(target, 2 * auto_consumed)
    needed = len(retained) - (size - target)
    if needed <= 0:
        return set()
    days = defaultdict(set)
    for batch in history or []:
        at = _number(batch.get("created_at"))
        if 0 <= now - at <= 21 * DAY:
            for tid in batch.get("ids", []):
                days[str(tid)].add(int((at + 8 * 3600) // DAY))

    def priority(row):
        # One extra day of exposure offsets one ranking point. Even a strong
        # match eventually rotates when the listener never gets to it.
        return row["score"] - len(days[row["id"]]), row["id"]

    return {row["id"] for row in sorted(retained, key=priority)[:needed]}


def select_daily_mix_v2(
    tracks,
    features,
    feedback,
    settings,
    history,
    seed_ids,
    now,
    seed,
    play_events=None,
    similar_ids=None,
    preview_history=None,
    legacy_preference_ids=None,
    behavior=None,
    preserve_ids=None,
    user_state=None,
    refresh=False,
    sonic_seeds=None,
    auto_consumed_ids=None,
):
    """Build a deterministic Daily Mix V2 preview without mutating Plex."""
    cfg = dict(settings or {})
    size = max(1, min(100, int(cfg.get("size", 50))))
    rediscovery_days = max(30, min(3650, int(cfg.get("rediscovery_days", 90))))
    artist_cap = max(1, min(6, int(cfg.get("artist_cap", 2))))
    album_cap = max(1, min(2, int(cfg.get("album_cap", 1))))
    behavior = behavior or {}
    feedback = feedback or {}
    track_feedback = feedback.get("tracks", {}) or {}
    artist_feedback = feedback.get("artists", {}) or {}
    preserve_ids = list(dict.fromkeys(str(value) for value in preserve_ids or []))
    preserve_set = set(preserve_ids)

    valid = [row for row in tracks if _valid(row)]
    by_id = {str(row["id"]): row for row in valid}
    hard_ids = {
        str(key) for key, value in track_feedback.items()
        if (value or {}).get("value") == "avoid"
    }
    for tid, row in by_id.items():
        state = behavior.get(tid) or {}
        rating = _number(row.get("user_rating"), None)
        if rating is not None and 0 < rating <= 4:
            hard_ids.add(tid)
        if state.get("hard_avoid") and (not state.get("rating_avoid") or rating is None):
            hard_ids.add(tid)
    hard_songs = {_song_key(by_id[tid]) for tid in hard_ids if tid in by_id}
    avoided_artists = {
        artist
        for label, value in artist_feedback.items()
        if (value or {}).get("value") == "avoid"
        for artist in _artists(label)
    }
    favorite_seeds = {str(value) for value in seed_ids or []}
    favorite_ids = daily_favorite_ids(valid, favorite_seeds, feedback)
    favorite_ids.update(tid for tid, row in by_id.items() if row.get("user_rating") is None
                        and (behavior.get(tid) or {}).get("rating_kind") == "high_rating")
    excluded_ids = {tid for tid, row in by_id.items()
                    if _song_key(row) in hard_songs or _artists(row.get("artist")) & avoided_artists}
    recent_times = {}
    for event in play_events or []:
        tid = str(event.get("id") or event.get("track_id") or "")
        at = _number(event.get("viewed_at") or event.get("at"))
        if (at <= now and event.get("kind") in (None, "", "history_play", "completed", "substantial_listen")
                and _number(event.get("value", 0), -1) >= 0):
            recent_times[tid] = max(at, recent_times.get(tid, 0))
    taste, specific = _taste_profile((r for tid, r in by_id.items() if tid not in excluded_ids),
                                     features or {}, behavior, favorite_ids, recent_times, now)
    favorite_limit = daily_favorite_limit(cfg, size)
    legacy_ids = {str(value) for value in legacy_preference_ids or []}
    similarities = similar_ids or {}
    similar_hits = Counter()
    similar_sources = defaultdict(list)
    for source, values in similarities.items():
        state = behavior.get(str(source)) or {}
        if (str(source) in excluded_ids or _number(state.get("cooldown_until")) > now
                or _is_recovery_candidate(state, now)):
            continue
        at = recent_times.get(str(source))
        # No timestamp means the caller supplied a relation without history.
        strength = _recency(at, now) if at else 1.0
        if not strength:
            continue
        for tid in dict.fromkeys(map(str, values or [])):
            if tid in by_id and tid != str(source):
                similar_hits[tid] += strength
                similar_sources[tid].append(str(source))
    recent_similarity = set(similar_hits)
    heard = _heard_songs(tracks, behavior, play_events, now)
    familiar = set()
    for tid, row in by_id.items():
        if tid in favorite_ids or _song_key(row) in heard or (behavior.get(tid) or {}).get("positive_evidence"):
            familiar.update(_artists(row.get("artist")))
    combined_history = list(history or []) + list(preview_history or [])
    # A long idle period can outlast the usual repeat window. Never refill
    # a consumed slot with that same song or another copy on this run.
    if auto_consumed_ids:
        combined_history.append({
            "created_at": now, "ids": auto_consumed_ids,
            "song_keys": [_song_key(by_id[tid]) for tid in auto_consumed_ids if tid in by_id],
        })
    # Both windows are shared across the entire catalog, even with 10k history rows.
    windows = {key: (_history_blocked(combined_history, now, key),
                     _recent_play_blocked(play_events, by_id, now, key))
               for key in ("稳定偏好", "普通熟歌")}

    candidates = []
    excluded_feedback = excluded_fatigue = excluded_history = excluded_recent_plays = 0
    seen_ids, seen_songs = set(), set()
    for row in valid:
        tid = str(row["id"])
        song = _song_key(row)
        if tid in seen_ids or song in seen_songs:
            continue
        seen_ids.add(tid)
        seen_songs.add(song)
        learned = behavior.get(tid, {}) or {}
        artists = _artists(row.get("artist"))
        if tid in excluded_ids:
            excluded_feedback += 1
            continue
        if _number(learned.get("cooldown_until")) > now:
            excluded_fatigue += 1
            continue
        bucket = bucket_for(row, learned, now, recent_similarity, rediscovery_days)
        (blocked_ids, blocked_songs), (play_ids, play_songs) = windows[
            "稳定偏好" if bucket == "稳定偏好" else "普通熟歌"]
        if tid not in preserve_set and (tid in blocked_ids or song in blocked_songs):
            excluded_history += 1
            continue
        if tid not in preserve_set and (tid in play_ids or song in play_songs):
            excluded_recent_plays += 1
            continue
        affinity = float(learned.get("affinity", learned.get("long_term_score", 0)) or 0)
        confidence = float(learned.get("confidence", 0) or 0)
        fatigue = _number(learned.get("fatigue"))
        count = _number(row.get("view_count"))
        last = _number(row.get("last_viewed_at"))
        stale_days = (now - last) / DAY if last else 99999
        favorite = tid in favorite_ids
        score = 1.0 + _jitter(seed + "|rank", tid)
        score += max(-2.0, min(6.0, affinity * 5.0)) * max(0.25, confidence)
        score -= min(3.0, fatigue)
        if bucket in ("新鲜发现", "近期口味"):
            score += 4.0 * similar_hits[tid] / (1 + similar_hits[tid])
        score += 4.0 if favorite else 0.0
        score += 1.5 if tid in legacy_ids else 0.0
        taste_bonus = 0.0
        if bucket not in ("恢复观察", "跨口味探索"):
            taste_bonus = _taste_bonus(row, features or {}, artists, taste, include_long=bucket == "新鲜发现")
            score += taste_bonus
        if bucket == "新鲜发现":
            score += 1.0 / (1.0 + count)
        elif bucket == "普通熟歌":
            score += min(1.5, math.log1p(count) / 2)
        elif bucket == "久未重听":
            score += min(4.0, stale_days / 180)
        elif bucket == "恢复观察":
            score -= min(2.0, _number(learned.get("skip_evidence")))
        reasons = {
            "稳定偏好": ["长期偏好稳定"],
            "近期口味": ["与近期播放相近"],
            "新鲜发现": ["曲库中的新鲜选择"],
            "久未重听": ["很久没有听过"],
            "跨口味探索": ["跨口味探索"],
            "普通熟歌": ["曾经听过的歌曲"],
            "恢复观察": ["冷却结束后少量复查"],
        }[bucket]
        unheard = song not in heard
        match = ""
        unfamiliar = False
        if unheard:
            reasons.append("暂无播放记录")
            # A favorite's own vote must never qualify it for a discovery slot.
            if bucket == "新鲜发现" and not favorite and not _number(learned.get("positive_evidence")):
                match = _discovery_match(row, artists, features or {}, taste, similar_hits[tid])
                if artists and not artists & familiar:
                    if _taste_tags(row, features or {}) & specific:
                        match = "新歌手，风格或歌单相近"
                        unfamiliar = True
                    elif similar_hits[tid] >= .5 and any(s in (sonic_seeds or ()) for s in similar_sources[tid]):
                        match = "新歌手，与近期播放的歌曲相似"
                        unfamiliar = True
        if match:
            reasons.append(match)
        elif bucket == "新鲜发现" and taste_bonus >= 1:
            reasons.append("与你常听或收藏的歌手、风格相近")
        album = str(row.get("album_id") or "") or (
            _normal(row.get("album")) + "|" + ",".join(sorted(artists))
            if _normal(row.get("album")) else ""
        )
        candidates.append({
            "id": tid,
            "title": row.get("title", ""),
            "artist": row.get("artist", ""),
            "album": row.get("album", ""),
            "duration": row.get("duration"),
            "score": round(score, 6),
            "reasons": reasons,
            "song_key": song,
            "source_bucket": bucket,
            "seed_tracks": similar_sources.get(tid, [])[:5],
            "penalties": [],
            "_unheard": unheard,
            "_matched": bool(match),
            "_unfamiliar": unfamiliar,
            "_artists": artists,
            "_album": album,
            "_jitter": _jitter(seed + "|select", tid),
        })

    targets = _scaled_targets(size, user_state)
    target = discovery_target(user_state)
    discovery_limit = sum(targets[b] for b in DISCOVERY_BUCKETS)
    by_candidate_id = {row["id"]: row for row in candidates}
    keep_rows = [by_candidate_id[tid] for tid in preserve_ids if tid in by_candidate_id]
    auto_consumed = len(auto_consumed_ids) if auto_consumed_ids is not None else None
    rotate = _rotation_candidates(keep_rows, history, size, now, auto_consumed) if refresh else set()
    fill = sorted((row for row in candidates if row["id"] not in preserve_set),
                  key=lambda row: (-row["score"], -row["_jitter"], row["id"]))
    ranked = defaultdict(list)
    for row in fill:
        ranked[row["source_bucket"]].append(row)
    matched = [row for row in ranked["新鲜发现"] if row["_matched"]]

    def choose(current_artist_cap, current_album_cap, deferred):
        selected, selected_ids, selected_songs = [], set(), set()
        artists_used, albums_used = Counter(), Counter()
        bucket_counts = Counter()
        favorites_used = 0

        def add(row, *, retained=False, overflow=False):
            nonlocal favorites_used
            bucket = row["source_bucket"]
            if len(selected) >= size:
                return False
            if row["id"] in selected_ids or row["song_key"] in selected_songs:
                return False
            # Existing unheard members take priority over a newly lowered cap.
            # They count against the quota, so replenishment cannot add more.
            favorite = row["id"] in favorite_ids
            if favorite and not retained and favorites_used >= favorite_limit:
                return False
            if bucket == "恢复观察" and bucket_counts[bucket] >= 2:
                return False
            if (bucket in DISCOVERY_BUCKETS and not retained and not overflow
                    and sum(bucket_counts[b] for b in DISCOVERY_BUCKETS) >= discovery_limit):
                return False
            if any(artists_used[key] >= current_artist_cap for key in row["_artists"]):
                return False
            if row["_album"] and albums_used[row["_album"]] >= current_album_cap:
                return False
            copy = dict(row)
            copy["bucket"] = bucket
            selected.append(copy)
            selected_ids.add(row["id"])
            selected_songs.add(row["song_key"])
            artists_used.update(row["_artists"])
            if row["_album"]:
                albums_used[row["_album"]] += 1
            bucket_counts[bucket] += 1
            favorites_used += int(favorite)
            return True

        for row in keep_rows:
            if row["id"] not in deferred:
                add(row, retained=True)
        # A rolling playlist can already be near its discovery target. Allocate
        # part of the *open* slots before familiar tracks consume them all.
        carried = sum(bucket_counts[b] for b in DISCOVERY_BUCKETS)
        reserve = _unheard_reserve(size, size - len(selected), carried, targets, target, seed)
        reserved = 0
        # Spend part of the existing reserve, never an additional quota.
        new_artists = set()
        for row in matched:
            if reserved >= round(reserve / 3):
                break
            if row["_unfamiliar"] and not row["_artists"] & new_artists and add(row, overflow=True):
                new_artists.update(row["_artists"])
                reserved += 1
        for row in _prefer_variety(matched, artists_used):
            if reserved >= reserve:
                break
            if add(row, overflow=True):
                reserved += 1
        extra = max(0, reserved - max(0, discovery_limit - carried))
        for bucket in BUCKETS:
            for row in _prefer_variety(ranked[bucket], artists_used):
                if bucket_counts[bucket] >= targets[bucket]:
                    break
                add(row)
        # Share unfilled discovery slots, then prefer familiar tracks for gaps.
        for row in _prefer_variety(fill, artists_used):
            if sum(bucket_counts[b] for b in DISCOVERY_BUCKETS) >= discovery_limit:
                break
            if row["source_bucket"] in DISCOVERY_BUCKETS:
                add(row)
        for row in _prefer_variety(fill, artists_used):
            if len(selected) >= size:
                break
            add(row)
        # Don't force extra discoveries or relax caps just to hit the refresh target.
        for row in keep_rows:
            if row["id"] in deferred:
                add(row, retained=True)
        # Cold start: a library with no familiar songs should still get a mix.
        for row in _prefer_variety(fill, artists_used):
            if len(selected) >= size:
                break
            if row["source_bucket"] in DISCOVERY_BUCKETS:
                add(row, overflow=True)
        return selected, extra

    attempts = []
    cap_steps = [(artist_cap, album_cap)]
    if album_cap < 2:
        cap_steps.append((artist_cap, 2))
    if artist_cap < 3:
        cap_steps.append((3, 2))
    selected, used_artist_cap, used_album_cap = [], artist_cap, album_cap
    for current_artist_cap, current_album_cap in cap_steps:
        attempt, matched_extra = choose(current_artist_cap, current_album_cap, rotate)
        if rotate and len(attempt) < size:
            # A replacement may block several originals through shared artists.
            fallback, extra = choose(current_artist_cap, current_album_cap, set())
            if len(fallback) > len(attempt):
                attempt, matched_extra = fallback, extra
        attempts.append((len(attempt), current_artist_cap, current_album_cap))
        selected, used_artist_cap, used_album_cap = attempt, current_artist_cap, current_album_cap
        if len(selected) >= size:
            break
    selected = _ordered_mix(selected[:size], preserve_ids, seed)
    bucket_counts = Counter(row["bucket"] for row in selected)
    for bucket in BUCKETS:
        bucket_counts.setdefault(bucket, 0)
    warnings = []
    if len(selected) < size:
        warnings.append(f"符合排除、防重复与多样性规则的歌曲只有{len(selected)}首；没有突破安全规则凑数。")
    retained = sum(row["id"] in preserve_set for row in selected)
    discovery_selected = sum(bucket_counts[b] for b in DISCOVERY_BUCKETS)
    discovery_retained = sum(r["id"] in preserve_set and r["bucket"] in DISCOVERY_BUCKETS for r in selected)
    added = [row for row in selected if row["id"] not in preserve_set]
    public_items = [{key: value for key, value in row.items() if not key.startswith("_")} for row in selected]
    for row in public_items:
        row['favorite_seed'] = row['id'] in favorite_seeds
    stats = {
        "algorithm_version": POLICY_VERSION,
        "library_count": len(tracks),
        "eligible_count": len(valid),
        "candidate_count": len(candidates),
        "selected": len(public_items),
        "requested": size,
        "bucket_counts": dict(bucket_counts),
        "discovery_target": target,
        "discovery_target_count": discovery_limit,
        "discovery_selected_count": discovery_selected,
        "discovery_retained_count": discovery_retained,
        "unheard_added": sum(row["_unheard"] for row in added),
        "unheard_matched_added": sum(row["_matched"] for row in added),
        "unfamiliar_matched_added": sum(row["_unfamiliar"] for row in added),
        "rotated_unplayed": len(rotate - {row["id"] for row in selected}),
        "discovery_matched_extra": matched_extra,
        "discovery_overflow_added": max(0, discovery_selected - max(discovery_limit, discovery_retained) - matched_extra),
        "excluded_never_recommend": excluded_feedback,
        "excluded_by_feedback": excluded_feedback,
        "excluded_by_fatigue": excluded_fatigue,
        "excluded_recent_daily": excluded_history,
        "excluded_recent_plays": excluded_recent_plays,
        "cooled_count": excluded_fatigue + excluded_history + excluded_recent_plays,
        "daily_avoid_window_days": ORDINARY_REPEAT_DAYS,
        "stable_repeat_days": STABLE_REPEAT_DAYS,
        "artist_cap_used": used_artist_cap,
        "album_cap_used": used_album_cap,
        "artist_cap_relaxed": used_artist_cap > artist_cap,
        "rule_relaxed": (used_artist_cap, used_album_cap) != (artist_cap, album_cap),
        "attempts": attempts,
        "rolling_retained": retained,
        "rolling_replenished": max(0, len(public_items) - retained),
        "positive_seed_count": sum(
            float((behavior.get(str(row["id"])) or {}).get("affinity", 0) or 0) > 0
            or str(row["id"]) in favorite_ids
            for row in valid
        ),
        "favorite_playlist_seed_count": len(favorite_seeds & set(by_id)),
        "favorite_selected_count": sum(row["id"] in favorite_ids for row in public_items),
        "favorite_limit": favorite_limit,
        "favorite_retained_count": sum(row["id"] in favorite_ids and row["id"] in preserve_set for row in public_items),
        "rated_count": sum(_number(row.get("user_rating")) > 0 for row in valid),
        "played_count": sum(_number(row.get("view_count")) > 0 for row in valid),
        "missing_rating_fields": sum(row.get("user_rating") is None for row in tracks),
        "missing_playcount_fields": sum(row.get("view_count") is None for row in tracks),
        "recent_seed_count": len(similarities),
        "related_candidate_count": len(recent_similarity & set(by_id)),
        "rediscovery_candidate_count": sum(row["source_bucket"] == "久未重听" for row in candidates),
        "exploration_candidate_count": sum(row["source_bucket"] in ("新鲜发现", "跨口味探索") for row in candidates),
        "favorite_candidate_count": sum(str(row["id"]) in favorite_ids for row in valid),
        "dedupe_before": len(valid),
        "dedupe_after": len(seen_ids),
    }
    if auto_consumed is not None:
        stats["auto_consumed"] = auto_consumed
    return {"mode": "adaptive_v2", "items": public_items, "stats": stats, "warnings": warnings}


def _metadata_neighbors(tracks, features, seed_ids, limit=30):
    by_id = {str(row.get("id")): row for row in tracks if _valid(row)}
    result = {}
    for seed_id in seed_ids:
        seed_row = by_id.get(str(seed_id))
        if not seed_row:
            continue
        ranked = sorted(
            (
                (_metadata_similarity(row, [seed_row], features), str(row["id"]))
                for row in by_id.values() if str(row["id"]) != str(seed_id)
            ),
            key=lambda value: (-value[0], value[1]),
        )
        result[str(seed_id)] = [tid for score, tid in ranked if score > 0][:limit]
    return result


def recommend_rotating_v2(engine, base_recommend, *args, **kwargs):
    """Adapter for the existing DailyMixin recommendation call."""
    preserve_ids = kwargs.pop("preserve_ids", None)
    refresh = kwargs.pop("refresh", False)
    auto_consumed_ids = kwargs.pop("auto_consumed_ids", None)
    published_at = kwargs.pop("published_at", 0)
    learning_events = kwargs.pop("learning_events", ())
    user_state = kwargs.pop("user_state", None)
    injected_similarities = kwargs.pop("similar_ids", None)
    bound = inspect.signature(base_recommend).bind(*args, **kwargs)
    bound.apply_defaults()
    required = ("tracks", "features", "feedback", "settings", "history", "seed_ids", "now", "seed")
    if any(key not in bound.arguments for key in required):
        raise RuntimeError("每日推荐接口不兼容，现有 Plex 歌单未修改。")
    values = bound.arguments
    now = values["now"]
    generation = int(engine.store.get("daily_generation_counter", 0) or 0) + 1
    batch_seed = f"{values['seed']}|{POLICY_VERSION}|{generation}"
    warnings = []
    base_store = getattr(engine.store, "base", engine.store)
    profile_id = str(getattr(engine.store, "profile_id", "") or "")
    if user_state is None and profile_id and hasattr(base_store, "_db"):
        user_state = BehaviorRepository(base_store).load_user_state(profile_id)
    behavior, user_state, calibration = calibrated_preferences(
        values.get("behavior") or {}, user_state or {}, learning_events, now,
    )
    if "behavior" in values:
        values["behavior"] = behavior
    try:
        legacy = base_recommend(*bound.args, **bound.kwargs)
        legacy_ids = [str(row.get("id")) for row in legacy.get("items", []) if str(row.get("id", "")).isdigit()]
    except Exception:
        legacy_ids = []
        warnings.append("旧版偏好评分暂不可用；现有播放数据仍可生成推荐。")
    events = []
    similarities = dict(injected_similarities or {})
    cache = dict(engine.store.get("daily_similarity_cache", {}) or {})
    plex_mode = "播放行为学习已关闭"
    scoped = False
    history_state = None
    history_cache_mode = "off"
    plex = None
    if (engine.store.get("product_settings", {}) or {}).get("behavior_enabled", True) is not False:
        try:
            plex_settings = engine.store.get("settings")
            plex = engine.plex_factory(plex_settings)
            account_id, identity = resolve_profile_playback_account(plex, engine.store)
            events, history_state, history_cache_mode = read_plex_history_cached(
                engine, plex, plex_settings["section"], now, account_id,
                profile_identity=identity,
            )
            scoped = True
            plex_mode = "真实播放历史（已限定设置用户）"
        except PlexHistoryIsolationError:
            plex_mode = "曲目元数据降级（已拒绝混合用户历史）"
            warnings.append("Plex历史无法安全限定到当前用户，已改用当前曲库数据。")
            plex = None
        except Exception:
            plex_mode = "曲目元数据降级"
            warnings.append("Plex历史接口暂不可用，已使用曲库内的播放时间和次数。")
            events = [{"id": str(row["id"]), "viewed_at": at} for row in values["tracks"]
                      if (at := _number(row.get("last_viewed_at"))) and 0 <= now - at <= 180 * DAY]
            plex = None
        # Include confirmed live completions that have not reached the history cache yet.
        events = mark_weak_history(events, learning_events) + [
            {"id": tid, "viewed_at": at} for tid, state in (values.get("behavior") or {}).items()
            if (at := _number(state.get("last_positive_at"))) and 0 <= now - at <= 180 * DAY
        ]
    # Scoped history is fetched after the initial retention pass. Count each
    # member once, even when Plex and a webhook report the same playback.
    if auto_consumed_ids is not None and scoped and published_at and preserve_ids:
        played = {str(row.get("id")) for row in events
                  if published_at < _number(row.get("viewed_at")) <= now}
        auto_consumed_ids = auto_consumed_ids | played.intersection(preserve_ids)
        preserve_ids = [tid for tid in preserve_ids if tid not in played]
    recent = _recent_seed_ids(values["tracks"], [e for e in events if e.get("kind") != "effective_listen"],
                              now, 180, 20)
    scope = engine.daily_scope()
    sonic_seeds = set()
    failures = 0
    if injected_similarities is None and recent:
        matches = read_plex_similar(plex, recent, values["tracks"], cache, scope, now)
        similarities = {key: row["ids"] for key, row in matches.items()}
        sonic_seeds = {key for key, row in matches.items() if row.get("source") == "nearest" and row["ids"]}
        if plex is not None:
            failures = len(recent) - len(matches)
    plex_matches = sum(bool(similarities.get(key)) for key in recent)
    missing = [tid for tid in recent if not similarities.get(tid)]
    if missing and injected_similarities is None:
        similarities.update(_metadata_neighbors(values["tracks"], values["features"], missing))
    result = select_daily_mix_v2(
        values["tracks"], values["features"], values["feedback"], values["settings"],
        values["history"], values["seed_ids"], now, batch_seed,
        play_events=events, similar_ids=similarities, legacy_preference_ids=legacy_ids,
        behavior=behavior, preserve_ids=preserve_ids, refresh=refresh,
        user_state=user_state, sonic_seeds=sonic_seeds,
        auto_consumed_ids=auto_consumed_ids,
    )
    previous = list(values["history"] or [])
    previous_ids = set(str(value) for value in previous[-1].get("ids", [])) if previous else set()
    result["warnings"] = warnings + result["warnings"]
    result["stats"].update({
        **calibration,
        "plex_history_mode": plex_mode,
        "plex_history_account_scoped": scoped,
        "plex_history_cache_mode": history_cache_mode,
        "recent_seed_count": len(recent),
        "plex_similar_seed_count": plex_matches,
        "sonic_seed_count": len(sonic_seeds),
        "similarity_error_count": failures,
        "similarity_source": "Plex 相似歌曲" if plex_matches else "曲库关系",
        "legacy_preference_candidate_count": len(set(legacy_ids)),
        "rotation_overlap": sum(row["id"] in previous_ids for row in result["items"]),
        "rotation_previous": len(previous_ids),
        "rotation_window_days": ORDINARY_REPEAT_DAYS,
        "rotation_excluded": result["stats"]["excluded_recent_daily"],
    })
    result["_v2_state"] = {
        "generation": generation,
        "similarity_cache": dict(list(cache.items())[-1000:]),
        "diagnostics": {"created_at": now, **result["stats"]},
        "history_cache": history_state,
    }
    return result


def save_v2_plan(engine, values):
    values = dict(values)
    plan = values.get("daily_plan")
    if isinstance(plan, dict) and isinstance(plan.get("_v2_state"), dict):
        from .history_learning import sync_history_receipts
        sync_history_receipts(engine, plan, plan["_v2_state"].get("history_cache"))
        state = plan.pop("_v2_state")
        history = list(engine.store.get("daily_policy_diagnostic_history", []) or [])
        history.append(state["diagnostics"])
        values.update({
            "daily_generation_counter": state["generation"],
            "daily_similarity_cache": state["similarity_cache"],
            "daily_policy_diagnostics": state["diagnostics"],
            "daily_policy_diagnostic_history": history[-90:],
        })
        if state.get("history_cache") is not None:
            values["plex_history_cache"] = state["history_cache"]
    engine.store.set_many(values)
