"""Read-only projection of old Plex scrobbles for the daily recommender."""
from collections import Counter, defaultdict
from bisect import bisect_left

from .history_learning import MATCH_SECONDS
from .playback_learning import COMPLETION_RATIO, LISTEN_WEIGHTS
from .preference_model import POSITIVE_HALF_LIFE, materialize_track_state


def completion_credit(event):
    # A missing start or progress is evidence of listening, never a skip.
    progress = event.get("progress") or 0
    if progress >= COMPLETION_RATIO:
        return LISTEN_WEIGHTS["completed"]
    return LISTEN_WEIGHTS["substantial_listen" if progress >= .8 else "effective_listen"]


def calibrated_preferences(behavior, user, events, now):
    """Discount only the surviving contribution of uncertain completions.

    Do not rebuild aggregates: those also contain ratings, confirmed listens
    and evidence older than the retained event log.
    """
    adjusted = dict(behavior)
    discount = Counter()
    uncertain = {}
    counts = Counter()
    last_strong = Counter()
    weak_latest = {}
    calibrated = 0
    for e in events:
        at = e.get("at")
        if not at or at > now:
            continue
        counts[at] += 1
        tid = str(e.get("track_id") or "")
        if e.get("kind") == "substantial_listen":
            last_strong[tid] = max(last_strong[tid], at)
        if e.get("kind") != "completed":
            continue
        credit = completion_credit(e)
        if credit >= LISTEN_WEIGHTS["substantial_listen"]:
            last_strong[tid] = max(last_strong[tid], at)
        if credit >= 1:
            continue
        calibrated += 1
        uncertain[at] = (e, credit)
        excess = max(0, (e.get("value") or 1) - credit)
        discount[tid] += excess * .5 ** ((now - at) / POSITIVE_HALF_LIFE)
        if credit < LISTEN_WEIGHTS["substantial_listen"] and behavior.get(tid, {}).get("last_positive_at") == at:
            weak_latest[tid] = at

    for tid, amount in discount.items():
        if tid not in adjusted:
            continue
        state = materialize_track_state(adjusted[tid], now)
        if tid in weak_latest:
            state["last_positive_at"] = last_strong[tid]
            state["last_effective_at"] = max(state.get("last_effective_at") or 0, weak_latest[tid])
        state["positive_evidence"] = max(0, state["positive_evidence"] - amount)
        state = materialize_track_state(state, now)
        state.update(score=state["affinity"] - .20 * state["fatigue"],
                     long_term_score=state["affinity"], positive=int(state["positive_evidence"] > 0),
                     recent_positive=int(state["positive_evidence"] > 0))
        adjusted[tid] = state

    # Old discovery samples sometimes retained only a timestamp. Require an
    # exact, unique match within this profile, including any available IDs.
    outcomes = list(user.get("discovery_outcomes") or [])
    changed = 0
    for index, row in enumerate(outcomes):
        if not isinstance(row, dict):
            continue
        at = row.get("at")
        if not row.get("completed") or at not in uncertain or counts[at] != 1:
            continue
        e, credit = uncertain[at]
        if any(row.get(k) and row[k] != e.get(k) for k in ("track_id", "playback_id")):
            continue
        outcomes[index] = dict(row, completed=False, credit=credit)
        changed += 1
    projected = dict(user, discovery_outcomes=outcomes) if changed else user
    return adjusted, projected, {"calibrated_listens": calibrated, "calibrated_outcomes": changed}


def mark_weak_history(history, events):
    """Keep repeat protection without promoting a partial Plex receipt to a seed."""
    weak = defaultdict(list)
    for e in events:
        if not e.get("at"):
            continue
        if e.get("kind") == "effective_listen" or (
            e.get("kind") == "completed" and completion_credit(e) < LISTEN_WEIGHTS["substantial_listen"]
        ):
            weak[str(e["track_id"])].append(e["at"])
    for times in weak.values():
        times.sort()
    result = []
    covered = set()
    for row in history:
        tid = str(row.get("id"))
        times = weak.get(tid)
        at = row.get("viewed_at")
        if times and at:
            index = bisect_left(times, at - MATCH_SECONDS)
            if index < len(times) and times[index] <= at + MATCH_SECONDS:
                row = dict(row, kind="effective_listen")
                if abs(times[-1] - at) <= MATCH_SECONDS:
                    covered.add(tid)
        result.append(row)
    # The webhook can arrive before Plex history. Only the latest partial
    # play per track is needed for repeat protection.
    for tid, times in weak.items():
        if tid not in covered:
            result.append({"id": tid, "viewed_at": times[-1], "kind": "effective_listen"})
    return result
