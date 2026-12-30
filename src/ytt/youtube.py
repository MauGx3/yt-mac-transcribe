"""YouTube interaction: metadata, caption-track selection, payload fetching.

One `yt-dlp -J` call gives us metadata *and* the caption-track URLs, so we never
need to download audio or run ffmpeg on the caption path.
"""

from __future__ import annotations

import contextlib
import glob
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .cache import META_TTL, REUSE_META_TTL, Cache
from .captions import parse_any
from .segments import Segment, quality_report
from .tls import ssl_context
from .util import Log

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36"
# Formats parse_any() reads, best first. Only these are worth a request.
PREFERRED_FORMATS = ("json3", "vtt", "srt")

# Videos per streaming yt-dlp process. Also the most that can be read ahead:
# usually yt-dlp blocks on the pipe after one or two videos, because each
# prints more than the pipe holds, but short lines could all fit.
STREAM_CHUNK = 20
# Videos looked at to fill one such process. Cached ones are left out, and in a
# long, mostly cached list the first transcript must not wait for all of them.
STREAM_LOOK_AHEAD = 100
# Seconds spent on looking at them, since their cached captions are parsed.
STREAM_LOOK_AHEAD_TIME = 0.5
# Longest wait for the next video's details from a streaming yt-dlp.
STREAM_LINE_TIMEOUT = 180
# Limit for the yt-dlp run that fetches one caption file. It is often tried
# after a silent caption host has already cost a minute.
SUBTITLE_TIMEOUT = 60

# Pseudo-tracks YouTube advertises that are not subtitles at all (e.g. the
# live-chat replay, whose "json" payload is an HTML page).
EXCLUDED_LANGS = {"live_chat"}
# Caption formats YouTube offers for real subtitles. The XML ones (srv*, ttml)
# are listed by --list-tracks but never fetched: there is no parser for them.
CAPTION_FORMATS = {"json3", "srv3", "srv2", "srv1", "vtt", "ttml", "srt"}


class YtDlpMissing(RuntimeError):
    pass


class InvalidURL(ValueError):
    """Input that is not a YouTube URL or video ID."""


YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
# The same bare playlist IDs yt-dlp recognises.
_PLAYLIST_ID_RE = re.compile(
    r"^(?:(?:PL|LL|EC|UU|FL|RD|UL|TL|PU|OLAK5uy_)[A-Za-z0-9_-]{10,}|RDMM|WL|LL|LM)$"
)
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")


def validate_url(raw: str) -> str:
    """Return a safe YouTube URL for ``raw``, or raise :class:`InvalidURL`.

    URLs end up as yt-dlp arguments, and a batch-file line such as
    ``--exec=...`` must never be read as an option. Only http(s) URLs on
    YouTube hosts (``https://`` is added when the scheme is missing), bare
    11-character video IDs and bare playlist IDs are accepted, so the result
    always starts with ``http``.
    """
    url = (raw or "").strip()
    if not url:
        raise InvalidURL("empty URL")
    if _VIDEO_ID_RE.match(url) and not url.startswith("-"):
        return "https://www.youtube.com/watch?v=%s" % url
    if url.startswith("-"):
        raise InvalidURL("not a URL: %r" % url)
    if _PLAYLIST_ID_RE.match(url):
        return "https://www.youtube.com/playlist?list=%s" % url
    if not _SCHEME_RE.match(url):
        url = "https://" + (url[2:] if url.startswith("//") else url)
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError as exc:  # e.g. "http://[bad"
        raise InvalidURL("not a YouTube URL: %r" % url) from exc
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not any(
        host == h or host.endswith("." + h) for h in YOUTUBE_HOSTS
    ):
        raise InvalidURL("not a YouTube URL: %r" % url)
    return url


class VideoError(RuntimeError):
    pass


class RateLimited(VideoError):
    """YouTube returned HTTP 429.

    The throttle is per-IP, so retrying other caption formats is pointless —
    the caller should back off and retry the whole video instead.
    """


class CaptionTimeout(VideoError):
    """The caption host did not answer in time.

    Every format lives on the same host, so the others would hang as well.
    """


def _is_timeout(exc: BaseException) -> bool:
    # urllib wraps connect timeouts in URLError; socket.timeout is a separate
    # class before Python 3.10.
    return isinstance(getattr(exc, "reason", exc), (TimeoutError, socket.timeout))


def _is_empty_track(payload: str, fmt: str) -> bool:
    """Whether a payload without cues is a real, empty caption file.

    A blank body or an HTML error page also parses to nothing, but says
    nothing about the track. parse_json3() already rejects anything but JSON.
    """
    return fmt == "json3" or payload.lstrip("\ufeff \t\r\n").startswith("WEBVTT")


@dataclass
class Track:
    lang: str
    name: str
    kind: str  # "manual" | "auto" | "auto-translated"
    formats: List[str] = field(default_factory=list)
    urls: Dict[str, str] = field(default_factory=dict)
    video_id: str = ""  # of the video it belongs to

    @property
    def best_format(self) -> Optional[str]:
        for fmt in PREFERRED_FORMATS:
            if fmt in self.urls:
                return fmt
        return next(iter(self.urls), None)

    @property
    def is_translation(self) -> bool:
        return self.kind == "auto-translated"


def _base_lang(lang: str) -> str:
    return lang.split("-")[0].lower()


def _lang_score(track: Track, langs: List[str]) -> int:
    """Higher is better; 0 means the track does not match any preference."""
    tl = track.lang.lower()
    for i, pref in enumerate(langs):
        p = pref.lower()
        rank = len(langs) - i  # earlier preference wins
        if tl == p:
            return 100 + rank
        if tl.split("-")[0] == p.split("-")[0] and "-" not in p:
            return 70 + rank
        if tl.startswith(p + "-") or p.startswith(tl + "-"):
            return 50 + rank
    return 0


# The only metadata fields ytt reads. Caching just these keeps each entry a
# few KB instead of yt-dlp's full -J dump (hundreds of KB, every format and
# signed URL, and per-format cookie fields when --cookies-from-browser is on).
META_FIELDS = ("id", "title", "duration", "uploader", "webpage_url", "language")
TRACK_FIELDS = ("ext", "url", "name")


def trim_metadata(meta: Dict[str, Any]) -> Dict[str, Any]:
    """The cacheable subset of yt-dlp metadata."""
    out: Dict[str, Any] = {k: meta[k] for k in META_FIELDS if k in meta}
    for key in ("subtitles", "automatic_captions"):
        tracks = meta.get(key) or {}
        out[key] = {
            lang: [{f: e[f] for f in TRACK_FIELDS if f in e} for e in entries or []]
            for lang, entries in tracks.items()
        }
    return out


_ID_IN_URL_RE = re.compile(r"(?:[?&]v=|youtu\.be/|/shorts/|/embed/|/live/)([A-Za-z0-9_-]{11})")


# Pages under /embed/ that look like a video ID: an embedded playlist, and
# whatever a channel is streaming.
_NOT_VIDEO_IDS = ("videoseries", "live_stream")


def video_id(url: str) -> Optional[str]:
    """The 11-character video ID in a YouTube URL, if there is one."""
    m = _ID_IN_URL_RE.search(url or "")
    return m.group(1) if m and m.group(1) not in _NOT_VIDEO_IDS else None


def video_link(vid: Optional[str], url: str) -> str:
    """The plain link to video ``vid``, or ``url`` if that is not a video ID."""
    return "https://www.youtube.com/watch?v=" + vid if _VIDEO_ID_RE.match(vid or "") else url


def cache_key(url: str) -> str:
    """The same key for every link to one video: youtu.be, ``&t=90s``, shorts…

    A link without a video ID is its own key.
    """
    return video_link(video_id(url), url)


def _is_rate_limited(stderr: str) -> bool:
    return "HTTP Error 429" in (stderr or "") or "Too Many Requests" in (stderr or "")


def parse_playlist_entries(text: str) -> List[Tuple[str, str]]:
    """Parse ``id<TAB>title`` lines printed by yt-dlp's flat playlist listing."""
    entries: List[Tuple[str, str]] = []
    for line in text.splitlines():
        vid, _, title = line.strip().partition("\t")
        vid = vid.strip()
        if not vid:
            continue
        title = title.strip()
        entries.append((vid, "" if title in ("", "NA") else title))
    return entries


def _stop(proc: subprocess.Popen) -> None:
    """End a child started with ``start_new_session``, and all it started.

    The standalone yt-dlp binary is a launcher whose child does the work, so
    ending the launcher alone would leave yt-dlp reading. SIGTERM first: it
    lets the launcher remove its temporary files.
    """
    if proc.returncode is not None:
        return
    if os.name != "posix":
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=10
            )
        proc.kill()
        proc.wait()
        return
    try:
        with contextlib.suppress(OSError):  # already gone
            os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass
    finally:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


def run_ytdlp(cmd: List[str], timeout: Optional[int] = None) -> subprocess.CompletedProcess:
    """``subprocess.run`` that ends everything yt-dlp started when interrupted.

    That is on a timeout, Ctrl-C, or a signal turned into ``SystemExit``.
    """
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except BaseException:
        _stop(proc)
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


class YouTube:
    def __init__(
        self,
        log: Log,
        ytdlp: str = "yt-dlp",
        cookies: Optional[str] = None,
        cache: Optional[Cache] = None,
    ) -> None:
        self.log = log
        self.cookies = cookies
        self.cache = cache or Cache(enabled=False)
        if shutil.which(ytdlp) is None:
            raise YtDlpMissing(
                "yt-dlp not found. Install it with `brew install yt-dlp` "
                "(or `pipx install yt-dlp`)."
            )
        self.ytdlp = ytdlp
        # Videos read by yt-dlp and HTTP fetches so far, so batch runs only
        # pause between videos that actually hit YouTube.
        self.requests = 0
        # State of stream_metadata(). `_planned` URLs have not been given to a
        # process yet, `_awaited` ones have but their line has not arrived, and
        # `_ahead` holds full metadata that arrived before it was asked for.
        self._planned: List[str] = []
        self._planned_langs: Optional[List[str]] = None
        self._planned_any_quality = False
        self._awaited: List[str] = []
        self._ahead: Dict[str, Dict[str, Any]] = {}
        self._stream: Optional[subprocess.Popen] = None
        self._reader: Optional[threading.Thread] = None

    # ---------------------------------------------------------------- metadata
    def ytdlp_command(self, options: List[str], urls: List[str]) -> List[str]:
        """yt-dlp argv: options, then ``--``, then URLs.

        The ``--`` keeps a URL from ever being parsed as an option
        (``--exec`` would run a shell command).
        """
        cmd = [self.ytdlp, *options]
        if self.cookies:
            cmd += ["--cookies-from-browser", self.cookies]
        return [*cmd, "--", *urls]

    def _run(
        self, options: List[str], urls: List[str], timeout: int = 180
    ) -> subprocess.CompletedProcess:
        cmd = self.ytdlp_command(options, urls)
        self.log.debug("$ " + " ".join(cmd))
        self.requests += 1
        return run_ytdlp(cmd, timeout=timeout)

    def stream_metadata(
        self, urls: List[str], langs: Optional[List[str]] = None, any_quality: bool = False
    ) -> None:
        """Let :meth:`metadata` read these videos through shared yt-dlp runs.

        Each yt-dlp start costs about a second before it does any work, so one
        process reads up to :data:`STREAM_CHUNK` videos. Its output is read
        line by line while earlier videos are being processed, so the first
        transcript does not wait for the whole playlist. Nothing is fetched
        until :meth:`metadata` asks for a video that is not cached. ``urls``
        must be in the order they will be asked for, ``langs`` and
        ``any_quality`` what :meth:`metadata` will be given. A video that fails here is fetched
        again on its own by :meth:`metadata`, which reports its error
        properly. Call :meth:`close` when done.
        """
        planned: Dict[str, str] = {}
        for url in urls:
            vid = video_id(url)
            if vid:
                planned.setdefault(vid, url)
        self._planned = list(planned.values())
        self._planned_langs = langs
        self._planned_any_quality = any_quality

    def _start_stream(self, url: str) -> None:
        """Start yt-dlp on ``url`` and the planned, uncached videos after it."""
        self.close()
        chunk = [url]
        rest = self._planned[self._planned.index(url) + 1 :]
        looked_at = 0
        deadline = time.monotonic() + STREAM_LOOK_AHEAD_TIME
        for following in rest[:STREAM_LOOK_AHEAD]:
            if len(chunk) == STREAM_CHUNK or time.monotonic() > deadline:
                break
            looked_at += 1
            if (
                not self.cache.has("meta", cache_key(following), ttl=META_TTL)
                and self._reusable_metadata(
                    following, self._planned_langs, self._planned_any_quality
                )
                is None
            ):
                chunk.append(following)
        self._planned, self._awaited = rest[looked_at:], chunk
        cmd = self.ytdlp_command(
            ["-j", "--no-playlist", "--skip-download", "--no-warnings", "--ignore-errors"], chunk
        )
        self.log.debug("$ " + " ".join(cmd))
        # stderr is not needed (failed videos are retried one by one), and an
        # unread pipe would block yt-dlp once it fills up. A session of its own
        # lets _stop() reach everything yt-dlp starts; Ctrl-C and SIGTERM then
        # only reach ytt, which calls close().
        self._stream = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )

    def _read_stream_line(self) -> str:
        """The next output line, or "" when yt-dlp ended, died or got stuck.

        Read in a thread, because whatever yt-dlp started may keep the pipe
        open after yt-dlp itself is gone.
        """
        proc = self._stream
        if proc is None or proc.stdout is None:
            return ""
        lines: List[str] = []
        stdout = proc.stdout
        self._reader = threading.Thread(target=lambda: lines.append(stdout.readline()), daemon=True)
        self._reader.start()
        self._reader.join(STREAM_LINE_TIMEOUT)
        return lines[0] if lines else ""

    def _streamed_metadata(self, url: str) -> Optional[Dict[str, Any]]:
        """Read the stream up to ``url``; ``None`` if yt-dlp has nothing for it.

        yt-dlp prints videos in the order given, so a later video's line means
        that it skipped this one.
        """
        if url in self._planned:
            self._start_stream(url)
        found = None
        while found is None and url in self._awaited:
            line = self._read_stream_line()
            if not line:
                self.close()
                break
            try:
                meta = json.loads(line)
            except ValueError:
                continue
            # A playlist is no video; metadata() then reads the link alone and says so.
            is_video = isinstance(meta, dict) and meta.get("_type") != "playlist"
            vid = str(meta.get("id") or "") if is_video else ""
            position = next((i for i, u in enumerate(self._awaited) if video_id(u) == vid), None)
            if position is None:
                continue
            self.requests += position + 1  # yt-dlp also tried the skipped ones
            got = self._awaited[position]
            wanted = self._awaited.index(url)
            del self._awaited[: position + 1]
            self.cache.set_json(trim_metadata(meta), "meta", cache_key(got))
            if got == url:
                found = meta
            elif position > wanted:
                self._ahead[got] = meta
        if not self._awaited:
            self.close()
        return found

    def close(self) -> None:
        """Stop the streaming yt-dlp, if one is running. Safe to call twice."""
        proc, self._stream = self._stream, None
        self._awaited = []
        if proc is None:
            return
        _stop(proc)
        if self._reader is not None:
            self._reader.join(1)
            if self._reader.is_alive():
                return  # closing the pipe would wait for the reader
        if proc.stdout is not None:
            proc.stdout.close()

    def _cached_metadata(self, url: str, ttl: Optional[int] = None) -> Optional[Dict[str, Any]]:
        meta = self.cache.get_json("meta", cache_key(url), ttl=ttl)
        return meta if meta and video_id(url) in (None, meta.get("id")) else None

    def _reusable_metadata(
        self, url: str, langs: Optional[List[str]], any_quality: bool
    ) -> Optional[Dict[str, Any]]:
        """Expired metadata, if the captions it leads to are in the cache.

        Creator captions in the first language are the best pick there is, so
        they count for as long as the cache keeps them; anything else only for
        :data:`REUSE_META_TTL`, since a better track may have been added.
        Unless ``any_quality``, captions that would send the video to local
        ASR do not count: that needs the full, fresh metadata.
        """
        if langs is None or video_id(url) is None:
            return None  # a link without an ID may lead to another video by now
        meta = self._cached_metadata(url)
        track = self.pick_track(self.tracks(meta), langs) if meta else None
        if meta is None or track is None:
            return None
        settled = track.kind == "manual" and _lang_score(track, langs[:1]) > 0
        if not settled and not self.cache.has("meta", cache_key(url), ttl=REUSE_META_TTL):
            return None
        caption = self._cached_caption(track, url)
        if caption is None:
            return None
        duration_ms = int((meta.get("duration") or 0) * 1000)
        return meta if any_quality or not quality_report(caption[1], duration_ms) else None

    def metadata(
        self, url: str, langs: Optional[List[str]] = None, any_quality: bool = False
    ) -> Dict[str, Any]:
        """yt-dlp's metadata for one video, from the cache when possible.

        Pass the ``langs`` for :meth:`pick_track` when only that track's
        captions are needed. Expired metadata is then good enough if those
        captions are cached, and usable or ``any_quality`` is set.
        """
        if url in self._ahead:
            return self._ahead.pop(url)
        cached = self._cached_metadata(url, ttl=META_TTL)
        if cached is not None:
            self.log.debug("metadata cache hit")
            return cached
        cached = self._reusable_metadata(url, langs, any_quality)
        if cached is not None:
            self.log.debug("reusing expired metadata, captions are cached (--no-cache refetches)")
            return cached
        streamed = self._streamed_metadata(url)
        if streamed is not None:
            return streamed
        proc = self._run(["-J", "--no-playlist", "--skip-download", "--no-warnings"], [url])
        if proc.returncode != 0:
            message = _clean_error(proc.stderr) or "yt-dlp failed to read %s" % url
            if _is_rate_limited(proc.stderr):
                raise RateLimited(message)
            raise VideoError(message)
        try:
            meta = json.loads(proc.stdout)
        except ValueError as exc:
            raise VideoError("could not parse yt-dlp metadata for %s" % url) from exc
        if meta.get("_type") == "playlist":
            raise VideoError("this link is a playlist or channel; add --playlist")
        if video_id(url) in (None, meta.get("id")):
            self.cache.set_json(trim_metadata(meta), "meta", cache_key(url))
        return meta

    def playlist_ids(self, url: str) -> List[str]:
        proc = self._run(
            ["--flat-playlist", "--skip-download", "--print", "%(id)s", "--no-warnings"], [url]
        )
        if proc.returncode != 0:
            raise VideoError(_clean_error(proc.stderr) or "yt-dlp failed to read playlist")
        return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]

    def playlist_entries(self, url: str) -> List[Tuple[str, str]]:
        """``(video_id, title)`` for every video in a playlist, in order.

        Uses yt-dlp's flat listing, so nothing is fetched per video. Private
        or deleted entries keep yt-dlp's placeholder title (for example
        ``[Private video]``); they fail later, one by one, when transcribed.
        """
        proc = self._run(
            [
                "--flat-playlist",
                "--skip-download",
                "--print",
                "%(id)s\t%(title)s",
                "--no-warnings",
            ],
            [url],
        )
        if proc.returncode != 0:
            raise VideoError(_clean_error(proc.stderr) or "yt-dlp failed to read playlist")
        return parse_playlist_entries(proc.stdout)

    # ------------------------------------------------------------------ tracks
    def tracks(self, meta: Dict[str, Any]) -> List[Track]:
        out: List[Track] = []
        for kind, key in (("manual", "subtitles"), ("auto", "automatic_captions")):
            for lang, entries in (meta.get(key) or {}).items():
                if lang.lower() in EXCLUDED_LANGS:
                    continue  # live_chat and friends are not subtitles
                urls: Dict[str, str] = {}
                name = lang
                for entry in entries:
                    fmt = (entry.get("ext") or "").lower()
                    if fmt in CAPTION_FORMATS and entry.get("url"):
                        urls[fmt] = entry["url"]
                    if entry.get("name") and name == lang:
                        name = entry["name"]
                if not urls:
                    continue
                tkind = kind
                if kind == "auto" and "-" in lang and not lang.endswith("-orig"):
                    # e.g. "en-pt" == English audio machine-translated to Portuguese
                    tkind = "auto-translated"
                out.append(
                    Track(
                        lang=lang,
                        name=name,
                        kind=tkind,
                        formats=list(urls),
                        urls=urls,
                        video_id=str(meta.get("id") or ""),
                    )
                )
        return out

    def pick_track(self, tracks: List[Track], langs: List[str]) -> Optional[Track]:
        """Prefer human-authored captions, then YouTube's ASR, then translations."""
        if not tracks:
            return None
        tiers = (
            lambda t: t.kind == "manual",
            lambda t: t.kind == "auto" and not t.is_translation,
            lambda t: t.is_translation,
        )
        for tier in tiers:
            candidates = [t for t in tracks if tier(t)]
            scored = [(_lang_score(t, langs), t) for t in candidates]
            matched = [(s, t) for s, t in scored if s > 0]
            if matched:
                matched.sort(key=lambda st: -st[0])
                return matched[0][1]
            if candidates:
                # No language match: take the video's own original track first.
                originals = [t for t in candidates if t.lang.endswith("-orig")]
                return (originals or candidates)[0]
        return None

    # ----------------------------------------------------------------- payload
    def fetch_text(self, url: str, retries: int = 2, timeout: int = 30) -> str:
        last: Optional[Exception] = None
        timed_out = False  # on any attempt: a reset after a timeout is no recovery
        for attempt in range(retries):
            try:
                req = urllib.request.Request(
                    url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}
                )
                self.requests += 1
                with urllib.request.urlopen(req, timeout=timeout, context=ssl_context()) as resp:
                    return resp.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as exc:
                if exc.code == 429:
                    # Per-IP throttle: one short retry, then surface it so the
                    # caller can fall back or wait instead of hammering.
                    last = exc
                    if attempt + 1 < retries:
                        time.sleep(4.0)
                        continue
                    raise RateLimited("HTTP 429 Too Many Requests") from exc
                last = exc
                if exc.code in (500, 502, 503, 504):
                    time.sleep(1.2 * (attempt + 1))
                    continue
                if timed_out:
                    break
                raise
            except Exception as exc:  # network hiccup
                last = exc
                timed_out = timed_out or _is_timeout(exc)
                time.sleep(0.8 * (attempt + 1))
        cls = CaptionTimeout if timed_out else VideoError
        raise cls("could not fetch caption payload: %s" % last)

    def fetch_track(self, track: Track, video_url: str) -> Tuple[str, Optional[str]]:
        """Fetch a caption payload, preferring direct HTTP over yt-dlp.

        Tries each available format until one yields a payload we can actually
        parse, since YouTube occasionally serves an HTML error page for a track.
        A payload without any cue is neither accepted nor cached while another
        source may still have the captions.
        Returns (payload, format). The format is ``None`` when it is not known
        (cache hits and the yt-dlp fallback), so callers should let
        :func:`parse_any` detect it from the payload.
        """
        payload, fmt, _ = self._fetch(track, video_url)
        return payload, fmt

    def fetch_segments(self, track: Track, video_url: str) -> List[Segment]:
        """Fetch and parse a caption track, parsing the payload only once."""
        payload, fmt, segments = self._fetch(track, video_url)
        return segments if segments is not None else parse_any(payload, fmt)

    def _fetch(
        self, track: Track, video_url: str
    ) -> Tuple[str, Optional[str], Optional[List[Segment]]]:
        video_url = video_link(track.video_id, video_url)  # wherever the link leads by now
        cached = self._cached_caption(track, video_url)
        if cached is not None:
            self.log.debug("caption cache hit (%s)" % track.lang)
            return cached[0], None, cached[1]

        last_exc: Optional[Exception] = None
        empty: Optional[Tuple[str, str]] = None  # first (payload, fmt) without cues
        limited = False
        for fmt in PREFERRED_FORMATS:
            if fmt not in track.urls:
                continue
            try:
                payload = self.fetch_text(track.urls[fmt])
                segments = parse_any(payload, fmt)  # validate before committing
            except RateLimited:
                # Throttled at the IP level — other formats will fail the same
                # way, so go straight to the yt-dlp fallback.
                self.log.debug("rate limited; trying yt-dlp fallback")
                limited = True
                break
            except Exception as exc:
                last_exc = exc
                self.log.debug("format %s unusable for %s: %s" % (fmt, track.lang, exc))
                if isinstance(exc, CaptionTimeout):
                    break
                continue
            if segments:
                self.cache.set_text(payload, "cap", cache_key(video_url), track.lang, track.kind)
                return payload, fmt, segments
            self.log.debug("format %s has no captions for %s" % (fmt, track.lang))
            if empty is None or not _is_empty_track(*empty):
                empty = (payload, fmt)

        if empty is not None and _is_empty_track(*empty):
            return empty[0], empty[1], []
        if not limited:
            self.log.debug("no direct format worked (%s); falling back to yt-dlp" % last_exc)
        try:
            return self._fetch_via_ytdlp(track, video_url), None, None
        except RateLimited:
            raise
        except VideoError as exc:
            if limited:
                raise RateLimited(str(exc)) from exc
            if empty is not None:
                return empty[0], empty[1], []
            raise

    def _cached_caption(self, track: Track, video_url: str) -> Optional[Tuple[str, List[Segment]]]:
        """The cached payload and its segments, if it still holds any caption.

        Older versions cached payloads they could not read; those entries
        parse to nothing and count as misses.
        """
        payload = self.cache.get_text("cap", cache_key(video_url), track.lang, track.kind)
        if payload is None:
            return None
        try:
            segments = parse_any(payload)
        except Exception as exc:
            self.log.debug("cached captions are unreadable: %s" % exc)
            return None
        return (payload, segments) if segments else None

    def _fetch_via_ytdlp(self, track: Track, video_url: str) -> str:
        """Last-resort path: let yt-dlp write one subtitle file, then read it."""
        tmpdir = tempfile.mkdtemp(prefix="ytt-sub-")
        try:
            auto = track.kind != "manual"
            args = [
                "--no-playlist",
                "--skip-download",
                "--sub-format",
                "json3/vtt/srt",
                "--sub-langs",
                track.lang,
                "-o",
                os.path.join(tmpdir, "sub"),
                "--no-warnings",
                "--write-auto-subs" if auto else "--write-subs",
            ]
            try:
                proc = self._run(args, [video_url], timeout=SUBTITLE_TIMEOUT)
            except subprocess.TimeoutExpired as exc:
                raise VideoError(
                    "yt-dlp did not fetch the captions within %d seconds" % SUBTITLE_TIMEOUT
                ) from exc
            files = sorted(glob.glob(os.path.join(tmpdir, "sub*")))
            if not files:
                err = _clean_error(proc.stderr) or "unknown reason"
                if _is_rate_limited(proc.stderr):
                    raise RateLimited(
                        "YouTube rate-limited this request (HTTP 429). Wait a minute "
                        "and retry, or pass --cookies-from-browser to use a session."
                    )
                raise VideoError("no caption file produced: %s" % err)
            with open(files[0], encoding="utf-8", errors="replace") as fh:
                return fh.read()
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


def _clean_error(stderr: str) -> str:
    """Pull the useful line out of yt-dlp's stderr noise."""
    lines = [ln.strip() for ln in (stderr or "").splitlines() if ln.strip()]
    for ln in reversed(lines):
        if ln.startswith("ERROR:"):
            return ln[len("ERROR:") :].strip()
    return lines[-1] if lines else ""
