"""Exercise the real media element and player controls, without touching Plex."""
import io
import math
import os
from pathlib import Path
import struct
import wave

from playwright.sync_api import sync_playwright
from fastapi import FastAPI
from helper.web_surface import attach_web_surface
from tools.playwright_runtime import prepare_playwright_environment


ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/helper/static"


def test_real_audio_pause_resume_quick_toggle_source_change_and_volume():
    source = (STATIC / "playlists.html").read_text(encoding="utf-8")
    start = source.index('<footer id="playlistPlayer"')
    markup = source[start:source.index("</footer>", start) + len("</footer>")]
    app = FastAPI()
    attach_web_surface(app, STATIC, "test")
    static_route = next(route.endpoint for route in app.routes if getattr(route, "path", "") == "/static/{name}")
    stream = io.BytesIO()
    with wave.open(stream, "wb") as sample:
        sample.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        sample.writeframes(b"".join(
            struct.pack("<h", int(4000 * math.sin(2 * math.pi * 220 * i / 8000)))
            for i in range(8000 * 20)
        ))
    prepare_playwright_environment(ROOT)
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(ROOT / ".playwright"))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def serve(route):
            name = route.request.url.split("?", 1)[0].rsplit("/", 1)[-1]
            if name.endswith(".js"):
                response = static_route(name)
                if response.status_code != 200:
                    route.fulfill(status=response.status_code, body="")
                else:
                    route.fulfill(content_type=response.media_type, body=Path(response.path).read_bytes())
            elif name.endswith(".wav"):
                route.fulfill(content_type="audio/wav", body=stream.getvalue())
            else:
                route.fulfill(content_type="text/html", body=markup)

        page.route("http://player.test/**", serve)
        page.goto("http://player.test/")
        page.evaluate("""async () => {
          const {createPlaylistPlayer} = await import('/playlist-player.js');
          window.audio = document.querySelector('#playerAudio'); audio.volume = .6;
          window.reports = [];
          window.player = createPlaylistPlayer({document,
            mediaUrl: (_kind,track) => '/'+track.id+'.wav', formatTime: String,
            reportPlayback: (event,payload) => {reports.push({event,...payload});return Promise.resolve();}
          });
          player.mount();
          player.startQueue([{id:'1',title:'First',duration:20},{id:'2',title:'Second',duration:20}],
                            0,{kind:'test',key:'test',profileId:'test'});
        }""")
        page.wait_for_function("!audio.paused && audio.volume === .6")
        result = page.evaluate("""async () => {
          const wait = ms => new Promise(resolve => setTimeout(resolve,ms));
          const chosen = () => document.querySelector('#playerVolumePercent').textContent;
          player.togglePlayback();
          const immediate = {paused:audio.paused,volume:audio.volume};
          await wait(100);
          const middle = {paused:audio.paused,volume:audio.volume,chosen:chosen()};
          await wait(350);
          const stopped = {paused:audio.paused,chosen:chosen()};
          const resuming = player.togglePlayback();
          const resumeVolume = audio.volume;
          await resuming;await wait(450);
          const resumed = {paused:audio.paused,volume:audio.volume};
          player.togglePlayback();await wait(70);await player.togglePlayback();await wait(450);
          const reversed = {paused:audio.paused,volume:audio.volume};
          player.togglePlayback();await wait(60);player.playNext();await wait(650);
          const next = {id:player.trackId(),paused:audio.paused,volume:audio.volume};
          player.togglePlayback();await wait(60);
          const slider = document.querySelector('#playerVolume');
          slider.value = '.25';slider.dispatchEvent(new Event('input'));
          await wait(400);await player.togglePlayback();await wait(450);
          const changed = {paused:audio.paused,volume:audio.volume,chosen:chosen()};
          player.togglePlayback();
          Object.defineProperty(audio,'seekable',{configurable:true,value:{length:0}});
          const seek = document.querySelector('#playerSeek');
          seek.value = '250';seek.dispatchEvent(new Event('change'));
          await wait(450);
          const seekWhilePausing = {paused:audio.paused,time:player.snapshot().currentTime};
          await player.togglePlayback();await wait(450);
          document.querySelector('#playerMute').click();
          player.togglePlayback();await wait(50);await player.togglePlayback();await wait(450);
          const muted = audio.muted;
          player.togglePlayback();player.stop();await wait(500);
          return {immediate,middle,stopped,resumeVolume,resumed,reversed,next,changed,seekWhilePausing,muted,
                  reset:{id:player.trackId(),paused:audio.paused,volume:audio.volume},reports};
        }""")
        assert result["immediate"] == {"paused": False, "volume": .6}
        assert result["middle"]["paused"] is False
        assert 0 < result["middle"]["volume"] < .6
        assert result["middle"]["chosen"] == "60%"
        assert result["stopped"] == {"paused": True, "chosen": "60%"}
        assert result["resumeVolume"] == 0
        assert result["resumed"] == {"paused": False, "volume": .6}
        assert result["reversed"] == {"paused": False, "volume": .6}
        assert result["next"] == {"id": "2", "paused": False, "volume": .6}
        assert result["changed"] == {"paused": False, "volume": .25, "chosen": "25%"}
        assert result["seekWhilePausing"] == {"paused": True, "time": 5}
        assert result["muted"] is True
        assert result["reset"] == {"id": "", "paused": True, "volume": .25}
        assert [row["event"] for row in result["reports"]].count("play") == 2
        assert not errors
        browser.close()
