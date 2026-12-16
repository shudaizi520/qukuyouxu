from unittest.mock import Mock, call
from xml.etree.ElementTree import fromstring

import pytest

from helper.clients import PlexClient, PlexError
from helper.plex_sonic import sonic_snapshot, public_sonic


def server(*responses):
    plex = object.__new__(PlexClient)
    plex._xml = Mock(side_effect=responses)
    return plex


def setting(key, value):
    return fromstring(f'<MediaContainer><Setting id="{key}" value="{value}"/></MediaContainer>')


@pytest.mark.parametrize("mode", ["asap", "scheduled", "never"])
def test_login_checks_only_selected_library_without_scanning(mode):
    plex = server(setting("musicAnalysis", "true"), setting("MusicAnalysisBehavior", mode))
    state = sonic_snapshot(plex, "main", "11")
    assert state["mode"] == mode and "total" not in state
    assert plex._xml.call_args_list == [
        call("/library/sections/11/prefs", timeout=(2, 3)), call("/:/prefs", timeout=(2, 3))]


def test_disabled_library_and_unauthorized_profiles_never_change_settings():
    for response, mode in [(setting("musicAnalysis", "false"), "disabled"),
                           (PlexError("unavailable"), "unknown"), (fromstring("<root/>"), "unknown")]:
        plex = server(response)
        state = sonic_snapshot(plex, "main", "11", [{"music_analysis_version": 1}, {}])
        assert state["mode"] == mode
        assert state["analyzed"] == 1 and state["total"] == 2
        assert plex._xml.call_count == 1


def test_cached_progress_stays_with_selected_server_and_library():
    plex = server(setting("musicAnalysis", "1"), PlexError("unavailable"))
    state = sonic_snapshot(plex, "main", "11", [{"music_analysis_version": 1}])
    profile = {"server": {"machine": "main"}, "library": {"id": "11"}, "enabled": True}
    assert public_sonic(state, profile) == {"mode": "enabled", "analyzed": 1, "total": 1}
    assert public_sonic(state, dict(profile, enabled=False)) is None
    assert public_sonic(state, dict(profile, server={"machine": "other"})) is None
    assert public_sonic(state, dict(profile, library={"id": "15"})) is None
    assert public_sonic(None, profile) is None
