"""Playlist metadata streamed from one yt-dlp per chunk. Runs a fake yt-dlp."""

from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ytt import asr, cli, youtube
from ytt.cache import Cache
from ytt.util import Log
from ytt.youtube import VideoError, YouTube, run_ytdlp

# Prints one JSON line per URL, or one object for -J. A behaviour is chosen by
# the first letter of the video ID.
FAKE = """#!%s -IS
import json, os, signal, subprocess, sys, time
args = sys.argv[1:]
urls = args[args.index("--") + 1:]
many = "-j" in args
with open(%r, "a") as fh:
    fh.write(json.dumps([os.getpid(), many] + [u[-11:] for u in urls]) + "\\n")
for url in urls:
    vid = url[-11:]
    if vid[0] == "s" and many or vid[0] == "u":  # skipped by the shared run, or unavailable
        sys.stderr.write("ERROR: Video unavailable\\n")
        continue
    if vid[0] == "e":  # noisy
        sys.stderr.write("WARNING: x" * 30000)
        sys.stderr.flush()
    if vid[0] == "d" and many:  # dies
        os.kill(os.getpid(), 9)
    if vid[0] == "i":  # ignores SIGTERM
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        time.sleep(60)
    if vid[0] == "o" and many:  # dies, but something else keeps its pipe open
        subprocess.Popen(["sleep", "10"], start_new_session=True)
        os._exit(1)
    if vid[0] == "h" and many or vid[0] == "w":  # hangs, "w" also on its own
        time.sleep(60)
    pad = "x" * (200000 if vid[0] == "b" else 10)
    print(json.dumps({"id": vid, "title": "T " + vid, "formats": [pad]}), flush=True)
sys.exit(any(u[-11] == "u" for u in urls))
"""


def url(vid):
    return "https://www.youtube.com/watch?v=" + vid.ljust(11, "0")


def _running(pid):
    """Whether a process exists and is more than an unreaped zombie."""
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return bool(out.stdout.strip()) and not out.stdout.strip().startswith("Z")


class StreamCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"XDG_CACHE_HOME": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.calls = os.path.join(tmp.name, "calls")
        self.ytdlp = os.path.join(tmp.name, "yt-dlp")
        with open(self.ytdlp, "w") as fh:
            fh.write(FAKE % (sys.executable, self.calls))
        os.chmod(self.ytdlp, 0o755)
        self.yt = self.new()

    def new(self, cache=None):
        yt = YouTube(Log(quiet=True), ytdlp=self.ytdlp, cache=cache or Cache())
        self.addCleanup(yt.close)
        return yt

    def titles(self, *vids):
        self.yt.stream_metadata([url(v) for v in vids])
        return [self.yt.metadata(url(v))["title"][2:].rstrip("0") for v in vids]

    def runs(self):
        """(shared run?, video IDs) of every yt-dlp started so far."""
        with open(self.calls) as fh:
            rows = [json.loads(line) for line in fh]
        return [(row[1], [v.rstrip("0") for v in row[2:]]) for row in rows]


class StreamTests(StreamCase):
    def test_one_process_for_many_videos(self):
        self.assertEqual(self.titles("a1", "a2", "a3"), ["a1", "a2", "a3"])
        self.assertEqual(self.runs(), [(True, ["a1", "a2", "a3"])])
        self.assertEqual(self.yt.requests, 3)

    def test_first_video_does_not_wait_for_the_rest(self):
        self.yt.stream_metadata([url("a1"), url("h2")])
        t0 = time.monotonic()
        self.assertIn("a1", self.yt.metadata(url("a1"))["title"])
        self.assertLess(time.monotonic() - t0, 30)

    def test_nothing_runs_before_metadata_is_needed(self):
        self.yt.stream_metadata([url("a1"), url("a2")])
        self.assertFalse(os.path.exists(self.calls))

    def test_chunks_and_bounded_look_ahead(self):
        vids = ["b%d" % i for i in range(1, 8)]
        with mock.patch.object(youtube, "STREAM_CHUNK", 3):
            self.yt.stream_metadata([url(v) for v in vids])
            for v in vids:
                self.assertIn(v, self.yt.metadata(url(v))["title"])
                self.assertEqual(self.yt._ahead, {})
        self.assertEqual([ids for _, ids in self.runs()], [vids[:3], vids[3:6], vids[6:]])

    def test_skipped_video_is_known_missing_at_the_next_line(self):
        # The run hangs after a2, so waiting for its end would take a minute.
        self.yt.stream_metadata([url(v) for v in ("s1", "a2", "h3")])
        t0 = time.monotonic()
        self.assertIn("s1", self.yt.metadata(url("s1"))["title"])
        self.assertIn("a2", self.yt.metadata(url("a2"))["title"])
        self.assertLess(time.monotonic() - t0, 30)
        self.assertEqual(self.runs(), [(True, ["s1", "a2", "h3"]), (False, ["s1"])])
        self.assertEqual(self.yt.requests, 3)  # s1 was read twice

    def test_unavailable_video_reports_its_own_error(self):
        self.yt.stream_metadata([url("u1"), url("a2")])
        with self.assertRaisesRegex(VideoError, "Video unavailable"):
            self.yt.metadata(url("u1"))
        self.assertIn("a2", self.yt.metadata(url("a2"))["title"])

    def test_dead_process_falls_back_to_single_calls(self):
        self.assertEqual(self.titles("a1", "d2", "a3"), ["a1", "d2", "a3"])
        self.assertEqual(self.runs()[1:], [(False, ["d2"]), (False, ["a3"])])

    def test_stuck_process_times_out_per_line(self):
        with mock.patch.object(youtube, "STREAM_LINE_TIMEOUT", 0.5):
            self.assertEqual(self.titles("h1", "a2"), ["h1", "a2"])

    def test_noisy_stderr_does_not_block(self):
        self.assertEqual(self.titles("e1", "e2", "e3"), ["e1", "e2", "e3"])

    def test_duplicates_without_cache(self):
        self.yt = self.new(Cache(enabled=False))
        self.assertEqual(self.titles("a1", "a2", "a1", "a3"), ["a1", "a2", "a1", "a3"])
        self.assertEqual(self.runs(), [(True, ["a1", "a2", "a3"]), (False, ["a1"])])

    def test_cached_videos_are_left_out(self):
        self.titles("a2")
        self.assertEqual(self.titles("a1", "a2", "a3"), ["a1", "a2", "a3"])
        self.assertEqual(self.runs()[1:], [(True, ["a1", "a3"])])


class PlaylistLinkTests(StreamCase):
    """watch?v=X&list=Y is video X unless --playlist is given."""

    LINK = url("a1") + "&list=PL1"

    def test_every_call_for_one_video_leaves_the_playlist_alone(self):
        self.yt.stream_metadata([self.LINK, url("a2")])
        with mock.patch("subprocess.Popen") as popen:
            popen.return_value.stdout.readline.return_value = ""
            self.yt._streamed_metadata(self.LINK)
        commands = [popen.call_args.args[0]]
        done = mock.Mock(returncode=1, stdout="", stderr="no")
        with mock.patch("ytt.youtube.run_ytdlp", return_value=done) as run:
            for call in (
                lambda: self.new().metadata(self.LINK),
                lambda: self.yt._fetch_via_ytdlp(youtube.Track("en", "en", "auto"), self.LINK),
            ):
                self.assertRaises(VideoError, call)
                commands.append(run.call_args.args[0])
            commands.append(asr.audio_download_command("yt-dlp", self.LINK, "/t"))
            for cmd in commands:
                self.assertIn("--no-playlist", cmd[: cmd.index("--")])
            self.assertRaises(VideoError, self.yt.playlist_ids, self.LINK)
            self.assertNotIn("--no-playlist", run.call_args.args[0])


class PlaylistInsteadOfVideoTests(StreamCase):
    """A link for which yt-dlp answers with a playlist or channel."""

    CHANNEL = "https://www.youtube.com/@name"
    MESSAGE = "this link is a playlist or channel; add --playlist"

    def answer(self, line):
        done = mock.Mock(returncode=0, stdout=line, stderr="")
        return mock.patch("ytt.youtube.run_ytdlp", return_value=done)

    def test_channel_link_is_an_error_and_not_cached(self):
        line = json.dumps({"_type": "playlist", "id": "UC1", "title": "Name", "entries": []})
        for _ in range(2):
            with self.answer(line) as run, self.assertRaisesRegex(VideoError, self.MESSAGE):
                self.new().metadata(self.CHANNEL)
            run.assert_called_once()  # not from the cache

    def test_streamed_playlist_is_an_error_and_not_cached(self):
        line = json.dumps({"_type": "playlist", "id": url("a1")[-11:], "entries": []})
        self.yt.stream_metadata([url("a1")])
        stream = mock.patch.object(self.yt, "_read_stream_line", side_effect=[line, ""])
        with stream, self.answer(line), self.assertRaisesRegex(VideoError, self.MESSAGE):
            self.yt.metadata(url("a1"))
        self.assertIsNone(self.yt.cache.get_json("meta", url("a1")))

    def test_channel_link_writes_nothing_and_starts_no_asr(self):
        line = json.dumps({"_type": "playlist", "id": "UC1", "title": "Name", "entries": []})
        err = io.StringIO()
        with self.answer(line), mock.patch.object(
            cli, "YouTube", return_value=self.yt
        ), mock.patch.object(asr, "transcribe_audio") as transcribe, contextlib.redirect_stderr(
            err
        ):
            self.assertEqual(cli.main([self.CHANNEL, "--asr", "always"]), 1)
        transcribe.assert_not_called()
        self.assertIn(self.MESSAGE, err.getvalue())


class PrintedPathTests(StreamCase):
    def run_two(self, stdout):
        """Start ytt on two videos, the second of which hangs."""
        code = (
            "import sys; from ytt import cli\n"
            "def one(url, *_):\n"
            "    if url[-11] == 'h': input()\n"
            "    print('done', url[-11:], file=sys.stderr, flush=True)\n"
            "    return object(), [url[-11:]]\n"
            "cli.process_one = one; sys.exit(cli.main(sys.argv[1:]))"
        )
        src = os.path.join(os.path.dirname(__file__), "..", "src")
        path = os.path.dirname(self.ytdlp) + os.pathsep + os.environ["PATH"]
        proc = subprocess.Popen(
            [sys.executable, "-c", code, url("a1"), url("h2"), "-q", "--delay", "0"],
            env=dict(os.environ, PYTHONPATH=src, PATH=path),
            stdin=subprocess.PIPE,
            stdout=stdout,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(proc.kill)
        return proc

    def test_a_pipe_sees_each_path_at_once(self):
        proc = self.run_two(subprocess.PIPE)
        self.assertEqual(proc.stderr.readline().split(), ["done", "a1000000000"])
        reader = threading.Thread(target=lambda: seen.append(proc.stdout.readline()), daemon=True)
        seen = []
        reader.start()
        reader.join(10)
        self.assertEqual(seen, ["a1000000000\n"])
        proc.communicate("\n", timeout=20)

    def test_a_reader_that_left_does_not_stop_the_run(self):
        read_end, write_end = os.pipe()
        os.close(read_end)
        proc = self.run_two(write_end)
        os.close(write_end)
        _, err = proc.communicate("\n", timeout=20)
        self.assertEqual((proc.returncode, err.count("done")), (0, 2), err)


class CleanupTests(StreamCase):
    def test_close_kills_and_reaps(self):
        self.yt.stream_metadata([url("a1"), url("h2")])
        self.yt.metadata(url("a1"))
        proc = self.yt._stream
        self.assertIsNone(proc.poll())
        self.yt.close()
        self.yt.close()
        self.assertIsNotNone(proc.returncode)
        self.assertTrue(proc.stdout.closed)

    def test_process_ignoring_sigterm_is_killed(self):
        self.yt.stream_metadata([url("a1"), url("i2")])
        self.yt.metadata(url("a1"))
        time.sleep(0.3)  # let it get to i2
        proc = self.yt._stream
        self.yt.close()
        self.assertEqual(proc.returncode, -signal.SIGKILL)

    def use_launcher(self):
        """Put a launcher in front of yt-dlp, like the standalone binary has."""
        launcher = self.ytdlp + "-launcher"
        with open(launcher, "w") as fh:
            fh.write('#!/bin/sh\n"%s" "$@"\nexit $?\n' % self.ytdlp)
        os.chmod(launcher, 0o755)
        self.yt.ytdlp = launcher

    def assert_all_gone(self):
        with open(self.calls) as fh:
            pids = [json.loads(line)[0] for line in fh]
        self.assertTrue(pids)
        for pid in pids:
            deadline = time.monotonic() + 5
            while _running(pid) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse(_running(pid), "yt-dlp is still running")

    def test_close_also_ends_what_a_launcher_started(self):
        self.use_launcher()
        self.yt.stream_metadata([url("a1"), url("h2")])
        self.yt.metadata(url("a1"))
        self.yt.close()
        self.assert_all_gone()

    def test_single_call_that_times_out_ends_what_a_launcher_started(self):
        self.use_launcher()
        with self.assertRaises(subprocess.TimeoutExpired):
            run_ytdlp([self.yt.ytdlp, "--", url("w1")], timeout=1)
        self.assert_all_gone()

    def test_stuck_launcher_does_not_block(self):
        self.use_launcher()
        t0 = time.monotonic()
        with mock.patch.object(youtube, "STREAM_LINE_TIMEOUT", 0.5):
            self.assertEqual(self.titles("h1", "a2"), ["h1", "a2"])
        self.assertLess(time.monotonic() - t0, 30)
        self.assert_all_gone()

    def test_pipe_held_by_a_stranger_does_not_block(self):
        # "o" leaves the session and keeps the pipe open for ten seconds.
        t0 = time.monotonic()
        with mock.patch.object(youtube, "STREAM_LINE_TIMEOUT", 0.5):
            self.assertEqual(self.titles("o1"), ["o1"])
        self.assertLess(time.monotonic() - t0, 8)

    def assert_signals_stop_ytdlp(self, *args):
        """Signal a ytt with ``args`` whose yt-dlp hangs behind a launcher."""
        code = (
            "import signal, sys; signal.signal(signal.SIGINT, signal.default_int_handler);"
            "from ytt.cli import main; sys.exit(main(sys.argv[1:]))"
        )
        src = os.path.join(os.path.dirname(__file__), "..", "src")
        self.use_launcher()
        bindir = os.path.join(os.path.dirname(self.ytdlp), "bin")
        os.mkdir(bindir)
        os.rename(self.yt.ytdlp, os.path.join(bindir, "yt-dlp"))
        for signum, status in ((signal.SIGTERM, 143), (signal.SIGHUP, 129), (signal.SIGINT, 130)):
            with contextlib.suppress(FileNotFoundError):
                os.remove(self.calls)
            proc = subprocess.Popen(
                [sys.executable, "-c", code, *args, "--no-cache"],
                env=dict(os.environ, PYTHONPATH=src, PATH=bindir + ":" + os.environ["PATH"]),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            deadline = time.monotonic() + 20
            while not os.path.exists(self.calls) and time.monotonic() < deadline:
                time.sleep(0.02)
            time.sleep(0.1)
            proc.send_signal(signum)
            # Outside a video, Python itself ends ytt on Ctrl-C.
            self.assertIn(proc.wait(timeout=20), (status, -signal.SIGINT))
            self.assert_all_gone()

    def test_signals_to_ytt_alone_stop_a_shared_run(self):
        self.assert_signals_stop_ytdlp(url("h1"), url("h2"))

    def test_signals_to_ytt_alone_stop_a_single_call(self):
        self.assert_signals_stop_ytdlp(url("w1"))

    def test_signals_to_ytt_alone_stop_a_playlist_listing(self):
        self.assert_signals_stop_ytdlp(url("w1"), "--playlist")

    def test_signal_handlers_are_restored(self):
        def handlers():
            return [signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)]

        before = handlers()
        signal.signal(signal.SIGHUP, signal.SIG_IGN)  # as under nohup
        self.addCleanup(signal.signal, signal.SIGHUP, before[1])
        with self.assertRaises(SystemExit) as ctx, cli.exit_on_signals():
            self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(5)
        self.assertEqual(ctx.exception.code, 143)
        self.assertEqual(handlers(), [before[0], signal.SIG_IGN])

    def test_signal_handlers_are_left_alone_outside_the_main_thread(self):
        errors = []

        def run():
            try:
                with cli.exit_on_signals():
                    pass
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=run)
        thread.start()
        thread.join()
        self.assertEqual(errors, [])

    def test_ctrl_c_during_a_pause_stops_ytdlp(self):
        yt = self.yt
        started = []

        def one(video, *_):
            yt.metadata(video)
            started.append(yt._stream)
            return object(), []

        with mock.patch.object(cli, "YouTube", return_value=yt), mock.patch.object(
            cli, "process_one", side_effect=one
        ), mock.patch.object(
            cli.time, "sleep", side_effect=KeyboardInterrupt
        ), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(KeyboardInterrupt):
            cli.main([url("a1"), url("h2")])
        self.assertIsNotNone(started[0].returncode)


class PaceTests(unittest.TestCase):
    def pauses(self, requests, took, *extra):
        """Sleeps of a three-video run whose videos cost ``requests`` each."""
        clock = [0.0]
        yt = mock.Mock(requests=0)
        sleeps = []

        def one(*_):
            yt.requests += requests
            clock[0] += took
            return object(), []

        def sleep(seconds):
            sleeps.append(round(seconds, 2))
            clock[0] += seconds

        with mock.patch.object(cli, "YouTube", return_value=yt), mock.patch.object(
            cli, "process_one", side_effect=one
        ), mock.patch.object(cli.time, "sleep", side_effect=sleep), mock.patch.object(
            cli.time, "monotonic", side_effect=lambda: clock[0]
        ), contextlib.redirect_stderr(io.StringIO()):
            cli.main([url("a1"), url("a2"), url("a3"), "--no-cache", *extra])
        return sleeps

    def test_no_video_raises_the_request_rate(self):
        # 2 is normal, 5 is blank captions, 12 is a video that was retried.
        for requests, took in ((2, 0.3), (5, 0.3), (12, 3.0)):
            for pause in self.pauses(requests, took):
                self.assertLessEqual(requests * 60 / (took + pause), 45)

    def test_delay_is_the_least_pause(self):
        self.assertEqual(self.pauses(2, 10.0), [1.0, 1.0])
        self.assertEqual(self.pauses(2, 0.3, "--delay", "5"), [5.0, 5.0])
        self.assertEqual(self.pauses(2, 0.3, "--delay", "0"), [])

    def test_time_spent_waiting_counts(self):
        self.assertEqual(self.pauses(12, 30.0), [1.0, 1.0])


if __name__ == "__main__":
    unittest.main()
