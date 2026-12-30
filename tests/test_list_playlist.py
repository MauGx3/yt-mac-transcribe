"""Tests for --list-playlist and --name-with-id. No network."""

import contextlib
import io
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ytt import cli
from ytt.util import Log
from ytt.youtube import YouTube, parse_playlist_entries


class TestParsePlaylistEntries(unittest.TestCase):
    def test_parses_ids_and_titles(self):
        text = "abcdefghijk\tFirst video\nbcdefghijkl\tSecond\tpart\n\n"
        self.assertEqual(
            parse_playlist_entries(text),
            [("abcdefghijk", "First video"), ("bcdefghijkl", "Second\tpart")],
        )

    def test_missing_title_is_empty(self):
        self.assertEqual(
            parse_playlist_entries("abcdefghijk\tNA\ncdefghijklm\n"),
            [("abcdefghijk", ""), ("cdefghijklm", "")],
        )


class TestPlaylistCommands(unittest.TestCase):
    """Run the real playlist methods; only the subprocess is faked.

    Mocking the whole YouTube class hides a mismatch between ``_run()``'s
    signature and its playlist callers.
    """

    URL = "https://www.youtube.com/playlist?list=PL1"

    def run_method(self, name, stdout):
        with mock.patch("shutil.which", return_value="/usr/bin/yt-dlp"):
            yt = YouTube(Log(quiet=True))
        done = mock.Mock(returncode=0, stdout=stdout, stderr="")
        with mock.patch("ytt.youtube.run_ytdlp", return_value=done) as run:
            result = getattr(yt, name)(self.URL)
        cmd = run.call_args[0][0]
        self.assertEqual(cmd[-2:], ["--", self.URL])
        self.assertIn("--flat-playlist", cmd[:-2])
        return result

    def test_playlist_entries(self):
        self.assertEqual(
            self.run_method("playlist_entries", "abcdefghijk\tOne\n"), [("abcdefghijk", "One")]
        )

    def test_playlist_ids(self):
        self.assertEqual(self.run_method("playlist_ids", "abcdefghijk\n"), ["abcdefghijk"])


class TestListPlaylist(unittest.TestCase):
    def run_main(self, argv, entries):
        out = io.StringIO()
        with mock.patch.object(cli, "YouTube") as yt, mock.patch.object(
            cli, "process_one"
        ) as process_one, contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(
            out
        ):
            yt.return_value.playlist_entries.side_effect = entries
            code = cli.main([*argv, "--no-cache"])
        return code, out.getvalue(), process_one

    def test_prints_url_and_title_and_transcribes_nothing(self):
        code, out, process_one = self.run_main(
            ["https://www.youtube.com/playlist?list=PL1", "--list-playlist"],
            [[("abcdefghijk", "One"), ("bcdefghijkl", "Two\nlines")]],
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            out.splitlines(),
            [
                "https://www.youtube.com/watch?v=abcdefghijk\tOne",
                "https://www.youtube.com/watch?v=bcdefghijkl\tTwo lines",
            ],
        )
        process_one.assert_not_called()

    def test_unreadable_playlist_exits_one(self):
        code, out, _ = self.run_main(
            ["https://www.youtube.com/playlist?list=PL1", "--list-playlist"],
            [RuntimeError("private playlist")],
        )
        self.assertEqual(code, 1)
        self.assertEqual(out, "")

    def test_one_bad_playlist_does_not_hide_the_others(self):
        code, out, _ = self.run_main(
            [
                "https://www.youtube.com/playlist?list=PL1",
                "https://www.youtube.com/playlist?list=PL2",
                "--list-playlist",
            ],
            [RuntimeError("gone"), [("abcdefghijk", "One")]],
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(out.splitlines()), 1)


class TestNameWithID(unittest.TestCase):
    def test_single_video_uses_multi_naming(self):
        with mock.patch.object(cli, "YouTube"), mock.patch.object(
            cli, "process_one", return_value=(object(), [])
        ) as process_one, contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(
            io.StringIO()
        ):
            cli.main(["https://youtu.be/x", "--name-with-id", "--no-cache"])
        self.assertTrue(process_one.call_args[0][3])

    def test_output_path_keeps_id(self):
        path = cli.output_path("out", "Title", "abcdefghijk", "txt", True)
        self.assertEqual(path, os.path.join("out", "Title [abcdefghijk].txt"))


if __name__ == "__main__":
    unittest.main()
