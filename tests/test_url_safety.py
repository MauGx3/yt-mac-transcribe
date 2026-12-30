"""URLs must never reach yt-dlp as options, and must be YouTube URLs."""

from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ytt import asr, cli
from ytt.util import Log
from ytt.youtube import InvalidURL, YouTube, validate_url


class ValidateURLTests(unittest.TestCase):
    def test_accepts_youtube_hosts(self):
        for url in (
            "https://www.youtube.com/watch?v=aircAruvnKk",
            "https://youtu.be/aircAruvnKk",
            "http://m.youtube.com/watch?v=aircAruvnKk",
            "https://music.youtube.com/watch?v=aircAruvnKk",
            "https://www.youtube.com/playlist?list=PLabc",
            "https://www.youtube-nocookie.com/embed/aircAruvnKk",
        ):
            self.assertEqual(validate_url(url), url)

    def test_bare_video_id_becomes_watch_url(self):
        self.assertEqual(validate_url("aircAruvnKk"), "https://www.youtube.com/watch?v=aircAruvnKk")

    def test_links_without_a_scheme_get_https(self):
        for raw in (
            "youtu.be/aircAruvnKk",
            "youtube.com/watch?v=aircAruvnKk",
            "www.youtube.com/watch?v=aircAruvnKk&t=30s",
            "m.youtube.com/playlist?list=PLabc",
        ):
            self.assertEqual(validate_url(raw), "https://" + raw)
        self.assertEqual(validate_url("//youtu.be/aircAruvnKk"), "https://youtu.be/aircAruvnKk")

    def test_bare_playlist_id_becomes_playlist_url(self):
        for raw in (
            "PLZHQObOWTQDNU6R1_67000Dx_ZCJB-3pi",
            "UUYO_jab_esuFRV4b17AJtAw",
            "OLAK5uy_kFMwJ3KJNOJ1TBCXbWDSmTHuxcqjVPGGg",
            "RDaircAruvnKk",
            "WL",
        ):
            self.assertEqual(validate_url(raw), "https://www.youtube.com/playlist?list=" + raw)

    def test_rejects_unsafe_values_without_a_scheme(self):
        for bad in (
            "-youtu.be/aircAruvnKk",
            "--exec=youtu.be/aircAruvnKk",
            "-PLZHQObOWTQDNU6R1_67000Dx_ZCJB-3pi",
            "evil.example/youtu.be/aircAruvnKk",
            "youtube.com.evil.example/x",
            "youtube.com@evil.example/x",
            "file:/etc/passwd",
            "/etc/passwd",
            "PLshort",
            "hello world",
        ):
            with self.assertRaises(InvalidURL, msg=bad):
                validate_url(bad)

    def test_rejects_options_and_other_hosts(self):
        for bad in (
            "--exec=touch /tmp/pwned",
            "-o/tmp/x",
            "-----------",
            "file:///etc/passwd",
            "https://evil.example/watch?v=x",
            "https://youtube.com.evil.example/x",
            "ftp://youtube.com/x",
            "",
        ):
            with self.assertRaises(InvalidURL, msg=bad):
                validate_url(bad)

    def test_malformed_url_is_an_invalid_url(self):
        for bad in ("http://[bad", "https://[youtube.com/x", "[bad"):
            with self.assertRaises(InvalidURL) as ctx:
                validate_url(bad)
            self.assertIn("not a YouTube URL", str(ctx.exception), msg=bad)


class YtDlpArgvTests(unittest.TestCase):
    def setUp(self):
        with mock.patch("shutil.which", return_value="/usr/bin/yt-dlp"):
            self.yt = YouTube(Log(quiet=True), cookies="safari")

    def test_double_dash_precedes_urls_and_cookies_stay_options(self):
        cmd = self.yt.ytdlp_command(["-J"], ["https://youtu.be/aircAruvnKk"])
        self.assertEqual(cmd[-2:], ["--", "https://youtu.be/aircAruvnKk"])
        self.assertLess(cmd.index("--cookies-from-browser"), cmd.index("--"))

    def test_metadata_call_uses_double_dash(self):
        seen = {}

        def fake_run(cmd, **_):
            seen["cmd"] = cmd
            return mock.Mock(returncode=0, stdout="{}", stderr="")

        with mock.patch("ytt.youtube.run_ytdlp", side_effect=fake_run):
            self.yt.metadata("https://youtu.be/aircAruvnKk")
        self.assertEqual(seen["cmd"][-2], "--")

    def test_audio_download_uses_double_dash(self):
        seen = []

        def fake_run(cmd, **_):
            seen.append(cmd)
            return mock.Mock(returncode=1, stdout="", stderr="boom")

        backends = {"yt-dlp": "/y", "ffmpeg": "/f", "whisper.cpp": "/w", "mlx_whisper": None}
        with mock.patch.object(asr, "detect_backends", return_value=backends), mock.patch.object(
            asr, "resolve_model", return_value="/m.bin"
        ), mock.patch.object(asr, "run_ytdlp", side_effect=fake_run), self.assertRaises(
            asr.ASRUnavailable
        ):
            asr.transcribe_audio("https://youtu.be/aircAruvnKk", "small.en", Log(quiet=True))
        self.assertEqual(seen[0][-2:], ["--", "https://youtu.be/aircAruvnKk"])


class BatchFileTests(unittest.TestCase):
    def test_option_lines_in_batch_file_are_skipped(self):
        self.assert_line_is_skipped("--exec=touch /tmp/pwned")

    def test_malformed_line_does_not_abort_the_batch(self):
        self.assert_line_is_skipped("http://[bad")

    def assert_line_is_skipped(self, line):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
            fh.write(line + "\nhttps://youtu.be/aircAruvnKk\n")
        self.addCleanup(os.unlink, fh.name)
        calls = []

        def fake_process(url, *a, **k):
            calls.append(url)
            return object(), []

        err = io.StringIO()
        with mock.patch("shutil.which", return_value="/usr/bin/yt-dlp"), mock.patch.object(
            cli, "process_one", side_effect=fake_process
        ), redirect_stderr(err):
            code = cli.main(["--batch", fh.name, "--no-cache"])
        self.assertEqual(calls, ["https://youtu.be/aircAruvnKk"])
        self.assertEqual(code, cli.EXIT_PARTIAL)
        self.assertIn("skipping", err.getvalue())


if __name__ == "__main__":
    unittest.main()
