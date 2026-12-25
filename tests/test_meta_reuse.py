"""Expired metadata is reused only while its caption track is cached. No network."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ytt import cli, youtube
from ytt.cache import REUSE_META_TTL, Cache
from ytt.util import Log
from ytt.youtube import YouTube, cache_key

VID = "aircAruvnKk"
URL = "https://www.youtube.com/watch?v=" + VID
HOUR = 3600


def payload(words):
    segs = [{"utf8": " ".join(["word%d" % i for i in range(words)])}]
    return json.dumps({"events": [{"tStartMs": 0, "dDurationMs": 60000, "segs": segs}]})


def meta(title, manual=(), auto=("en",)):
    def tracks(langs):
        return {x: [{"ext": "json3", "url": "http://x/%s" % x}] for x in langs}

    return {
        "id": VID,
        "title": title,
        "duration": 60,
        "formats": [{"url": "http://audio"}],
        "subtitles": tracks(manual),
        "automatic_captions": tracks(auto),
    }


class ReuseCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = os.path.join(tmp.name, "out")
        env = mock.patch.dict(os.environ, {"XDG_CACHE_HOME": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.cache = Cache()

    def seed(self, age, manual=(), auto=("en",), words=100, lang="en", kind="auto"):
        """Cache metadata and one caption track, both ``age`` seconds old."""
        self.cache.set_json(meta("old", manual, auto), "meta", URL)
        self.cache.set_text(payload(words), "cap", URL, lang, kind)
        for key in (("meta", URL), ("cap", URL, lang, kind)):
            path = self.cache._path(*key) + ".txt"
            os.utime(path, (time.time() - age,) * 2)

    def run_cli(self, *extra, url=URL, answer=None):
        """Run ytt; returns (titles written, yt-dlp runs, transcribe_audio mock)."""
        proc = mock.Mock(returncode=0, stdout=json.dumps(answer or meta("new")), stderr="")
        with mock.patch("shutil.which", return_value="/usr/bin/yt-dlp"), mock.patch(
            "ytt.youtube.run_ytdlp", return_value=proc
        ) as run, mock.patch(
            "urllib.request.urlopen", side_effect=lambda *_, **__: io.BytesIO(payload(100).encode())
        ), mock.patch.object(cli.asr_mod, "asr_ready", return_value=True), mock.patch.object(
            cli.asr_mod, "transcribe_audio", return_value=[]
        ) as audio, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(
            io.StringIO()
        ) as err:
            cli.main([url, "-o", self.out, "-v", *extra])
        self.err = err.getvalue()
        names = os.listdir(self.out) if os.path.isdir(self.out) else []
        return [os.path.splitext(n)[0] for n in names], run.call_count, audio


class ReuseTests(ReuseCase):
    def test_rerun_within_a_day_needs_no_request(self):
        self.seed(5 * HOUR)
        self.assertEqual(self.run_cli()[:2], (["old"], 0))
        self.assertIn("reusing expired metadata", self.err)
        self.assertIn("--no-cache", self.err)

    def test_auto_captions_expire_after_a_day(self):
        self.seed(REUSE_META_TTL + 60)
        self.assertEqual(self.run_cli()[:2], (["new"], 1))

    def test_manual_captions_in_the_first_language_last(self):
        self.seed(6 * 24 * HOUR, manual=["en"], kind="manual")
        self.assertEqual(self.run_cli()[:2], (["old"], 0))

    def test_manual_captions_in_a_later_language_do_not(self):
        self.seed(6 * 24 * HOUR, manual=["en"], kind="manual")
        self.assertEqual(self.run_cli("--langs", "pt,en")[:2], (["new"], 1))

    def test_other_track_selected(self):
        self.seed(5 * HOUR, auto=("en", "pt"))
        self.assertEqual(self.run_cli("--langs", "pt")[:2], (["new"], 1))

    def test_unusable_cached_caption(self):
        self.seed(5 * HOUR)
        self.cache.set_text("<xml/>", "cap", URL, "en", "auto")
        self.assertEqual(self.run_cli()[:2], (["new"], 1))

    def test_flags_that_need_fresh_metadata(self):
        for extra in (
            ["--list-tracks"],
            ["--asr", "always"],
            ["--no-cache"],
            ["--cache-ttl", str(2 * HOUR)],
        ):
            self.seed(5 * HOUR)
            self.assertEqual(self.run_cli(*extra)[1], 1, extra)

    def test_poor_captions_reach_asr_with_fresh_metadata(self):
        self.seed(5 * HOUR, words=3)
        self.cache.set_text(payload(3), "cap", URL, "en", "auto")
        _, runs, audio = self.run_cli()
        self.assertEqual(runs, 1)
        self.assertEqual(audio.call_args.kwargs["info"]["title"], "new")
        self.assertTrue(audio.call_args.kwargs["info"]["formats"])

    def test_playlist_run_leaves_reusable_videos_out(self):
        self.seed(5 * HOUR)
        with mock.patch("shutil.which", return_value="/usr/bin/yt-dlp"):
            yt = YouTube(Log(quiet=True), cache=self.cache)
        other = "https://youtu.be/bbbbbbbbbbb"
        for langs, expected in ((["en"], [other]), (None, [other, URL])):
            yt.stream_metadata([other, URL], langs)
            with mock.patch("subprocess.Popen") as popen:
                popen.return_value.stdout.readline.return_value = ""
                yt._streamed_metadata(other)
            cmd = popen.call_args.args[0]
            self.assertEqual(cmd[cmd.index("--") + 1 :], expected)

    def stream(self, urls, **options):
        """The videos given to the first shared yt-dlp run for ``urls``."""
        with mock.patch("shutil.which", return_value="/usr/bin/yt-dlp"):
            yt = YouTube(Log(quiet=True), cache=self.cache)
        yt.stream_metadata(urls, ["en"], **options)
        with mock.patch("subprocess.Popen") as popen:
            popen.return_value.stdout.readline.return_value = ""
            yt._streamed_metadata(urls[0])
        cmd = popen.call_args.args[0]
        return cmd[cmd.index("--") + 1 :]

    def test_poor_captions_are_enough_without_asr(self):
        self.seed(5 * HOUR, words=3)
        self.assertEqual(self.run_cli("--asr", "never")[:2], (["old"], 0))

    def test_videos_with_poor_captions_join_the_shared_run(self):
        self.seed(5 * HOUR, words=3)
        other = "https://youtu.be/bbbbbbbbbbb"
        self.assertEqual(self.stream([other, URL]), [other, URL])
        self.assertEqual(self.stream([other, URL], any_quality=True), [other])

    def test_filling_a_run_takes_a_bounded_time(self):
        self.seed(5 * HOUR)
        other = "https://youtu.be/bbbbbbbbbbb"
        with mock.patch.object(youtube, "STREAM_LOOK_AHEAD_TIME", -1), mock.patch.object(
            youtube, "parse_any", side_effect=AssertionError("too slow")
        ):
            self.assertEqual(self.stream([other, URL]), [other])

    def test_filling_a_run_looks_at_a_bounded_number_of_videos(self):
        urls = ["https://youtu.be/%011d" % i for i in range(1000)]
        with mock.patch.object(self.cache, "has", return_value=True) as has:
            self.assertEqual(self.stream(urls), urls[:1])
        self.assertLessEqual(has.call_count, youtube.STREAM_LOOK_AHEAD)

    def test_videos_beyond_the_look_ahead_get_a_run_later(self):
        urls = ["https://youtu.be/%011d" % i for i in range(6)]
        with mock.patch("shutil.which", return_value="/usr/bin/yt-dlp"):
            yt = YouTube(Log(quiet=True), cache=self.cache)
        yt.stream_metadata(urls, ["en"])
        with mock.patch.object(youtube, "STREAM_LOOK_AHEAD", 2), mock.patch("subprocess.Popen"):
            yt._start_stream(urls[0])
            self.assertEqual((yt._awaited, yt._planned), (urls[:3], urls[3:]))
            yt._start_stream(urls[3])
            self.assertEqual((yt._awaited, yt._planned), (urls[3:], []))

    def test_any_link_to_a_cached_video_needs_no_request(self):
        self.seed(0)
        for link in (
            "https://youtu.be/%s?si=abc" % VID,
            URL + "&t=90s",
            "https://m.youtube.com/watch?app=desktop&v=" + VID,
            "https://www.youtube.com/shorts/" + VID,
            VID,
        ):
            self.assertEqual(self.run_cli(url=link)[:2], (["old"], 0), link)

    def test_shared_link_fills_the_cache_for_the_plain_one(self):
        self.assertEqual(self.run_cli(url="https://youtu.be/%s?si=abc" % VID)[1], 1)
        self.assertEqual(self.run_cli()[1], 0)

    def test_playlist_details_are_not_cached_as_the_video(self):
        playlist = dict(meta("new"), id="PL1", _type="playlist")
        self.run_cli(url=URL + "&list=PL1", answer=playlist)
        self.assertEqual(self.run_cli()[:2], (["new"], 1))

    def saved(self, link, vid, said):
        """Run ytt on ``link``, which leads to ``vid`` now; returns its transcript."""
        answer = dict(meta(vid), id=vid)
        body = json.dumps(
            {"events": [{"tStartMs": 0, "dDurationMs": 60000, "segs": [{"utf8": said * 50}]}]}
        )
        with mock.patch("shutil.which", return_value="/usr/bin/yt-dlp"), mock.patch(
            "ytt.youtube.run_ytdlp",
            return_value=mock.Mock(returncode=0, stdout=json.dumps(answer), stderr=""),
        ), mock.patch(
            "urllib.request.urlopen", side_effect=lambda *_, **__: io.BytesIO(body.encode())
        ), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main([link, "-o", self.out, "-q"]), 0)
        path = out.getvalue().strip()
        with open(path, encoding="utf-8") as fh:
            return os.path.basename(path), fh.read().split()[0]

    def test_live_links_of_two_channels_are_two_videos(self):
        live = "https://www.youtube.com/embed/live_stream?channel=UC"
        self.assertEqual(
            self.saved(live + "a", "aaaaaaaaaaa", "alpha "), ("aaaaaaaaaaa.txt", "alpha")
        )
        self.assertEqual(
            self.saved(live + "b", "bbbbbbbbbbb", "beta "), ("bbbbbbbbbbb.txt", "beta")
        )

    def test_the_next_stream_of_a_channel_is_another_video(self):
        live = "https://www.youtube.com/embed/live_stream?channel=UCa"
        self.saved(live, "aaaaaaaaaaa", "alpha ")
        path = self.cache._path("meta", live) + ".txt"
        os.utime(path, (time.time() - 5 * HOUR,) * 2)
        self.assertEqual(self.saved(live, "bbbbbbbbbbb", "beta "), ("bbbbbbbbbbb.txt", "beta"))

    def test_details_and_captions_go_by_the_id_in_the_details(self):
        self.assertEqual(self.saved(URL, "bbbbbbbbbbb", "beta ")[1], "beta")
        self.assertEqual(self.saved(URL, VID, "alpha "), (VID + ".txt", "alpha"))
        # An entry that is wrong already is not used, fresh or expired.
        for age in (0, 5 * HOUR):
            self.seed(age)
            self.cache.set_json(dict(meta("wrong"), id="bbbbbbbbbbb"), "meta", URL)
            os.utime(self.cache._path("meta", URL) + ".txt", (time.time() - age,) * 2)
            self.assertEqual(self.run_cli("-o", self.out + str(age))[1], 1)

    def test_links_without_an_id_keep_their_own_entry(self):
        links = ["https://www.youtube.com/embed/videoseries?list=PL%d" % i for i in (1, 2)]
        links += ["https://www.youtube.com/embed/live_stream?channel=UC%d" % i for i in (1, 2)]
        self.assertEqual([cache_key(x) for x in links], links)


if __name__ == "__main__":
    unittest.main()
