# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

<!-- [AI-GENERATED] Chatbox agent (claude-opus-5-5); pending human review. -->

## [Unreleased]

### Added

- macOS app: playlists and lists of links now run as a queue, one video at a
  time, with per-video status, cancel, retry, reorder and remove, overall
  progress, Stop/Resume, and import of a `--batch` text file. Each finished
  video joins the Library at once. Unfinished videos are kept across restarts.
- `ytt --list-playlist` prints a playlist's videos as `URL<TAB>title` without
  transcribing, and `--name-with-id` names a single video's output
  `Title [VIDEO_ID].ext`. The app uses both for its queue.

- `ytt demo`: benchmarks speech-to-text engines and models and MLX-LM cleanup
  models on a copyright-free sample voiced on the Mac, recommends a model for
  each, and saves the choice to `~/.config/ytt/config.json` as the new
  default. See `docs/demo.md`.
- macOS app: Benchmark tab that runs `ytt demo` and applies the chosen models.
- `tools/rewrite_with_local_model.py`: MLX-LM runner for `--rewrite-command`,
  referenced by the README but previously missing.
- Review file: a rewrite now also writes `<name>.review.json` with a word-level
  diff of original vs enhanced text, and rewrite protocol v2 lets a runner report
  uncertain spans per segment. Groundwork for the app's diff review screen.
- `tools/rewrite_with_local_model.py` reports changed words the model was unsure
  about (`--unsure-below`, default 0.5) from MLX-LM token probabilities.
- macOS app: after an AI enhancement, a review screen shows each change with
  Accept/Reject, labels "AI unsure" and "Unclear audio" spots, and saves the
  final `<name>.reviewed.txt`. The AI output is now called "Enhanced".
- macOS Library: enhanced transcripts show "Needs review" or "Reviewed", with
  buttons to reopen the review screen and the Reviewed copy.
- "Unclear audio" labels from real data: whisper.cpp (`-ojf`) and mlx-whisper
  (`--word-timestamps True`) word confidence is kept as `conf` in JSON output,
  and the review file marks words under 0.5, both those the AI changed and those
  it left alone.
- HTML review report: every rewrite also writes `<name>.review.html`, a
  self-contained page with both labels, keep/reject per change, and a
  "Download Reviewed" button. `ytt --review-report FILE` rebuilds it.
- `tools/rewrite_with_local_model.py` saves finished chunks, so a rewrite that
  was stopped continues where it left off. The cleaned-up text stays in the
  cache folder for about a week; `ytt --clear-cache` deletes it, and
  `--no-cache` (on `ytt` or the runner) turns saving off.
- `tools/rewrite_with_local_model.py` splits a chunk in half, down to single
  lines, when the reply has the wrong number of lines, instead of repeating the
  same prompt and discarding the whole rewrite. At most 100 extra model calls per
  run. `--keep-original-on-failure` now keeps only the lines that still fail.

### Changed

- The macOS app now needs macOS 14 or newer (was 13). Its view models use
  Swift Observation (`@Observable`), and CI builds it with Xcode 26 on
  `macos-26`.
- Groundwork for the Liquid Glass redesign: `GlassCompat.swift` wraps every
  macOS 26 glass API with a macOS 14/15 fallback. No visible change yet.

- A batch or playlist run where some videos fail now exits `3` instead of `0`.
  The macOS app accepts `3` for batch and playlist runs and keeps the
  transcripts that were written.
- Batches and playlists write the first transcript after a few seconds instead
  of reading every video's details first. Videos are spaced to about 45
  requests a minute at most by default; `--delay` is the shortest pause, and a
  video that takes extra requests is followed by a longer one.
  Stopping `ytt`, also with Cancel in the macOS app, stops `yt-dlp` too.
- Running a video again within a day no longer asks YouTube for its details if
  its captions are cached; creator captions in the first `--langs` language
  count for the whole cache lifetime. `--no-cache` still refetches.
- Every link to a video now shares one cache entry, so a `youtu.be` link or one
  with `&t=90s` no longer fetches a cached video again.

- The path of each file is printed as soon as it is written, also into a pipe
  such as `ytt … | while read -r file`.

### Fixed

- A link copied while a playlist is open (`watch?v=…&list=…`) now gives that
  video. `ytt` used to read the whole playlist and then write nothing.
  `--playlist` still gives all its videos.
- A link to a channel or playlist without `--playlist` now ends with an error
  that says to add it. With local speech recognition, `ytt` could save one
  video's speech under the channel's name.
- A caption server that never answers now usually costs about two minutes per
  video instead of more than seven: after a timeout `ytt` goes straight to
  `yt-dlp` rather than trying every caption format, and stops that after a
  minute.
- One failed caption download no longer leaves an unreadable copy in the cache
  that made the video look caption-less for a week. Such entries left by older
  versions are ignored.

### Fixed

- Malformed captions no longer stall parsing: many unclosed `<` in a VTT or SRT
  cue, or one very long line followed by many short repeats of it, now take
  linear time. Transcripts are unchanged.

## [0.1.0] - 2026-11-03

First packaged release: the `ytt` command-line transcriber and a native macOS app.

### Added

- `ytt` CLI: YouTube transcripts from caption tracks, with optional local
  whisper.cpp fallback. Outputs txt, srt, vtt, json, and md.
- Local context-aware rewriting via `--rewrite-command`, preserving original outputs.
- SwiftUI macOS app (`macos/YTTranscribeApp`) for one-URL transcription, with an
  optional reviewed copy.
- The app bundles `ytt` as a self-contained `ytt.pyz` zipapp
  (`macos/YTTranscribeApp/scripts/bundle-ytt.sh`). Users only need `yt-dlp`
  installed.
- GitHub Actions CI: Python 3.8 and 3.12 unit tests and an XCTest build on macOS.

### Changed

- The app launches `ytt` with Homebrew directories on `PATH`, so `yt-dlp`
  resolves when the app is opened from Finder.

### Known limits

- Requires `yt-dlp` on the system (`brew install yt-dlp`).
- Requires `python3` at build time to package `ytt`.
- The app is unsigned and not notarized. Gatekeeper requires right-click → Open on first launch.
- YouTube may rate-limit bursts of caption requests.
