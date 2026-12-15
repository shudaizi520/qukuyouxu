"""Neutral Plex-history receipts; no preference scores or playback-session writes."""
from collections import defaultdict
import hashlib
import json
import math

HISTORY_KIND = "history_play"
PLAYBACK_KINDS = frozenset({"completed", "substantial_listen", "effective_listen", "confirmed_skip",
                            "observed_skip", "late_exit"})
# Plex history timestamps are whole seconds; live delivery uses fractional seconds.
MATCH_SECONDS = 2.0


def same_scope(left, right):
    return all(not left.get(k) or not right.get(k) or left[k] == right[k]
               for k in ("machine", "library_id"))


def history_event(row, scope, now, max_age):
    try:
        at = float(row.get("viewed_at"))
    except (TypeError, ValueError, OverflowError):
        return None
    tid = str(row.get("id") or "")
    if not tid.isdigit() or not math.isfinite(at) or not 0 <= now - at <= max_age:
        return None
    identity = str(row.get("history_key") or "") or f"{tid}:{int(at)}:{row.get('account_id', '')}"
    key = "history:" + hashlib.sha256(f"{scope}\0{identity}".encode()).hexdigest()
    fallback = "history:" + hashlib.sha256(
        f"{scope}\0{tid}:{int(at)}:{row.get('account_id', '')}".encode()).hexdigest()
    return {"event_key": key, "track_id": tid, "kind": HISTORY_KIND, "value": 0.0,
            "at": at, "progress": None, "duration": None, "history_scope": scope,
            "history_key": str(row.get("history_key") or ""),
            "history_device_id": str(row.get("device_id") or ""),
            "history_fallback": fallback, "machine": str(row.get("machine") or ""),
            "library_id": str(row.get("library_id") or "")}


def reconcile(db, profile_id, events, scope, now, max_age, event_values):
    """Atomically link an unambiguous live outcome or insert a neutral receipt."""
    existing = db.execute(
        "SELECT id,event_key,track_id,kind,at,payload FROM behavior_event "
        "WHERE profile_id=? AND at>=?", (profile_id, now - max_age),
    ).fetchall()
    known = set()
    legacy = {}
    live = defaultdict(list)
    for pk, key, tid, kind, at, payload in existing:
        extra = json.loads(payload or "{}")
        known.add(key)
        if extra.get("history_receipt"):
            known.add(extra["history_receipt"])
        if extra.get("history_fallback"):
            known.add(extra["history_fallback"])
            if extra["history_fallback"] in (key, extra.get("history_receipt")):
                legacy[extra["history_fallback"]] = (pk, kind, extra)
        if kind in PLAYBACK_KINDS and not extra.get("history_receipt"):
            live[tid].append((pk, at, extra))
    inserted = matched = 0
    for raw in events:
        row = history_event(raw, scope, now, max_age)
        if row is None or row["event_key"] in known:
            continue
        old = legacy.pop(row["history_fallback"], None) if row["history_key"] else None
        if old:
            pk, kind, extra = old
            if kind == HISTORY_KIND:
                extra.update({k: v for k, v in row.items() if k.startswith("history_")})
                db.execute("UPDATE behavior_event SET event_key=?,payload=? WHERE id=? AND profile_id=?",
                           (row["event_key"], json.dumps(extra), pk, profile_id))
            else:
                extra["history_receipt"] = row["event_key"]
                db.execute("UPDATE behavior_event SET payload=? WHERE id=? AND profile_id=?",
                           (json.dumps(extra), pk, profile_id))
            known.add(row["event_key"])
            continue
        matches = [r for r in live[row["track_id"]]
                   if min(abs(r[1] - row["at"]), abs(r[2].get("first_listen_at", r[1]) - row["at"])) <= MATCH_SECONDS
                   and same_scope(r[2], row)
                   and (not r[2].get("history_scope") or r[2]["history_scope"] == scope)]
        if len(matches) == 1:
            pk, at, extra = matches[0]
            extra = dict(extra, history_receipt=row["event_key"], history_scope=scope,
                         history_fallback=row["history_fallback"])
            db.execute("UPDATE behavior_event SET payload=? WHERE id=? AND profile_id=?",
                       (json.dumps(extra), pk, profile_id))
            live[row["track_id"]].remove(matches[0])
            matched += 1
        else:
            db.execute(
                "INSERT OR IGNORE INTO behavior_event(profile_id,event_key,track_id,kind,"
                "value,at,progress,duration,player_id,playback_id,payload) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)", (profile_id, *event_values(row)),
            )
            inserted += 1
        known.add(row["event_key"])
        known.add(row["history_fallback"])
    return {"inserted": inserted, "matched": matched}


def merge_late_receipt(db, profile_id, event):
    """A late real outcome supersedes one neutral receipt, never another outcome."""
    if event.get("kind") not in PLAYBACK_KINDS:
        return
    at = float(event["at"])
    rows = db.execute(
        "SELECT id,event_key,payload FROM behavior_event WHERE profile_id=? "
        "AND track_id=? AND kind=? AND at BETWEEN ? AND ?",
        (profile_id, str(event["track_id"]), HISTORY_KIND, at - MATCH_SECONDS, at + MATCH_SECONDS),
    ).fetchall()
    rows = [r for r in rows if same_scope(json.loads(r[2] or "{}"), event)]
    if len(rows) != 1:
        return
    pk, key, payload = rows[0]
    extra = json.loads(payload or "{}")
    target = db.execute("SELECT id,payload FROM behavior_event WHERE profile_id=? AND event_key=?",
                        (profile_id, event["event_key"])).fetchone()
    current = json.loads(target[1] or "{}")
    current.update(history_receipt=key, history_scope=extra.get("history_scope", ""),
                   history_fallback=extra.get("history_fallback", ""))
    db.execute("UPDATE behavior_event SET payload=? WHERE id=? AND profile_id=?",
               (json.dumps(current), target[0], profile_id))
    db.execute("DELETE FROM behavior_event WHERE id=? AND profile_id=?", (pk, profile_id))


def sync_history_receipts(engine, plan, state):
    store = engine.store
    base = getattr(store, "base", store)
    profile = str(getattr(store, "profile_id", "") or "")
    if not profile or not hasattr(base, "_db"):
        return
    if (store.get("product_settings", {}) or {}).get("behavior_enabled", True) is False:
        return
    if not state or state.get("verification_version") != 2:
        return
    if not (plan.get("stats") or {}).get("plex_history_account_scoped"):
        return
    section = str((store.get("settings") or {}).get("section") or "")
    account = str(state.get("account_id") or "")
    if not section.isdigit() or not account.isdigit():
        return
    scope = f"{engine.daily_scope()}:{section}:{account}"
    if state.get("scope") != scope or str(state.get("section")) != section:
        return
    events = state.get("events") or []
    if any(str(row.get("account_id") or "") != account for row in events):
        return
    from .behavior_store import BehaviorRepository
    now = (plan.get("_v2_state") or {}).get("diagnostics", {}).get("created_at") or plan.get("created_at")
    if now is not None:
        from .connection_scope import stable_library_identity
        _, machine, _ = stable_library_identity(store)
        events = [dict(row, machine=machine, library_id=section) for row in events]
        BehaviorRepository(base).reconcile_history(profile, events, scope, float(now))
