"""Observe the server's shared audio analysis without starting a second scan."""


def sonic_snapshot(plex, machine, section, tracks=None):
    if not machine or not str(section).isdigit():
        return None
    try:
        mode = plex.sonic_mode(section)
    except Exception:
        # Shared users may read tracks without access to server preferences.
        mode = "unknown"
    status = {"machine": machine, "section": str(section), "mode": mode}
    if tracks is not None:
        status.update(total=len(tracks),
                      analyzed=sum(bool(t.get("music_analysis_version")) for t in tracks))
    return status


def public_sonic(state, profile):
    if not isinstance(state, dict) or not profile.get("enabled"):
        return None
    if (state.get("machine") != (profile.get("server") or {}).get("machine")
            or state.get("section") != str((profile.get("library") or {}).get("id"))):
        return None
    return {key: state[key] for key in ("mode", "total", "analyzed") if key in state}
