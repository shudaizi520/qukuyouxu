"""Plex neighbours for daily recommendations, scoped to the current library."""
import hashlib
import math

from .clients import PlexNotFound


MATCH_TTL = 7 * 86400
EMPTY_TTL = 6 * 3600


def _query(client, seed, allowed, limit):
    """Distinguish a successful empty response from an unavailable endpoint."""
    answered = False
    failed = False
    for source in ("nearest", "similar"):
        try:
            root = client._xml(
                f"/library/metadata/{seed}/{source}", params={"type": 10, "limit": limit},
            )
        except PlexNotFound:
            # Some servers only implement /nearest.
            continue
        except Exception:
            failed = True
            continue
        answered = True
        ids = []
        for item in root:
            tid = item.get("ratingKey")
            if item.tag in ("Track", "Metadata") and tid in allowed and tid != seed and tid not in ids:
                ids.append(tid)
                if len(ids) == limit:
                    break
        if ids:
            # A generic match can help this batch during a Sonic outage.
            return {"source": source, "ids": ids}, not failed
    if answered and not failed:
        return {"source": "empty", "ids": []}, True
    return None, False


def _analysis_revision(tracks):
    # New audio can be a closer neighbour for any seed. Ignore pending songs,
    # ratings and list order, but detect replacements even at a constant count.
    markers = sorted(f"{t['id']}:{t['music_analysis_version']}" for t in tracks
                     if t.get("music_analysis_version") and str(t.get("id", "")).isdigit())
    return hashlib.sha256(",".join(markers).encode()).hexdigest()[:24] if markers else ""


def _fresh(entry, now, revision):
    if not isinstance(entry, dict) or not isinstance(entry.get("ids"), list):
        return False
    at = entry.get("fetched_at")
    if not isinstance(at, (float, int)) or not math.isfinite(at):
        return False
    # On servers with no analysis markers, retain useful legacy hits only.
    if entry.get("analysis_revision") != revision:
        if revision or "analysis_revision" in entry or not entry["ids"]:
            return False
    return 0 <= now - at < (MATCH_TTL if entry["ids"] else EMPTY_TTL)


def read_plex_similar(client, seeds, tracks, cache, scope, now, limit=30):
    """Update only the preview's cache copy, leaving persistence to its caller."""
    allowed = {str(t["id"]) for t in tracks if str(t.get("id", "")).isdigit()}
    revision = _analysis_revision(tracks)
    prefix = scope + ":"
    for key in list(cache):
        if key.startswith(prefix) and not _fresh(cache[key], now, revision):
            del cache[key]

    matches = {}
    for seed in seeds:
        if seed not in allowed:
            continue
        key = prefix + seed
        saved = cache.get(key)
        if saved:
            ids = [str(k) for k in saved["ids"] if str(k) in allowed and str(k) != seed]
            if ids or not saved["ids"]:
                matches[seed] = {"source": saved.get("source", "legacy"), "ids": ids}
                continue
            del cache[key]
        if client is None:
            continue
        result, cacheable = _query(client, seed, allowed, limit)
        if result is None:
            continue
        matches[seed] = result
        if cacheable:
            cache[key] = dict(result, fetched_at=now, analysis_revision=revision)
    return matches
