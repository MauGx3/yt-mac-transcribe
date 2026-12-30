"""Speech-to-text results are cached, but never empty ones."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ytt import cli
from ytt.cache import Cache
from ytt.segments import Segment
from ytt.util import Log

URL = "https://www.youtube.com/watch?v=aircAruvnKk"


class ASRCacheTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": tmp.name}):
            self.cache = Cache()
        self.args = cli.build_parser().parse_args(
            [URL, "--asr", "always", "--engine", "whisper-cpp", "-m", "small.en"]
        )
        self.args.out = os.path.join(tmp.name, "out")

    def run_with(self, *results):
        """Process the video once per result; return how often ASR really ran."""
        yt = mock.Mock()
        yt.metadata.return_value = {"id": "aircAruvnKk", "title": "T"}
        yt.tracks.return_value = []
        with mock.patch.object(cli.asr_mod, "asr_ready", return_value=True), mock.patch.object(
            cli.asr_mod, "transcribe_audio", side_effect=list(results)
        ) as transcribe:
            for _ in results:
                last, _ = cli.process_one(URL, self.args, Log(quiet=True), False, self.cache, yt)
        return transcribe.call_count, last

    def test_result_is_cached(self):
        calls, _ = self.run_with([Segment(0, 1000, "hello")], [Segment(0, 1000, "again")])
        self.assertEqual(calls, 1)

    def test_empty_result_is_not_cached(self):
        calls, last = self.run_with([], [Segment(0, 1000, "hello")])
        self.assertEqual(calls, 2)
        self.assertEqual(last.plain_text(), "hello")

    def test_empty_result_cached_earlier_is_ignored(self):
        self.cache.set_json([], "asr", "aircAruvnKk", "whisper-cpp", "small.en", "en")
        calls, _ = self.run_with([Segment(0, 1000, "hello")])
        self.assertEqual(calls, 1)


if __name__ == "__main__":
    unittest.main()
