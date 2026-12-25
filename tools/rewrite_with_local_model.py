#!/usr/bin/env python3
"""Clean up a ytt transcript with a local MLX-LM model on Apple silicon.

This is a runner for ``ytt --rewrite-command``. It reads the rewrite request
JSON on stdin and writes ``{"segments": [{"text": ...}, ...]}`` on stdout,
with exactly one item per input segment. See docs/local-rewriting.md.

Usage:

    pip install mlx-lm
    ytt URL -f txt srt --rewrite-command \\
        python3 tools/rewrite_with_local_model.py --model MODEL

The transcript is rewritten in chunks so that long videos fit in the model's
context. Each chunk also sees a few segments before and after it, as read-only
context. If the model returns a chunk with the wrong number of segments, the
chunk is split in half, down to single lines, with at most MAX_EXTRA_CALLS
extra model calls per run. If a line still fails, the runner exits non-zero so
ytt keeps only the original transcript (or, with --keep-original-on-failure,
that line keeps its original wording).

When the model can score its output, each changed word whose lowest token
probability is under --unsure-below is reported in an optional ``uncertain``
list on its segment (protocol v2), which ytt turns into "AI unsure" marks.

Finished chunks are saved in ytt's cache folder for a week, so a rewrite that
was stopped (timeout, cancel, crash) continues where it left off. --no-cache
turns that off; ``ytt --clear-cache`` deletes the saved text.

Diagnostics go to stderr. stdout carries only the response JSON.
"""

import argparse
import contextlib
import difflib
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time

DEFAULT_MODEL = "mlx-community/Qwen2.5-3B-Instruct-4bit"


def saved_model():
    """Model picked with ``ytt demo``: $YTT_LLM_MODEL, then the ytt config file."""
    env = os.environ.get("YTT_LLM_MODEL")
    if env:
        return env
    path = os.environ.get("YTT_CONFIG")
    if not path:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
        path = os.path.join(base, "ytt", "config.json")
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as fh:
            value = json.load(fh).get("llm_model")
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, str) and value else None


DEFAULT_CHUNK_SIZE = 40
DEFAULT_CONTEXT = 3
DEFAULT_RETRIES = 1
# Splits and retries per run. A 40-line chunk with one bad line needs about 11;
# one split all the way down needs 78. A model that cannot batch stops here.
MAX_EXTRA_CALLS = 100
DEFAULT_UNSURE_BELOW = 0.5

# Saved chunks. Bump CACHE_FORMAT when parsing, scoring or the stored shape changes.
CACHE_FORMAT = 1
CACHE_TTL = 7 * 24 * 3600  # one week, like ytt's captions
NO_CACHE_ENV = "YTT_NO_CACHE"  # set by ytt --no-cache

SYSTEM_PROMPT = (
    "You clean up speech transcripts. You fix misheard words, homophones, "
    "grammar, capitalization, and punctuation using the surrounding context. "
    "You never add facts, summarize, translate, or merge or split segments. "
    "You reply with JSON only."
)


class RewriteError(Exception):
    """A chunk could not be rewritten into a valid response."""


def log(message):
    print("rewrite_with_local_model: %s" % message, file=sys.stderr)


def chunk_ranges(count, size):
    """Return (start, end) index pairs covering ``count`` items."""
    size = max(1, size)
    return [(start, min(start + size, count)) for start in range(0, count, size)]


def build_prompt(request, segments, start, end, context):
    """Build the user message for segments[start:end]."""
    before = [s["text"] for s in segments[max(0, start - context) : start]]
    after = [s["text"] for s in segments[end : end + context]]
    lines = [s["text"] for s in segments[start:end]]
    parts = []
    if request.get("title"):
        parts.append("Video title: %s" % request["title"])
    if request.get("language"):
        parts.append("Language: %s (keep this language)" % request["language"])
    if request.get("instructions"):
        parts.append("Task: %s" % request["instructions"])
    if before:
        parts.append(
            "Earlier segments, for context only (do not return them):\n"
            + json.dumps(before, ensure_ascii=False)
        )
    if after:
        parts.append(
            "Later segments, for context only (do not return them):\n"
            + json.dumps(after, ensure_ascii=False)
        )
    parts.append(
        "Segments to clean up (%d items):\n%s" % (len(lines), json.dumps(lines, ensure_ascii=False))
    )
    parts.append(
        "Return a JSON array of exactly %d strings, one per segment above, in "
        "the same order. Keep each segment about the same length so subtitle "
        "timing still fits. If a segment needs no change, return it unchanged." % len(lines)
    )
    return "\n\n".join(parts)


_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)


def parse_response(text, expected):
    """Extract a list of ``expected`` strings from model output."""
    text = _THINK_RE.sub("", text).strip()
    decoder = json.JSONDecoder()
    for match in re.finditer(r"[\[{]", text):
        try:
            value, _ = decoder.raw_decode(text, match.start())
        except ValueError:
            continue
        if isinstance(value, dict):
            value = value.get("segments")
        if not isinstance(value, list):
            continue
        items = []
        for item in value:
            if isinstance(item, dict):
                item = item.get("text")
            if not isinstance(item, str):
                break
            items.append(item.strip())
        else:
            if len(items) == expected:
                try:
                    "".join(items).encode("utf-8")
                except UnicodeEncodeError as exc:
                    # Half of an escaped emoji, such as "\ud83d".
                    raise RewriteError("model returned text that is not valid Unicode") from exc
                return items
            raise RewriteError("model returned %d segments; expected %d" % (len(items), expected))
    raise RewriteError("model output did not contain a JSON array of strings")


def cache_dir():
    """ytt's cache folder, or None if it cannot be used.

    Same location rules as ``ytt.cache.cache_dir``, repeated because this file
    must run without the ytt package. There is no temp-folder fallback: text
    left there would be out of reach of ``ytt --clear-cache``.
    """
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    path = os.path.join(base, "yt-transcribe")
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(path, 0o700)
        fd, probe = tempfile.mkstemp(dir=path, prefix=".write-test-")
        os.close(fd)
        os.remove(probe)
    except OSError:
        return None
    return path


def model_identity(name):
    """What tells one set of model weights from another, or None if unknown.

    A local folder is known by its files' sizes and mtimes, a Hugging Face
    repo by the commit its ``main`` points to. Call this after loading: the
    load is what may download a newer commit.
    """
    try:
        if os.path.exists(name):
            files = []
            for folder, dirs, names in os.walk(name):
                dirs.sort()
                for entry in sorted(names):
                    path = os.path.join(folder, entry)
                    info = os.stat(path)
                    files.append([os.path.relpath(path, name), info.st_size, info.st_mtime_ns])
            return [os.path.realpath(name), files] if files else None
        if os.environ.get("MLXLM_USE_MODELSCOPE", "").lower() == "true":
            return None
        hub = os.environ.get("HF_HUB_CACHE") or os.environ.get("HUGGINGFACE_HUB_CACHE")
        if not hub:
            base = os.environ.get("XDG_CACHE_HOME") or os.path.join("~", ".cache")
            home = os.environ.get("HF_HOME") or os.path.join(base, "huggingface")
            hub = os.path.join(home, "hub")
        repo = os.path.join(
            os.path.expandvars(os.path.expanduser(hub)), "models--" + name.replace("/", "--")
        )
        with open(os.path.join(repo, "refs", "main"), encoding="utf-8") as fh:
            revision = fh.read().strip()
        if revision and os.path.isdir(os.path.join(repo, "snapshots", revision)):
            return [name, revision]
    except (OSError, ValueError):
        pass
    return None


def valid_items(items, expected):
    """True if ``items`` has the shape :func:`chunk_items` returns."""
    return (
        isinstance(items, list)
        and len(items) == expected
        and all(
            isinstance(item, dict)
            and isinstance(item.get("text"), str)
            and isinstance(item.get("uncertain", []), list)
            for item in items
        )
    )


class ChunkCache:
    """Finished chunks on disk, one flat file each. Never raises on I/O errors."""

    def __init__(self, root, *base):
        self.root = root
        self.base = [CACHE_FORMAT, *base]
        self._warned = False

    def _path(self, parts):
        key = json.dumps([*self.base, *parts]).encode("ascii")
        return os.path.join(self.root, "rewrite-%s.json" % hashlib.sha256(key).hexdigest())

    def get(self, expected, *parts):
        """The saved items, or None if missing, expired or damaged."""
        path = self._path(parts)
        try:
            if time.time() - os.path.getmtime(path) > CACHE_TTL:
                return None
            with open(path, encoding="utf-8") as fh:
                items = json.load(fh)
        except (OSError, ValueError, RecursionError):
            return None
        return items if valid_items(items, expected) else None

    def put(self, items, *parts):
        tmp = ""
        try:
            # mkstemp: a unique 0600 file, so no other run or user can touch it.
            fd, tmp = tempfile.mkstemp(dir=self.root, prefix=".tmp-")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(items, fh)
            os.replace(tmp, self._path(parts))
        except OSError as exc:
            if tmp:
                with contextlib.suppress(OSError):
                    os.remove(tmp)
            if not self._warned:
                self._warned = True
                log("could not save finished chunks: %s" % exc)


class ScoredText(str):
    """Model output plus, optionally, the probability of each output character.

    ``char_probs[i]`` is the probability the model gave the token that
    produced character ``i``. Models that cannot score output return plain
    ``str``, and the rewrite then simply reports no uncertain spans.
    """

    def __new__(cls, text, char_probs=None):
        obj = super().__new__(cls, text)
        obj.char_probs = char_probs
        return obj


def locate_items(raw, items):
    """Start offset of each item's text inside the raw model output.

    Items are searched in order, as JSON-escaped text, after any ``</think>``
    block. An item that cannot be found gets ``None`` and no uncertainty.
    """
    cursor = raw.rfind("</think>")
    cursor = 0 if cursor < 0 else cursor + len("</think>")
    offsets = []
    for item in items:
        needle = json.dumps(item, ensure_ascii=False)[1:-1]
        at = raw.find(needle, cursor) if item else -1
        if at >= 0:
            cursor = at + len(needle)
            # JSON escapes shift character positions; only plain text maps 1:1.
            offsets.append(at if needle == item else None)
        else:
            offsets.append(None)
    return offsets


def unsure_spans(original, text, probs, threshold):
    """Character spans of ``text`` the model was unsure about.

    Only words the model changed count: unchanged words were not its
    decision. ``probs`` holds one probability per character of ``text``.
    """
    if not probs or threshold <= 0 or not text:
        return []
    old = original.split()
    words = [(m.group(), m.start(), m.end()) for m in re.finditer(r"\S+", text)]
    changed = set()
    matcher = difflib.SequenceMatcher(a=old, b=[w[0] for w in words], autojunk=False)
    for op, _, _, j1, j2 in matcher.get_opcodes():
        if op != "equal":
            changed.update(range(j1, j2))
    spans = []
    for i, (_, start, end) in enumerate(words):
        if i not in changed:
            continue
        low = min(probs[start:end], default=1.0)
        if low < threshold:
            spans.append(
                {
                    "start": start,
                    "end": end,
                    "score": round(low, 3),
                    "reason": "low token probability",
                }
            )
    return spans


class MLXModel:
    """Thin wrapper around mlx_lm so tests can swap in a fake model."""

    def __init__(self, name, max_tokens=None):
        try:
            import mlx_lm
            from mlx_lm import load, stream_generate
        except ImportError as exc:
            raise SystemExit(
                "rewrite_with_local_model: mlx-lm is not installed. Install it "
                "on an Apple silicon Mac with: python3 -m pip install mlx-lm"
            ) from exc
        log("loading %s" % name)
        self._stream_generate = stream_generate
        self._model, self._tokenizer = load(name)
        self._max_tokens = max_tokens
        weights = model_identity(name)
        self.identity = weights and [weights, getattr(mlx_lm, "__version__", None)]

    def complete(self, system, user, budget):
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        prompt = self._tokenizer.apply_chat_template(
            messages, add_generation_prompt=True, enable_thinking=False
        )
        pieces, probs = [], []
        for step in self._stream_generate(
            self._model,
            self._tokenizer,
            prompt,
            max_tokens=self._max_tokens or budget,
        ):
            pieces.append(step.text)
            try:
                p = math.exp(float(step.logprobs[step.token]))
            except Exception:  # scoring is advisory; never fail the rewrite
                p = 1.0
            probs.extend([p] * len(step.text))
        return ScoredText("".join(pieces), probs)


def token_budget(lines):
    """Rough output-token allowance for a chunk: input size plus headroom."""
    chars = sum(len(line) for line in lines)
    return chars // 2 + 16 * len(lines) + 256


def chunk_items(raw, lines, items, threshold):
    """Response items for one chunk, with ``uncertain`` spans where scored."""
    probs = getattr(raw, "char_probs", None)
    offsets = locate_items(raw, items) if probs else [None] * len(items)
    out = []
    for line, text, at in zip(lines, items, offsets):
        item = {"text": text}
        if at is not None:
            spans = unsure_spans(line, text, probs[at : at + len(text)], threshold)
            if spans:
                item["uncertain"] = spans
        out.append(item)
    return out


def rewrite(
    request,
    model,
    chunk_size=DEFAULT_CHUNK_SIZE,
    context=DEFAULT_CONTEXT,
    retries=DEFAULT_RETRIES,
    keep_original_on_failure=False,
    unsure_below=DEFAULT_UNSURE_BELOW,
    cache=None,
):
    """Return the response payload for a ytt rewrite request.

    ``cache`` is an optional :class:`ChunkCache` that keeps finished chunks.
    """
    segments = request.get("segments")
    if not isinstance(segments, list):
        raise RewriteError("request has no segments array")
    extra_calls = MAX_EXTRA_CALLS

    def solve(start, end, extra):
        """(items, complete) for segments[start:end], halved while the reply is
        invalid. ``extra`` marks calls that count against MAX_EXTRA_CALLS."""
        nonlocal extra_calls
        lines = [s["text"] for s in segments[start:end]]
        prompt = build_prompt(request, segments, start, end, context)
        budget = token_budget(lines)
        key = (SYSTEM_PROMPT, prompt, budget, unsure_below)
        saved = cache.get(len(lines), *key) if cache else None
        if saved is not None:
            return saved, True
        where = "lines %d-%d" % (start + 1, end)
        error = None
        # The same prompt tends to give the same reply, so only a single line,
        # which cannot be split, is asked again.
        for _ in range(1 if len(lines) > 1 else retries + 1):
            if extra:
                if not extra_calls:
                    break
                extra_calls -= 1
            extra = True
            try:
                raw = model.complete(SYSTEM_PROMPT, prompt, budget)
                items = parse_response(raw, len(lines))
            except RewriteError as exc:
                error = exc
                log("%s failed: %s" % (where, exc))
                continue
            items = chunk_items(raw, lines, items, unsure_below)
            if cache:
                cache.put(items, *key)
            return items, True
        if len(lines) > 1 and extra_calls:
            middle = (start + end) // 2
            left, left_complete = solve(start, middle, True)
            right, right_complete = solve(middle, end, True)
            items, complete = left + right, left_complete and right_complete
            if cache and complete:
                cache.put(items, *key)
            return items, complete
        if not extra_calls:
            error = RewriteError(
                "%s: %s (limit of %d extra model calls reached)"
                % (where, error or "not tried", MAX_EXTRA_CALLS)
            )
        if not keep_original_on_failure:
            raise error
        log("%s: original text kept" % where)
        return [{"text": line} for line in lines], False

    out = []
    ranges = chunk_ranges(len(segments), chunk_size)
    for n, (start, end) in enumerate(ranges, 1):
        out.extend(solve(start, end, False)[0])
        log("chunk %d/%d done" % (n, len(ranges)))
    return {"segments": out}


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="ytt rewrite runner that cleans up transcripts with MLX-LM.",
    )
    parser.add_argument(
        "--model",
        default=saved_model() or DEFAULT_MODEL,
        help="MLX model repo or local path (default: %(default)s; "
        "set with `ytt demo` or $YTT_LLM_MODEL)",
    )
    parser.add_argument(
        "--chunk-size",
        type=int,
        default=DEFAULT_CHUNK_SIZE,
        help="segments per model call (default: %(default)s)",
    )
    parser.add_argument(
        "--context",
        type=int,
        default=DEFAULT_CONTEXT,
        help="neighboring segments shown as read-only context (default: %(default)s)",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=DEFAULT_RETRIES,
        help="extra attempts for a line that still fails on its own (default: %(default)s)",
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=None,
        help="fixed generation limit per chunk (default: estimated from the chunk)",
    )
    parser.add_argument(
        "--unsure-below",
        type=float,
        default=DEFAULT_UNSURE_BELOW,
        help="report a changed word as uncertain when its lowest token "
        "probability is under this value; 0 turns it off (default: %(default)s)",
    )
    parser.add_argument(
        "--keep-original-on-failure",
        action="store_true",
        help="keep the original text of lines that still fail instead of failing the whole rewrite",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="neither reuse nor save finished chunks (ytt --no-cache does the same)",
    )
    return parser.parse_args(argv)


def open_cache(args, model):
    """The chunk cache for this run, or None when it is off or unsafe to use."""
    if args.no_cache or os.environ.get(NO_CACHE_ENV, "0") not in ("", "0"):
        return None
    identity = getattr(model, "identity", None)
    if identity is None:
        log("cannot tell which model version this is; finished chunks are not saved")
        return None
    root = cache_dir()
    if root is None:
        log("cache folder is not writable; finished chunks are not saved")
        return None
    return ChunkCache(root, identity, args.max_tokens)


def main(argv=None, model_factory=MLXModel):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        request = json.load(sys.stdin)
    except ValueError as exc:
        log("invalid request JSON: %s" % exc)
        return 2
    if not isinstance(request, dict):
        log("request must be a JSON object")
        return 2
    segments = request.get("segments") or []
    if not segments:
        json.dump({"segments": []}, sys.stdout)
        return 0
    model = model_factory(args.model, max_tokens=args.max_tokens)
    try:
        response = rewrite(
            request,
            model,
            chunk_size=args.chunk_size,
            context=args.context,
            retries=max(0, args.retries),
            keep_original_on_failure=args.keep_original_on_failure,
            unsure_below=args.unsure_below,
            cache=open_cache(args, model),
        )
    except RewriteError as exc:
        log("rewrite failed: %s" % exc)
        return 1
    json.dump(response, sys.stdout, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
