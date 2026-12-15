"""Pure, deterministic smart-playlist selectors for local Plex tracks."""
from __future__ import annotations

from bisect import bisect_left
from collections import Counter, defaultdict
import hashlib
import math
import re
import unicodedata

from .audience import is_childrens_track
from .daily_learning import completion_credit
from .history_learning import HISTORY_KIND, MATCH_SECONDS, PLAYBACK_KINDS
from .playback_learning import LISTEN_WEIGHTS
from .recommend import daily_favorite_ids


DAY = 86400
KINDS = frozenset({"weekly", "time_capsule", "recent_additions", "custom"})
TITLES = {
    "weekly": "每周常听",
    "time_capsule": "时光胶囊",
    "recent_additions": "最近新增",
    "custom": "自定义精选",
}


def _number(value, default=0.0):
    try:
        number = float(value)
        return number if math.isfinite(number) and number >= 0 else default
    except (TypeError, ValueError, OverflowError):
        return default


def _integer(value, name, low, high, default):
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(name + "需要整数")
    try:
        result = int(value)
    except (TypeError, ValueError):
        raise ValueError(name + "需要整数") from None
    if not low <= result <= high:
        raise ValueError(f"{name}必须在{low}到{high}之间")
    return result


def _normal(value):
    value = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return "".join(char for char in value if unicodedata.category(char)[:1] in ("L", "N"))


def _artists(value):
    parts = re.split(r"(?:、|/|&|,|，|\band\b|\bfeat\.?\b|\bft\.?\b)", str(value or ""), flags=re.I)
    return {key for key in (_normal(part) for part in parts) if key}


def _song_key(row):
    return _normal(row.get("title")) + "|" + ",".join(sorted(_artists(row.get("artist"))))


def _tie(seed, value):
    raw = hashlib.sha256((str(seed) + "|" + str(value)).encode()).hexdigest()[:14]
    return int(raw, 16) / float(0xFFFFFFFFFFFFFF)


def _valid(row):
    duration = _number(row.get("duration"))
    return (
        str(row.get("id", "")).isdigit()
        and row.get("available", True)
        and bool(_normal(row.get("title")))
        and bool(_artists(row.get("artist")))
        and not row.get("_metadata_blocked")
        and not is_childrens_track(row)
        and 45 <= duration <= 1800
    )


def _genres(row):
    return {
        _normal(value)
        for value in list(row.get("genres") or []) + list(row.get("styles") or []) + list(row.get("moods") or [])
        if _normal(value)
    }


def _public(row, reasons):
    return {
        "id": str(row["id"]),
        "title": str(row.get("title") or ""),
        "artist": str(row.get("artist") or ""),
        "album": str(row.get("album") or ""),
        "duration": row.get("duration"),
        "year": row.get("year"),
        "reasons": reasons[:3],
    }


def _take(rows, size, artist_cap, reason):
    selected = []
    songs = set()
    artists_used = Counter()
    for row in rows:
        song = _song_key(row)
        artists = _artists(row.get("artist"))
        if not song or song in songs or any(artists_used[key] >= artist_cap for key in artists):
            continue
        selected.append(_public(row, reason(row)))
        songs.add(song)
        artists_used.update(artists)
        if len(selected) >= size:
            break
    return selected


def _listens(events, now):
    """Count a Plex receipt and its live milestone once, even after an upgrade."""
    plays = defaultdict(dict)
    receipts = defaultdict(set)
    milestones = defaultdict(list)
    exits = Counter()
    for event in events or ():
        tid = str(event.get("track_id") or event.get("id") or "")
        at = _number(event.get("viewed_at") or event.get("at"))
        if not tid or not 0 < at <= now:
            continue
        kind = event.get("kind") or HISTORY_KIND
        if kind == HISTORY_KIND:
            receipts[tid].add(at)
        elif kind in PLAYBACK_KINDS:
            milestones[tid].append(at)
            first = _number(event.get("first_listen_at"))
            if 0 < first <= at:
                milestones[tid].append(first)
            if kind in LISTEN_WEIGHTS:
                credit = completion_credit(event) if kind == "completed" else LISTEN_WEIGHTS[kind]
                plays[tid][at] = max(credit, plays[tid].get(at, 0))
            else:
                exits[tid] = max(exits[tid], at)
    for tid, timestamps in receipts.items():
        known = sorted(milestones[tid])
        for at in sorted(timestamps):
            index = bisect_left(known, at - MATCH_SECONDS)
            if index == len(known) or known[index] > at + MATCH_SECONDS:
                # History alone confirms a play, never a completion.
                plays[tid][at] = LISTEN_WEIGHTS["effective_listen"]
    return plays, exits


def _weekly_rank(recent, days, now, liked):
    # Count distinct Beijing listening days. A loop has diminishing value.
    by_day = defaultdict(list)
    for at, credit in recent.items():
        day = int((at + 8 * 3600) // DAY)
        by_day[day].append((.45 + credit) * .5 ** ((now - at) / (18 * DAY)))
    score = 0
    for weights in by_day.values():
        weights.sort(reverse=True)
        score += weights[0] + (.35 * weights[1] if len(weights) > 1 else 0)
    score += .65 * min(4, len(by_day) - 1) + .15 * liked
    if now - max(recent) <= 7 * DAY:
        score += .35
    reasons = [f"近{days}天播放{len(recent)}次"]
    if len(by_day) > 1:
        reasons.append(f"分布在{len(by_day)}天")
    finished = sum(value == LISTEN_WEIGHTS["completed"] for value in recent.values())
    if finished:
        reasons.append(f"听完{finished}次")
    return score, reasons


def _listening_mix(kind, valid, events, options, now, seed, behavior, feedback, previous_ids):
    weekly = kind == "weekly"
    days = (_integer(options.get("recent_days"), "近期窗口", 7, 90, 30) if weekly else
            _integer(options.get("stale_days"), "久未播放天数", 30, 3650, 180))
    cutoff = now - days * DAY
    plays, exits = _listens(events, now)
    favorites = daily_favorite_ids(valid, feedback=feedback)
    track_feedback = feedback.get("tracks") or {}
    avoided = {key for name, entry in (feedback.get("artists") or {}).items()
               if (entry or {}).get("value") == "avoid" for key in _artists(name)}
    blocked = set()
    previous = set()
    favorite_artists = set()
    candidates = []
    for row in valid:
        tid = str(row["id"])
        song = _song_key(row)
        artists = _artists(row["artist"])
        state = behavior.get(tid) or {}
        rating = _number(row.get("user_rating"), None)
        if (artists & avoided or (track_feedback.get(tid) or {}).get("value") == "avoid"
                or (rating is not None and 0 < rating <= 4)
                or (state.get("hard_avoid") and (not state.get("rating_avoid") or rating is None))
                or _number(state.get("cooldown_until")) > now):
            blocked.add(song)
            continue
        if tid in previous_ids:
            previous.add(song)
        liked = tid in favorites or (rating is None and state.get("rating_kind") == "high_rating")
        if liked:
            favorite_artists.update(artists)

        listens = plays.get(tid, {})
        count = int(_number(row.get("view_count")))
        # Plex may set lastViewedAt even for a skip. Never infer a replay
        # from the lifetime counter, or add a second play to detailed history.
        last = _number(row.get("last_viewed_at")) if count else 0
        for field in ("last_positive_at", "last_effective_at"):
            at = _number(state.get(field))
            if at <= now:
                last = max(last, at)
        if weekly:
            recent = {at: credit for at, credit in listens.items() if at >= cutoff}
            recent_exit = exits[tid] and exits[tid] >= cutoff
            if not recent and last and cutoff <= last <= now and not recent_exit:
                recent[last] = LISTEN_WEIGHTS["effective_listen"]
            if not recent or exits[tid] >= max(recent):
                continue
            score, reasons = _weekly_rank(recent, days, now, liked)
        else:
            last = max(last, max(listens, default=0))
            if max(last, exits[tid]) > cutoff:
                # A recently heard alternate release is the same song.
                blocked.add(song)
                continue
            if not last:
                continue
            gap = int((now - last) / DAY)
            count = max(1, count, len(listens))
            reasons = [f"{gap}天未听", f"曾播放{count}次"]
            if liked:
                reasons.append("喜欢或高评分")
            score = 2 * liked + 1.3 * math.log2(min(8, count))
            score += .4 * min(1, (gap - days) / 365) + _tie(seed, tid)
        candidates.append(dict(row, _song=song, _score=score, _reasons=reasons))

    ranked = [row for row in candidates if row["_song"] not in blocked]
    if not weekly:
        for row in ranked:
            if _artists(row["artist"]) & favorite_artists:
                row["_score"] += .45
            if row["_song"] in previous:
                # Greater than the weekly shuffle, about the weight of a second play.
                row["_score"] -= 1.25
    ranked.sort(key=lambda row: (-row["_score"], -_tie(seed, row["id"])))
    return ranked


def select_smart_mix(kind, tracks, events, options, now, seed, *,
                     behavior=None, feedback=None, previous_ids=()):
    if kind not in KINDS:
        raise ValueError("未知智能歌单类型")
    options = dict(options or {})
    size = _integer(options.get("size"), "歌单数量", 10, 100, 30)
    artist_cap = _integer(options.get("artist_cap"), "单歌手上限", 1, 5, 3 if kind == "weekly" else 2)
    valid = [dict(row) for row in tracks or [] if _valid(row)]
    childrens_excluded = sum(
        str(row.get("id", "")).isdigit() and is_childrens_track(row)
        for row in tracks or []
    )

    if kind in ("weekly", "time_capsule"):
        candidates = _listening_mix(
            kind, valid, events, options, now, seed, behavior or {}, feedback or {}, set(previous_ids),
        )
        items = _take(candidates, size, artist_cap, lambda row: row["_reasons"])

    elif kind == "recent_additions":
        added_days = _integer(options.get("added_days"), "最近入库天数", 1, 3650, 90)
        candidates = [
            row for row in valid
            if _number(row.get("added_at")) > 0 and 0 <= now - _number(row.get("added_at")) <= added_days * DAY
        ]
        candidates.sort(key=lambda row: (-_number(row.get("added_at")), -_number(row.get("user_rating")), -_tie(seed, row["id"])))
        items = _take(candidates, size, artist_cap, lambda row: ["最近加入曲库", "优先较新的专辑歌曲"])

    else:
        year_min = _integer(options.get("year_min"), "起始年份", 1000, 3000, 1000) if options.get("year_min") not in (None, "") else None
        year_max = _integer(options.get("year_max"), "结束年份", 1000, 3000, 3000) if options.get("year_max") not in (None, "") else None
        if year_min is not None and year_max is not None and year_min > year_max:
            raise ValueError("起始年份不能晚于结束年份")
        min_rating = _number(options.get("min_rating"), 0)
        max_play_count = _number(options.get("max_play_count"), float("inf")) if options.get("max_play_count") not in (None, "") else float("inf")
        if not 0 <= min_rating <= 10:
            raise ValueError("最低评分必须在0到10之间")
        raw_genres = options.get("genres") or []
        if isinstance(raw_genres, str):
            raw_genres = re.split(r"[,，、]", raw_genres)
        wanted_genres = {_normal(value) for value in raw_genres if _normal(value)}
        added_days = _integer(options.get("added_days"), "最近入库天数", 1, 3650, 3650) if options.get("added_days") not in (None, "") else None
        stale_days = _integer(options.get("stale_days"), "久未播放天数", 1, 3650, 1) if options.get("stale_days") not in (None, "") else None
        candidates = []
        for row in valid:
            year = int(_number(row.get("year")))
            if year_min is not None and (not year or year < year_min):
                continue
            if year_max is not None and (not year or year > year_max):
                continue
            if _number(row.get("user_rating")) < min_rating or _number(row.get("view_count")) > max_play_count:
                continue
            if wanted_genres and not (_genres(row) & wanted_genres):
                continue
            if added_days is not None and not (0 <= now - _number(row.get("added_at"), -1) <= added_days * DAY):
                continue
            if stale_days is not None:
                last = _number(row.get("last_viewed_at"))
                if not last or now - last < stale_days * DAY:
                    continue
            candidates.append(row)
        sort_by = str(options.get("sort_by") or "random")
        sorters = {
            "random": lambda row: (-_tie(seed, row["id"]),),
            "rating": lambda row: (-_number(row.get("user_rating")), -_tie(seed, row["id"])),
            "play_count": lambda row: (-_number(row.get("view_count")), -_tie(seed, row["id"])),
            "added": lambda row: (-_number(row.get("added_at")), -_tie(seed, row["id"])),
            "last_played": lambda row: (-_number(row.get("last_viewed_at")), -_tie(seed, row["id"])),
        }
        if sort_by not in sorters:
            raise ValueError("自定义排序方式无效")
        candidates.sort(key=sorters[sort_by])
        items = _take(candidates, size, artist_cap, lambda row: ["符合自定义筛选", "已执行去重和歌手上限"])

    return {
        "kind": kind,
        "title": TITLES[kind],
        "items": items,
        "stats": {"library_count": len(tracks or []), "eligible_count": len(valid), "childrens_excluded_count": childrens_excluded, "selected": len(items), "requested": size},
        "warnings": [] if len(items) >= size else [f"符合条件的歌曲只有{len(items)}首，没有用重复歌曲凑数。"],
        "options": options,
    }
