"""Silent caption hosts and payloads without captions. No network."""

from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ytt import cli
from ytt.cache import Cache
from ytt.util import Log
from ytt.youtube import CaptionTimeout, RateLimited, Track, VideoError, YouTube, cache_key

URL = "https://youtu.be/aircAruvnKk"
FORMATS = ("json3", "srv1", "srv2", "srv3", "ttml", "srt", "vtt")
VTT = "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nhello world\n"
JSON3 = json.dumps({"events": [{"tStartMs": 0, "dDurationMs": 2000, "segs": [{"utf8": "hi all"}]}]})
EMPTY = json.dumps({"wireMagic": "pb3", "events": []})
XML = '<?xml version="1.0"?><timedtext><body><p t="0" d="2000">hello</p></body></timedtext>'


class CaptionFetchCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patch in (
            mock.patch.dict(os.environ, {"XDG_CACHE_HOME": tmp.name}),
            mock.patch("shutil.which", return_value="/usr/bin/yt-dlp"),
            mock.patch("time.sleep"),
            mock.patch("urllib.request.urlopen", side_effect=self.urlopen),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.answers = {}  # format -> body or exception
        self.asked = []
        self.yt = YouTube(Log(quiet=True), cache=Cache())
        self.track = Track("en", "en", "auto", list(FORMATS), {f: "http://x/" + f for f in FORMATS})

    def urlopen(self, req, **_):
        fmt = req.full_url.rsplit("/", 1)[1]
        self.asked.append(fmt)
        answer = self.answers.get(fmt, XML)
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(answer.encode())

    def http_error(self, code):
        return urllib.error.HTTPError("http://x", code, "x", {}, None)

    def fallback(self, **kw):
        return mock.patch.object(self.yt, "_fetch_via_ytdlp", **kw)

    def texts(self):
        return [s.text for s in self.yt.fetch_segments(self.track, URL)]


class TimeoutTests(CaptionFetchCase):
    def test_silent_host_goes_straight_to_ytdlp(self):
        for exc in (socket.timeout("timed out"), urllib.error.URLError(socket.timeout("t"))):
            self.asked.clear()
            self.answers = dict.fromkeys(FORMATS, exc)
            with self.fallback(return_value=JSON3) as sub:
                self.assertEqual(self.texts(), ["hi all"])
            self.assertEqual(self.asked, ["json3", "json3"])
            self.assertEqual(sub.call_count, 1)

    def test_timeout_counts_on_any_attempt(self):
        silent = socket.timeout("t")
        reset = ConnectionResetError(104, "reset")
        errors = [self.http_error(503), self.http_error(404)]
        for pair in ([silent, reset], [reset, silent], *([silent, e] for e in errors)):
            with mock.patch("urllib.request.urlopen", side_effect=pair) as get, self.fallback(
                return_value=JSON3
            ):
                self.assertEqual(self.texts(), ["hi all"])
            self.assertEqual(get.call_count, 2)

    def test_stuck_fallback_is_a_video_error(self):
        self.answers = dict.fromkeys(FORMATS, socket.timeout("t"))
        stuck = subprocess.TimeoutExpired("yt-dlp", 60)
        with mock.patch("ytt.youtube.run_ytdlp", side_effect=stuck) as run, self.assertRaisesRegex(
            VideoError, "within 60 seconds"
        ):
            self.texts()
        self.assertEqual(run.call_args.kwargs["timeout"], 60)

    def test_one_slow_answer_is_retried(self):
        self.answers = {"json3": JSON3}
        with mock.patch(
            "urllib.request.urlopen",
            side_effect=[socket.timeout("t"), io.BytesIO(JSON3.encode())],
        ):
            self.assertEqual(self.texts(), ["hi all"])

    def test_recoverable_errors_still_try_other_formats(self):
        for exc in (
            self.http_error(503),
            ConnectionResetError(104, "reset"),
            urllib.error.URLError(OSError(101, "Network is unreachable")),
        ):
            self.answers = {"json3": exc, "vtt": VTT}
            with self.fallback(side_effect=AssertionError("not needed")):
                self.assertEqual(self.texts(), ["hello world"])
            self.yt.cache.clear()

    def test_timeout_is_a_video_error(self):
        self.answers = {"json3": socket.timeout("t")}
        with self.assertRaises(CaptionTimeout) as ctx:
            self.yt.fetch_text("http://x/json3")
        self.assertIsInstance(ctx.exception, VideoError)


class EmptyPayloadTests(CaptionFetchCase):
    def test_formats_without_a_parser_are_never_requested(self):
        self.answers = {"json3": self.http_error(503), "vtt": self.http_error(503)}
        self.answers["srt"] = self.http_error(503)
        with self.fallback(return_value=JSON3):
            self.assertEqual(self.texts(), ["hi all"])
        self.assertEqual(self.asked, ["json3", "json3", "vtt", "vtt", "srt", "srt"])

    def test_failed_run_does_not_poison_the_next_one(self):
        self.answers = {f: self.http_error(503) for f in ("json3", "vtt", "srt")}
        with self.fallback(side_effect=VideoError("down")), self.assertRaises(VideoError):
            self.texts()
        self.answers = {"json3": JSON3}
        self.assertEqual(self.texts(), ["hi all"])

    def test_error_page_is_not_a_transcript(self):
        self.answers = dict.fromkeys(("json3", "vtt", "srt"), "<html>sorry</html>")
        with self.fallback(return_value=JSON3):
            self.assertEqual(self.texts(), ["hi all"])

    def test_unreadable_cache_entries_are_misses(self):
        self.answers = {"json3": JSON3}
        for bad in (XML, EMPTY, "", "{broken"):
            self.yt.cache.set_text(bad, "cap", cache_key(URL), "en", "auto")
            self.assertEqual(self.texts(), ["hi all"])
        self.asked.clear()
        self.assertEqual(self.texts(), ["hi all"])  # and the good payload replaced them
        self.assertEqual(self.asked, [])

    def test_empty_track_ends_as_empty_and_is_not_cached(self):
        self.answers = {"json3": EMPTY, "vtt": "WEBVTT\n\n", "srt": ""}
        with self.fallback(side_effect=AssertionError("not needed")):
            self.assertEqual(self.texts(), [])
        self.assertIsNone(self.yt.cache.get_text("cap", cache_key(URL), "en", "auto"))

    def test_empty_track_wins_over_a_later_rate_limit(self):
        self.answers = {"json3": EMPTY, "vtt": self.http_error(429)}
        with self.fallback(side_effect=RateLimited("429")):
            self.assertEqual(self.texts(), [])

    def test_blank_bodies_are_empty_only_when_ytdlp_fails_too(self):
        self.answers = dict.fromkeys(("json3", "vtt", "srt"), "")
        with self.fallback(return_value=JSON3):
            self.assertEqual(self.texts(), ["hi all"])
        with self.fallback(side_effect=VideoError("no caption file produced")):
            self.assertEqual(self.texts(), [])

    def test_empty_track_message_for_the_user(self):
        self.answers = {"json3": EMPTY, "vtt": "WEBVTT\n", "srt": ""}
        entries = [{"ext": f, "url": "http://x/" + f} for f in FORMATS]
        meta = {"id": "aircAruvnKk", "title": "T", "automatic_captions": {"en": entries}}
        args = cli.build_parser().parse_args([URL])
        err = io.StringIO()
        with mock.patch.object(self.yt, "metadata", return_value=meta), mock.patch.object(
            cli.asr_mod, "asr_ready", return_value=False
        ), contextlib.redirect_stderr(err):
            result = cli.process_one(URL, args, Log(), False, self.yt.cache, self.yt)
        self.assertEqual(result, (None, []))
        self.assertIn("captions look unusable (caption track is empty)", err.getvalue())


if __name__ == "__main__":
    unittest.main()
