"""Indexed, profile-scoped playback evidence stored in the app database."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from .scoped_store import validate_profile_id


EVENT_MAX_AGE = 180 * 86400
EVENT_LIMIT = 20_000
_EVENT_COLUMNS = (
    "event_key",
    "track_id",
    "kind",
    "value",
    "at",
    "progress",
    "duration",
    "player_id",
    "playback_id",
)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def ensure_behavior_schema(db) -> None:
    db.execute(
        """CREATE TABLE IF NOT EXISTS behavior_event (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            profile_id TEXT NOT NULL,
            event_key TEXT NOT NULL,
            track_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            value REAL NOT NULL,
            at REAL NOT NULL,
            progress REAL,
            duration REAL,
            player_id TEXT NOT NULL DEFAULT '',
            playback_id TEXT NOT NULL DEFAULT '',
            payload TEXT NOT NULL DEFAULT '{}',
            UNIQUE(profile_id, event_key)
        )"""
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS behavior_event_profile_at "
        "ON behavior_event(profile_id, at DESC)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS behavior_event_profile_track "
        "ON behavior_event(profile_id, track_id, at DESC)"
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS behavior_track_state (
            profile_id TEXT NOT NULL,
            track_id TEXT NOT NULL,
            state TEXT NOT NULL,
            PRIMARY KEY(profile_id, track_id)
        )"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS behavior_user_state (
            profile_id TEXT PRIMARY KEY,
            state TEXT NOT NULL
        )"""
    )


def delete_profile_rows(db, profile_id: str) -> None:
    """Delete one validated profile's V2 learning rows in the caller's transaction."""
    profile_id = validate_profile_id(profile_id)
    for table in ("behavior_event", "behavior_track_state", "behavior_user_state"):
        db.execute(f"DELETE FROM {table} WHERE profile_id=?", (profile_id,))


def _track_state(db, profile_id, track_id, raw):
    """Recognize old low-rating blocks only while their origin is verifiable."""
    state = json.loads(raw) if raw else {}
    if state.get("hard_avoid") and "rating_avoid" not in state:
        kinds = {row[0] for row in db.execute(
            """SELECT DISTINCT kind FROM behavior_event
               WHERE profile_id=? AND track_id=? AND kind IN
               ('low_rating','explicit_avoid','confirmed_skip','observed_skip')""",
            (profile_id, track_id),
        )}
        if "low_rating" in kinds and "explicit_avoid" not in kinds:
            state.update(rating_kind="low_rating", rating_avoid=True)
            # The former low-rating reducer injected three skips artificially.
            if kinds == {"low_rating"}:
                state["skip_evidence"] = 0.0
    return state


def _promote_listen(db, profile_id, event):
    """Replace the weaker milestone, keeping the original discovery and history link."""
    from .playback_learning import LISTEN_WEIGHTS

    if event["kind"] not in LISTEN_WEIGHTS or not event.get("playback_id"):
        return None
    row = db.execute(
        """SELECT kind,value,at,payload FROM behavior_event
           WHERE profile_id=? AND event_key=? AND track_id=? AND playback_id=?""",
        (profile_id, event["event_key"], event["track_id"], event["playback_id"]),
    ).fetchone()
    if not row or row[0] not in LISTEN_WEIGHTS or event["value"] <= row[1] or event["at"] < row[2]:
        return None
    payload = json.loads(row[3])
    payload.setdefault("first_listen_at", row[2])
    db.execute(
        """UPDATE behavior_event SET kind=?,value=?,at=?,progress=?,duration=?,payload=?
           WHERE profile_id=? AND event_key=?""",
        (event["kind"], event["value"], event["at"], event["progress"], event["duration"],
         _json(payload), profile_id, event["event_key"]),
    )
    return {"value": row[1], "at": row[2], "payload": payload}


class BehaviorRepository:
    def __init__(self, base_store):
        self.store = getattr(base_store, "base", base_store)
        self._event_limit = EVENT_LIMIT

    @staticmethod
    def _profile(profile_id: str) -> str:
        return validate_profile_id(profile_id)

    @staticmethod
    def _event_values(event: dict) -> tuple:
        extras = {key: value for key, value in event.items() if key not in _EVENT_COLUMNS}
        return (
            str(event.get("event_key") or ""),
            str(event.get("track_id") or ""),
            str(event.get("kind") or ""),
            float(event.get("value") or 0.0),
            float(event.get("at") or 0.0),
            _optional_float(event.get("progress")),
            _optional_float(event.get("duration")),
            str(event.get("player_id") or ""),
            str(event.get("playback_id") or ""),
            _json(extras),
        )

    def append_event(self, profile_id: str, event: dict) -> bool:
        profile_id = self._profile(profile_id)
        values = self._event_values(event)
        if not values[0] or not values[1] or not values[2]:
            raise ValueError("播放行为缺少事件、歌曲或类型标识")
        with self.store.lock, self.store._db() as db:
            result = db.execute(
                """INSERT OR IGNORE INTO behavior_event (
                    profile_id, event_key, track_id, kind, value, at,
                    progress, duration, player_id, playback_id, payload
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (profile_id, *values),
            )
            return result.rowcount == 1

    def record_evidence(self, profile_id: str, event: dict, now: float) -> bool:
        """Append and reduce one event atomically so concurrent Webhooks cannot lose updates."""
        from .preference_model import apply_evidence

        profile_id = self._profile(profile_id)
        values = self._event_values(event)
        if not values[0] or not values[1] or not values[2]:
            raise ValueError("播放行为缺少事件、歌曲或类型标识")
        track_id = values[1]
        with self.store.lock, self.store._db() as db:
            result = db.execute(
                """INSERT OR IGNORE INTO behavior_event (
                    profile_id, event_key, track_id, kind, value, at,
                    progress, duration, player_id, playback_id, payload
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (profile_id, *values),
            )
            from .history_learning import merge_late_receipt
            previous_listen = None
            if result.rowcount == 1:
                merge_late_receipt(db, profile_id, event)
            else:
                previous_listen = _promote_listen(db, profile_id, event)
                if not previous_listen:
                    return False
                event = {key: event.get(key) for key in _EVENT_COLUMNS}
                event.update(previous_listen["payload"])
            track_row = db.execute(
                "SELECT state FROM behavior_track_state WHERE profile_id=? AND track_id=?",
                (profile_id, track_id),
            ).fetchone()
            user_row = db.execute(
                "SELECT state FROM behavior_user_state WHERE profile_id=?",
                (profile_id,),
            ).fetchone()
            track, user = apply_evidence(
                _track_state(db, profile_id, track_id, track_row[0] if track_row else None),
                json.loads(user_row[0]) if user_row else {},
                event,
                float(now),
                previous_listen=previous_listen,
            )
            db.execute(
                """INSERT INTO behavior_track_state(profile_id, track_id, state)
                   VALUES (?, ?, ?)
                   ON CONFLICT(profile_id, track_id) DO UPDATE SET state=excluded.state""",
                (profile_id, track_id, _json(track)),
            )
            db.execute(
                """INSERT INTO behavior_user_state(profile_id, state) VALUES (?, ?)
                   ON CONFLICT(profile_id) DO UPDATE SET state=excluded.state""",
                (profile_id, _json(user)),
            )
            return True

    def reconcile_history(self, profile_id: str, events: list[dict], scope: str, now: float) -> dict:
        from .history_learning import reconcile
        profile_id = self._profile(profile_id)
        with self.store.lock, self.store._db() as db:
            db.execute("BEGIN IMMEDIATE")
            result = reconcile(db, profile_id, events, scope, float(now),
                               EVENT_MAX_AGE, self._event_values)
        self.prune(profile_id, now)
        return result

    def prune(self, profile_id: str, now: float) -> None:
        profile_id = self._profile(profile_id)
        cutoff = float(now) - EVENT_MAX_AGE
        with self.store.lock, self.store._db() as db:
            db.execute(
                "DELETE FROM behavior_event WHERE profile_id=? AND at<?",
                (profile_id, cutoff),
            )
            db.execute(
                """DELETE FROM behavior_event
                   WHERE profile_id=? AND id NOT IN (
                       SELECT id FROM behavior_event WHERE profile_id=?
                       ORDER BY at DESC, id DESC LIMIT ?
                   )""",
                (profile_id, profile_id, int(self._event_limit)),
            )

    def list_events(self, profile_id: str, now: float, limit: int = EVENT_LIMIT) -> list[dict]:
        profile_id = self._profile(profile_id)
        cutoff = float(now) - EVENT_MAX_AGE
        safe_limit = max(0, min(int(limit), int(self._event_limit)))
        with self.store.lock, self.store._db() as db:
            rows = db.execute(
                """SELECT event_key, track_id, kind, value, at, progress,
                          duration, player_id, playback_id, payload
                   FROM behavior_event
                   WHERE profile_id=? AND at>=? AND at<=?
                   ORDER BY at DESC, id DESC LIMIT ?""",
                (profile_id, cutoff, float(now), safe_limit),
            ).fetchall()
        return [_event_dict(row) for row in rows]

    def event_stats(self, profile_id: str, now: float) -> dict:
        """Return bounded counters without loading and decoding every event."""
        profile_id = self._profile(profile_id)
        cutoff = float(now) - EVENT_MAX_AGE
        with self.store.lock, self.store._db() as db:
            row = db.execute(
                """SELECT COUNT(*), MAX(at) FROM behavior_event
                   WHERE profile_id=? AND at>=? AND at<=?""",
                (profile_id, cutoff, float(now)),
            ).fetchone()
        return {
            "count": int((row or (0, None))[0] or 0),
            "last_at": (row or (0, None))[1],
        }

    def summary(self, profile_id: str, now: float) -> dict:
        """Aggregate learned-track counters without decoding state rows in Python."""
        profile_id = self._profile(profile_id)
        with self.store.lock, self.store._db() as db:
            row = db.execute(
                """SELECT COUNT(*),
                          COALESCE(SUM(CASE
                              WHEN typeof(affinity) IN ('integer','real')
                                   AND affinity > 0 THEN 1 ELSE 0 END), 0),
                          COALESCE(SUM(CASE
                              WHEN typeof(cooldown_until) IN ('integer','real')
                                   AND cooldown_until > ? THEN 1 ELSE 0 END), 0)
                   FROM (
                       SELECT CASE WHEN json_valid(state)
                                   THEN COALESCE(json_extract(state, '$.affinity'),
                                                 json_extract(state, '$.score')) END AS affinity,
                              CASE WHEN json_valid(state)
                                   THEN json_extract(state, '$.cooldown_until') END AS cooldown_until
                       FROM behavior_track_state
                       WHERE profile_id=?
                   )""",
                (float(now), profile_id),
            ).fetchone()
        return {
            "learned_tracks": int((row or (0, 0, 0))[0] or 0),
            "preferred_tracks": int((row or (0, 0, 0))[1] or 0),
            "cooled_tracks": int((row or (0, 0, 0))[2] or 0),
        }

    def load_track_state(self, profile_id: str, track_id: str) -> dict:
        profile_id = self._profile(profile_id)
        with self.store.lock, self.store._db() as db:
            row = db.execute(
                "SELECT state FROM behavior_track_state WHERE profile_id=? AND track_id=?",
                (profile_id, str(track_id)),
            ).fetchone()
            return _track_state(db, profile_id, track_id, row[0] if row else None)

    def load_track_states(self, profile_id: str) -> dict[str, dict]:
        profile_id = self._profile(profile_id)
        with self.store.lock, self.store._db() as db:
            rows = db.execute(
                "SELECT track_id, state FROM behavior_track_state WHERE profile_id=?",
                (profile_id,),
            ).fetchall()
            return {tid: _track_state(db, profile_id, tid, raw) for tid, raw in rows}

    def save_track_state(self, profile_id: str, track_id: str, state: dict) -> None:
        profile_id = self._profile(profile_id)
        with self.store.lock, self.store._db() as db:
            db.execute(
                """INSERT INTO behavior_track_state(profile_id, track_id, state)
                   VALUES (?, ?, ?)
                   ON CONFLICT(profile_id, track_id) DO UPDATE SET state=excluded.state""",
                (profile_id, str(track_id), _json(dict(state or {}))),
            )

    def load_user_state(self, profile_id: str) -> dict:
        profile_id = self._profile(profile_id)
        with self.store.lock, self.store._db() as db:
            row = db.execute(
                "SELECT state FROM behavior_user_state WHERE profile_id=?",
                (profile_id,),
            ).fetchone()
        return json.loads(row[0]) if row else {}

    def save_user_state(self, profile_id: str, state: dict) -> None:
        profile_id = self._profile(profile_id)
        with self.store.lock, self.store._db() as db:
            db.execute(
                """INSERT INTO behavior_user_state(profile_id, state) VALUES (?, ?)
                   ON CONFLICT(profile_id) DO UPDATE SET state=excluded.state""",
                (profile_id, _json(dict(state or {}))),
            )

    def migrate_profile(self, profile_id: str, legacy_events: list[dict], now: float) -> dict:
        profile_id = self._profile(profile_id)
        marker_key = f"profile:{profile_id}:behavior_v2_migration"
        inserted = 0
        with self.store.lock, self.store._db() as db:
            marker = db.execute("SELECT v FROM state WHERE k=?", (marker_key,)).fetchone()
            marker_value = (json.loads(marker[0]) or {}) if marker else {}
            if marker_value.get("complete"):
                return {
                    "inserted": 0,
                    "already_complete": True,
                    "needs_rebuild": not marker_value.get("aggregates_complete", False),
                }
            for index, original in enumerate(legacy_events or []):
                event = dict(original or {})
                track_id = str(event.get("track_id") or event.get("rating_key") or "")
                kind = str(event.get("kind") or event.get("event") or "legacy")
                if not track_id:
                    continue
                at = float(event.get("at") or event.get("time") or now)
                value = float(event.get("value") or 0.0)
                if value < 0 and "explicit" not in kind and "rating" not in kind:
                    value = -min(abs(value), 0.30)
                raw_key = f"{profile_id}\0{track_id}\0{kind}\0{at:.6f}\0{index}"
                event.update(
                    event_key="legacy:" + hashlib.sha256(raw_key.encode("utf-8")).hexdigest(),
                    track_id=track_id,
                    kind=kind,
                    value=value,
                    at=at,
                )
                result = db.execute(
                    """INSERT OR IGNORE INTO behavior_event (
                        profile_id, event_key, track_id, kind, value, at,
                        progress, duration, player_id, playback_id, payload
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (profile_id, *self._event_values(event)),
                )
                inserted += max(0, result.rowcount)
            db.execute(
                "INSERT INTO state(k,v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (marker_key, _json({
                    "complete": True,
                    "aggregates_complete": False,
                    "at": float(now),
                    "inserted": inserted,
                })),
            )
        return {"inserted": inserted, "already_complete": False, "needs_rebuild": True}

    def rebuild_aggregates(self, profile_id: str, now: float) -> None:
        """Rebuild one profile after migration and mark it complete atomically."""
        from .preference_model import apply_evidence

        profile_id = self._profile(profile_id)
        marker_key = f"profile:{profile_id}:behavior_v2_migration"
        with self.store.lock, self.store._db() as db:
            existing_rows = db.execute(
                "SELECT track_id, state FROM behavior_track_state WHERE profile_id=?",
                (profile_id,),
            ).fetchall()
            existing_states = {
                track_id: json.loads(state) for track_id, state in existing_rows
            }
            rows = db.execute(
                """SELECT event_key, track_id, kind, value, at, progress,
                          duration, player_id, playback_id, payload
                   FROM behavior_event
                   WHERE profile_id=? AND at<=?
                   ORDER BY at ASC, id ASC""",
                (profile_id, float(now)),
            ).fetchall()
            states: dict[str, dict] = {}
            user: dict = {}
            for row in rows:
                evidence = _event_dict(row)
                if evidence["kind"] == "history_play":
                    continue
                track_id = evidence["track_id"]
                track, user = apply_evidence(
                    states.get(track_id, {}), user, evidence,
                    float(evidence.get("at") or now),
                )
                states[track_id] = track
            # Aggregates can outlive their 180-day raw events. Preserve only
            # tracks that have no retained event to rebuild from; retained
            # events remain the source of truth for every overlapping track.
            for track_id, state in existing_states.items():
                states.setdefault(track_id, state)
            db.execute("DELETE FROM behavior_track_state WHERE profile_id=?", (profile_id,))
            db.execute("DELETE FROM behavior_user_state WHERE profile_id=?", (profile_id,))
            db.executemany(
                "INSERT INTO behavior_track_state(profile_id, track_id, state) VALUES (?, ?, ?)",
                ((profile_id, track_id, _json(state)) for track_id, state in states.items()),
            )
            if user:
                db.execute(
                    "INSERT INTO behavior_user_state(profile_id, state) VALUES (?, ?)",
                    (profile_id, _json(user)),
                )
            marker_row = db.execute("SELECT v FROM state WHERE k=?", (marker_key,)).fetchone()
            marker = (json.loads(marker_row[0]) or {}) if marker_row else {}
            marker.update(complete=True, aggregates_complete=True, aggregates_at=float(now))
            db.execute(
                "INSERT INTO state(k,v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (marker_key, _json(marker)),
            )

    def delete_profile(self, profile_id: str) -> None:
        profile_id = self._profile(profile_id)
        with self.store.lock, self.store._db() as db:
            delete_profile_rows(db, profile_id)


def _optional_float(value):
    if value in (None, ""):
        return None
    return float(value)


def _event_dict(row) -> dict:
    event = {
        "event_key": row[0],
        "track_id": row[1],
        "kind": row[2],
        "value": row[3],
        "at": row[4],
        "progress": row[5],
        "duration": row[6],
        "player_id": row[7],
        "playback_id": row[8],
    }
    event.update(json.loads(row[9] or "{}"))
    return event
