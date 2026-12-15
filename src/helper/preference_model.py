"""Decay-aware playback preference model with reversible skip evidence."""
from __future__ import annotations

import math

from .playback_learning import LISTEN_WEIGHTS


DAY = 86400.0
POSITIVE_HALF_LIFE = 180 * DAY
SKIP_HALF_LIFE = 60 * DAY
FATIGUE_HALF_LIFE = 7 * DAY
DAILY_SKIP_CAP = 0.60
DISCOVERY_BUCKETS = ("新鲜发现", "跨口味探索")


def mark_discovery(evidence_rows, published, now):
    """Attribute the outcome of the previous track, not the incoming play signal."""
    published_at = _number(published.get("published_at"))
    if not evidence_rows or now < published_at:
        return
    ids = {str(row.get("id")) for row in published.get("items") or []
           if isinstance(row, dict) and row.get("bucket") in DISCOVERY_BUCKETS}
    for event in evidence_rows:
        if str(event.get("track_id")) in ids:
            event["discovery"] = True
            event["discovery_batch"] = str(published.get("plan_id") or published_at)


def _number(value, default=0.0) -> float:
    try:
        number = float(value)
        return number if math.isfinite(number) else float(default)
    except (TypeError, ValueError, OverflowError):
        return float(default)


def _decay(value: float, elapsed: float, half_life: float) -> float:
    if value <= 0 or elapsed <= 0:
        return max(0.0, value)
    return value * math.pow(0.5, elapsed / half_life)


def personal_skip_multiplier(user: dict) -> float:
    valid = int(_number((user or {}).get("valid_outcomes")))
    if valid < 30:
        return 1.0
    rate = _number((user or {}).get("skip_outcomes")) / max(1, valid)
    return max(0.7, min(1.3, 1.25 - rate))


def cooldown_days(value: float) -> int:
    value = max(0.0, _number(value))
    if value < 0.25:
        return 0
    if value < 0.60:
        return 1
    if value < 1.20:
        return 7
    if value < 2.00:
        return 30
    if value < 3.00:
        return 90
    return 180


def materialize_track_state(state: dict, now: float) -> dict:
    now = float(now)
    current = dict(state or {})
    updated_at = _number(current.get("updated_at"), now)
    elapsed = max(0.0, now - updated_at)
    positive = _decay(_number(current.get("positive_evidence")), elapsed, POSITIVE_HALF_LIFE)
    skip = _decay(_number(current.get("skip_evidence")), elapsed, SKIP_HALF_LIFE)
    fatigue = _decay(_number(current.get("fatigue")), elapsed, FATIGUE_HALF_LIFE)
    probability = (1.0 + positive) / (2.0 + positive + skip)
    confidence = 1.0 - math.exp(-(positive + skip) / 3.0)
    affinity = (probability - 0.5) * 2.0 * confidence
    current.update(
        positive_evidence=positive,
        skip_evidence=skip,
        fatigue=fatigue,
        affinity=-1.0 if current.get("hard_avoid") else affinity,
        confidence=confidence,
        cooldown_until=max(0.0, _number(current.get("cooldown_until"))),
        hard_avoid=bool(current.get("hard_avoid")),
        last_event=_number(current.get("last_event")),
        updated_at=now,
    )
    return current


def _refresh_scores(state: dict, now: float) -> dict:
    # Values are already materialized at ``now``; this only derives public scores.
    state = dict(state)
    state["updated_at"] = float(now)
    return materialize_track_state(state, now)


def apply_evidence(track_state: dict, user_state: dict, evidence: dict,
                   now: float, *, previous_listen=None) -> tuple[dict, dict]:
    now = float(now)
    track = materialize_track_state(track_state, now)
    user = dict(user_state or {})
    user.setdefault("valid_outcomes", 0)
    user.setdefault("skip_outcomes", 0)
    kind = str((evidence or {}).get("kind") or "")
    value = max(0.0, abs(_number((evidence or {}).get("value"))))
    track["last_event"] = now

    if kind in ("confirmed_skip", "observed_skip"):
        if kind == "confirmed_skip":
            user["valid_outcomes"] = int(user["valid_outcomes"]) + 1
            user["skip_outcomes"] = int(user["skip_outcomes"]) + 1
        day_key = int(now // DAY)
        already = _number(track.get("skip_day_amount")) if track.get("skip_day") == day_key else 0.0
        multiplier = personal_skip_multiplier(user_state or {}) if kind == "confirmed_skip" else 1.0
        amount = min(value * multiplier, max(0.0, DAILY_SKIP_CAP - already))
        track["skip_day"] = day_key
        track["skip_day_amount"] = already + amount
        track["skip_evidence"] += amount
        track["fatigue"] += amount
        desired = cooldown_days(track["skip_evidence"]) * DAY
        remaining = max(0.0, track["cooldown_until"] - now)
        if desired > remaining:
            track["cooldown_until"] = now + desired
    elif kind == "late_exit":
        user["valid_outcomes"] = int(user["valid_outcomes"]) + 1
        track["fatigue"] += value or 0.10
    elif kind in LISTEN_WEIGHTS:
        positive = value or LISTEN_WEIGHTS[kind]
        if previous_listen:
            # The earlier credit has already decayed along with the rest of the track.
            positive -= _decay(previous_listen["value"], now - previous_listen["at"], POSITIVE_HALF_LIFE)
        else:
            user["valid_outcomes"] = int(user["valid_outcomes"]) + 1
        track["positive_evidence"] += positive
        if kind == "effective_listen":
            track["last_effective_at"] = now
        else:
            track["last_positive_at"] = now
        if kind == "completed":
            track["skip_evidence"] *= 0.5
            track["fatigue"] *= 0.5
            track["cooldown_until"] = now + cooldown_days(track["skip_evidence"]) * DAY
    elif kind == "explicit_like":
        track["positive_evidence"] += max(2.0, value)
        track["skip_evidence"] = 0.0
        track["fatigue"] = 0.0
        track["cooldown_until"] = 0.0
        track["hard_avoid"] = False
        track["rating_avoid"] = False
    elif kind == "explicit_avoid":
        track["hard_avoid"] = True
        track["rating_avoid"] = False
        track["skip_evidence"] = max(3.0, track["skip_evidence"])
    elif kind in ("low_rating", "high_rating", "neutral_rating"):
        # A rating is reversible. Never manufacture skips or erase a manual block.
        manual = track["hard_avoid"] and not track.get("rating_avoid")
        track["rating_avoid"] = kind == "low_rating" and not manual
        track["hard_avoid"] = manual or track["rating_avoid"]
        track["rating_kind"] = kind
        track["rating_revision"] = int(track.get("rating_revision", 0)) + 1
        if kind == "high_rating" and not manual:
            track.update(skip_evidence=0.0, fatigue=0.0, cooldown_until=0.0)

    batch = (evidence or {}).get("discovery_batch")
    previous = track.get("last_discovery_batch")
    if previous and kind == "completed":
        # Replays after the playlist rotates still belong to the original exposure.
        outcomes = [dict(row) for row in user.get("discovery_outcomes", [])]
        for row in reversed(outcomes):
            if row.get("batch") == previous and row.get("track_id") == evidence.get("track_id"):
                if row["completed"] and 6 * 3600 <= now - row["at"] <= 7 * DAY:
                    row["replayed"] = True
                break
        user["discovery_outcomes"] = outcomes

    if previous_listen and evidence.get("discovery"):
        outcomes = [dict(row) for row in user.get("discovery_outcomes", [])]
        for row in reversed(outcomes):
            if row.get("playback_id") == evidence["playback_id"]:
                row.update(completed=kind == "completed", credit=LISTEN_WEIGHTS[kind], at=now)
                if kind == "completed":
                    user["discovery_completed"] = int(_number(user.get("discovery_completed"))) + 1
                break
        user["discovery_outcomes"] = outcomes
    elif (evidence or {}).get("discovery") and (not batch or batch != previous) and (
        kind in LISTEN_WEIGHTS or kind in ("confirmed_skip", "late_exit")
    ):
        user["discovery_valid"] = int(_number(user.get("discovery_valid"))) + 1
        user.setdefault("discovery_completed", 0)
        if kind == "completed":
            user["discovery_completed"] = int(_number(user.get("discovery_completed"))) + 1
        if kind == "confirmed_skip" and _number((evidence or {}).get("progress"), 1.0) < 0.20:
            user["discovery_early_skips"] = int(_number(user.get("discovery_early_skips"))) + 1
        outcomes = [
            dict(row) for row in (user.get("discovery_outcomes") or [])
            if isinstance(row, dict)
        ]
        outcomes.append({
            "at": _number((evidence or {}).get("at"), now),
            "completed": kind == "completed",
            "credit": LISTEN_WEIGHTS.get(kind, 0.0),
            "early_skip": (
                kind == "confirmed_skip"
                and _number((evidence or {}).get("progress"), 1.0) < 0.20
            ),
        })
        if evidence.get("playback_id"):
            outcomes[-1]["playback_id"] = evidence["playback_id"]
        if batch:
            track["last_discovery_batch"] = batch
            outcomes[-1].update(batch=batch, track_id=evidence.get("track_id"))
        user["discovery_outcomes"] = outcomes[-60:]

    user["updated_at"] = now
    track = _refresh_scores(track, now)
    return track, user
