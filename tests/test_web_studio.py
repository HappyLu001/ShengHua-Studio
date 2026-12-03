import json
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

import app
from desktop_app import Api, FF, webview
from media_server import StudioServer


class BridgeWindow:
    def __init__(self):
        self.events = []
        self.finished = threading.Event()

    def evaluate_js(self, script):
        event = json.loads(script.removeprefix("window.studioEvent(").removesuffix(")"))
        self.events.append(event)
        if event["status"] != "progress":
            self.finished.set()


class WebStudioTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.server = StudioServer(Path(__file__).resolve().parents[1])
        self.addCleanup(self.server.close)
        self.api = Api(self.server, self.root)
        self.window = BridgeWindow()
        self.api._window = self.window

    def test_range_and_private_routes(self):
        source = self.root / "clip.mp4"
        source.write_bytes(b"0123456789")
        url = self.server.register(source)
        for spec, expected in [("bytes=0-2", b"012"), ("bytes=7-", b"789"), ("bytes=-2", b"89")]:
            with urllib.request.urlopen(urllib.request.Request(url,headers={"Range":spec})) as response:
                self.assertEqual(response.status,206)
                self.assertEqual(response.read(),expected)
        with urllib.request.urlopen(urllib.request.Request(url,method="HEAD")) as response:
            self.assertEqual(response.headers["Content-Length"],"10")
        with self.assertRaises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(urllib.request.Request(url,headers={"Range":"bytes=100-"}))
        self.assertEqual(exc.exception.code,416)
        with self.assertRaises(urllib.error.HTTPError):
            urllib.request.urlopen(self.server.base+"desktop_app.py")

    def run_job(self,kind,data):
        self.window.finished.clear()
        self.api.task(kind,kind,data)
        self.assertTrue(self.window.finished.wait(35))
        event = self.window.events[-1]
        self.assertEqual(event["status"],"done",event)
        return event["result"]

    def test_silent_video_caption_synthesis_and_export(self):
        source = self.root/"silent.mp4"
        app.run([FF,"-f","lavfi","-i","color=c=blue:s=160x90:r=10","-t","2",str(source)])
        self.assertFalse(app.media_has_audio(FF,source))
        asset = self.api._video(source)
        requests = []
        class Vision(BaseHTTPRequestHandler):
            def log_message(self,*_):
                pass
            def do_POST(self):
                requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                body=json.dumps({"choices":[{"message":{"content":json.dumps({"items":[{"index":0,"text":"蓝色画面"}]})}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length",str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        vision=HTTPServer(("127.0.0.1",0),Vision)
        threading.Thread(target=vision.serve_forever,daemon=True).start()
        self.addCleanup(vision.server_close)
        self.addCleanup(vision.shutdown)
        data={"mediaId":asset["id"],"ai":{"provider":"本地视觉模型","model":"test","base_url":f"http://127.0.0.1:{vision.server_port}/v1"}}
        data["rows"]=self.run_job("captions",data)
        self.assertEqual(data["rows"][0]["text"],"蓝色画面")
        self.assertIn("data:image/jpeg;base64,", json.dumps(requests))
        params={"provider":app.TTS_PROVIDER_EDGE,"voice":app.MALE_VOICE,"rate":"+0%","volume":"+0%","pitch":"+0Hz"}
        data.update(tts=params,studio={"resolution":"原始","container":"MP4","natural":False,"duck":False,"backdrop":True},
                    audio={"generate_voiceover":True,"mute_original":True,"background_volume":0.2},
                    subtitles={"size":42,"annotation_size":30,"burn":True})
        cache=self.root/"cache"
        cache_file=cache/app.tts_cache_key("蓝色画面",params["voice"],"+0%","+0%","+0Hz",app.TTS_PROVIDER_EDGE,"edge-tts")/"audio.mp3"
        cache_file.parent.mkdir(parents=True)
        app.run([FF,"-f","lavfi","-i","sine=frequency=440:duration=0.8",str(cache_file)])
        target=self.root/"film.mp4"
        with patch.object(app,"tts_cache_root",return_value=cache),patch.object(self.api,"_dialog",return_value=[target]):
            track=self.run_job("track",data)
            self.assertTrue(track["peaks"])
            self.run_job("export",data)
        self.assertTrue(app.media_has_audio(FF,target))
        self.assertAlmostEqual(app.media_duration(FF,target),2,delta=.1)

    def test_project_roundtrip_without_credentials(self):
        source=self.root/"clip.mp4"
        source.write_bytes(b"fixture")
        asset=self.api._asset(source,"video")
        path=self.root/"studio.shenghua.json"
        data={"active":asset["id"],"media":{asset["id"]:[{"start":0,"end":1,"text":"片段"}]},
              "ai":{"provider":"Qwen API","api_key":"never-persist-this"},"tts":{},"studio":{},"audio":{},"subtitles":{}}
        with patch.object(self.api,"_dialog",return_value=[path]),patch.object(app,"media_duration",return_value=2),patch.object(app,"media_has_audio",return_value=False):
            self.api.save_project(data)
            self.assertNotIn("never-persist-this",path.read_text(encoding="utf8"))
            self.api.open_project("open")
            self.assertTrue(self.window.finished.wait(5))
            result=self.window.events[-1]["result"]
            self.assertEqual(result["media"][0]["cues"],data["media"][asset["id"]])

