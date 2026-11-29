import json
import shutil
import subprocess
import unittest
from array import array
from dataclasses import replace
from http.client import HTTPResponse
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from replydesk import clips
from replydesk.demo import demo_config
from replydesk.server import make_handler
from replydesk.service import Service


class SelectionTests(unittest.TestCase):
    def test_timestamp_validation(self):
        source = clips.Source(Path("source.mkv"), 900)
        selection = clips.select_manual(source, "00:12:15.500", "00:12:47.000")
        self.assertEqual((selection.start, selection.end), (735.5, 767.0))
        for start, end in [(3, 3), (3, 2), (-1, 2), (0, 901), (float("nan"), 30),
                           (0, float("inf")), ("00:61:00", 800)]:
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                clips.select_manual(source, start, end)

    def test_suggestions_include_the_setup_and_payoff(self):
        scenes = [
            ["Let's test the new chart recorder.", "I select both tracks before recording the chart.",
             "Here is the result.", "The recording plays with both tracks in sync."],
            ["How do we keep a clean copy?", "Save the file in a folder for this project.",
             "The original stays in the source folder after export."],
            ["Today we are checking the playback speed.", "I open the player and move to the settings menu.",
             "The speed setting applies immediately to the whole recording."],
        ]
        source = clips.Source(Path("source.mkv"), 150)
        words = []
        for scene, sentences in enumerate(scenes):
            step = 9 if scene == 0 else 11
            span = 7 if scene == 0 else 10
            for line, text in enumerate(sentences):
                tokens = text.split()
                start = 50 * scene + 4 + step * line
                words.extend(clips.Word(word, start + i * span / len(tokens),
                                        start + (i + 1) * span / len(tokens)) for i, word in enumerate(tokens))

        cuts = clips.suggest_clips(source, words)
        self.assertEqual(len(cuts), 3)
        self.assertIn("demo setup", cuts[0].reason)
        self.assertIn("recording plays", cuts[0].reason)
        self.assertIn("question", cuts[1].reason)
        for scene, cut in enumerate(cuts):
            self.assertLessEqual(cut.start, 50 * scene + 4)
            self.assertGreaterEqual(cut.end, 38 if scene == 0 else 50 * scene + 36)
            self.assertTrue(25 <= cut.end - cut.start <= 45)
        self.assertTrue(all(a.end <= b.start for a, b in zip(cuts, cuts[1:])))
        self.assertEqual(clips.suggest_clips(source, []), [])
        with patch.object(clips, "transcribe", return_value=words), patch.object(clips, "export_clip") as export:
            clips.create_best_clip(source, "exports")
            export.assert_called_once_with(source, cuts[0], "exports")

    def test_visual_fallback_prefers_sustained_activity_to_one_cut(self):
        source = clips.Source(Path("source.mp4"), 140)
        scores = "\n".join(f"frame:0 pts:0 pts_time:{time}\nlavfi.scene_score={score}"
                           for time, score in [(1, 0.9), (93, 0.08), (98, 0.07), (102, 0.09)])
        with (patch.object(clips, "transcribe", return_value=[]), patch.object(clips, "_run", return_value=scores),
              patch.object(clips, "export_clip") as export):
            clips.create_best_clip(source, "exports")
            _, clip, _ = export.call_args.args
            self.assertTrue(clip.start <= 93 and clip.end > 102)
            self.assertGreater(clip.start, 1)
            self.assertEqual(clip.end - clip.start, 34)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg and ffprobe required")
class MediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.directory = Path(directory.name)
        cls.video = cls.directory / "video.mp4"
        cls.audio = cls.directory / "audio.m4a"
        cls.merged = cls.directory / "merged.mkv"
        cls.ffmpeg("-f", "lavfi", "-i", "nullsrc=s=192x108:r=25:d=12,geq=lum=16+0.7*N:cb=128:cr=128",
                   "-c:v", "libx264", "-g", "250", str(cls.video))
        cls.ffmpeg("-f", "lavfi", "-i", "aevalsrc=0.5*sin(2*PI*(300*t+40*t*t)):s=48000:d=12",
                   "-c:a", "aac", str(cls.audio))
        cls.ffmpeg("-i", str(cls.video), "-i", str(cls.audio), "-map", "0:v:0", "-map", "1:a:0",
                   "-c", "copy", str(cls.merged))

    @staticmethod
    def ffmpeg(*args):
        return subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args],
                              capture_output=True, check=True).stdout

    def test_ingest_reuses_merged_source_and_exports_the_same_audio_video_interval(self):
        run = clips._run

        # Only the YouTube network boundary is substituted. All probing and cutting are real.
        def download(command):
            if command[1:3] == ["-m", "yt_dlp"]:
                self.assertIn("bv+ba/b", command)
                self.assertIn("https://www.youtube.com/watch?v=example1234", command)
                target = Path(command[command.index("-P") + 1]) / "source.mkv"
                shutil.copyfile(self.merged, target)
                return json.dumps(str(target))
            return run(command)

        with patch.object(clips, "_run", side_effect=download) as commands:
            source = clips.ingest_source("https://youtu.be/example1234?si=test", self.directory / "sources")
            selections = [clips.select_manual(source, "00:00:03.520", "00:00:08.520"),
                          clips.select_manual(source, 1.575, 2.725)]
            exports = [clips.export_clip(source, cut, self.directory / "exports") for cut in selections]
            self.assertEqual(sum(c.args[0][1:3] == ["-m", "yt_dlp"] for c in commands.call_args_list), 1)

        first, second = exports
        self.assertNotEqual(first.path, second.path)
        self.assertEqual((first.start, first.end), (3.52, 8.52))
        self.assertAlmostEqual(first.actual_duration, 5.0, delta=0.05)
        self.assertAlmostEqual(second.actual_duration, 1.15, delta=0.05)
        output = json.loads(subprocess.check_output([
            "ffprobe", "-v", "error", "-show_streams", "-of", "json", str(first.path),
        ]))["streams"]
        video, audio = output
        self.assertEqual((video["codec_name"], audio["codec_name"], video["display_aspect_ratio"]),
                         ("h264", "aac", "16:9"))
        for stream in output:
            self.assertAlmostEqual(float(stream["start_time"]), 0, delta=0.05)
            self.assertAlmostEqual(float(stream["duration"]), 5, delta=0.05)

        def brightness(path):
            return self.ffmpeg("-i", str(path), "-map", "0:v:0", "-vf", "scale=2:2,format=gray",
                               "-fps_mode", "passthrough", "-f", "rawvideo", "-")[::4]

        def samples(path, start, duration):
            return array("h", self.ffmpeg("-i", str(path), "-ss", str(start), "-t", str(duration),
                                         "-map", "0:a:0", "-f", "s16le", "-"))

        source_frames, clip_frames = brightness(source.path), brightness(first.path)
        for offset in (0.08, 2.4, 4.8):
            with self.subTest(offset=offset):
                self.assertAlmostEqual(clip_frames[round(offset * 25)],
                                       source_frames[round((first.start + offset) * 25)], delta=2)
                reference = samples(source.path, first.start + offset - 0.001, 0.122)
                exported = samples(first.path, offset, 0.12)
                self.assertEqual(len(reference) - len(exported), 96)
                energy = sum(x * x for x in exported)
                # Allow 1 ms of timestamp quantization in MKV. A two-second slip can't match the chirp.
                error = min(sum((a - b) ** 2 for a, b in zip(reference[lag:], exported))
                            for lag in range(97))
                self.assertLess(error / energy, 0.09)

    def test_ingest_rejects_non_video_urls_before_running_tools(self):
        with patch.object(clips, "_run") as run, self.assertRaises(ValueError):
            clips.ingest_source("https://www.youtube.com.example.org/watch?v=example1234", self.directory)
        run.assert_not_called()

    def test_dashboard_creates_and_downloads_one_clip_for_the_configured_video(self):
        cfg = replace(demo_config("http://localhost"), video_id="example1234")
        youtube = Mock()
        youtube.my_channel.return_value = {"channel_id": cfg.channel_id}
        youtube.video.return_value = {"channel_id": cfg.channel_id, "video_id": cfg.video_id}
        svc = Service("live", str(self.directory / "campaign.sqlite"), lambda: youtube, auto_send=False)
        svc.save_config(cfg.to_dict())
        self.addCleanup(svc.store.close)
        handler = make_handler(svc, "http://localhost")

        def request(method, path, payload=None):
            body = json.dumps(payload).encode() if payload is not None else b""
            head = (f"{method} {path} HTTP/1.0\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\n\r\n").encode()

            class InMemoryHandler(handler):
                def setup(self):
                    self.rfile = BytesIO(head + body)
                    self.wfile = BytesIO()

                def finish(self):
                    pass

            sent = InMemoryHandler(None, ("127.0.0.1", 0), None).wfile.getvalue()
            socket = Mock()
            socket.makefile.return_value = BytesIO(sent)
            client = HTTPResponse(socket)
            client.begin()
            return client

        with patch.object(clips, "ingest_source", return_value=clips.open_source(self.merged)) as ingest:
            with request("POST", "/api/clip", {"video_id": "different12"}) as response:
                self.assertEqual(response.status, 400)
            ingest.assert_not_called()
            with request("POST", "/api/clip", {"video_id": cfg.video_id}) as response:
                self.assertEqual(response.status, 200)
                result = json.load(response)
            self.assertEqual(ingest.call_args.args[0], f"https://www.youtube.com/watch?v={cfg.video_id}")
            youtube.video.assert_called_once_with(cfg.video_id)

        self.assertAlmostEqual(result["actual_duration"], 12.0, delta=0.05)
        self.assertGreater(result["end"], result["start"])
        clip = Path(result["path"])
        self.assertEqual(list(clip.parent.glob("*.mp4")), [clip])
        with request("GET", result["download_url"]) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers.get_content_type(), "video/mp4")
            self.assertEqual(response.read(), clip.read_bytes())
        svc.save_config(replace(cfg, video_id="different12").to_dict())
        with request("GET", result["download_url"]) as response:
            self.assertEqual(response.status, 404)
