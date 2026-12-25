"""Tests for tools/rewrite_with_local_model.py using a fake model (no MLX)."""

import contextlib
import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ytt import cache as ytt_cache

HERE = os.path.dirname(__file__)

_spec = importlib.util.spec_from_file_location(
    "rewrite_with_local_model",
    os.path.join(HERE, "..", "tools", "rewrite_with_local_model.py"),
)
runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runner)


class FakeModel:
    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts = []

    def complete(self, system, user, budget):
        self.prompts.append(user)
        return self.replies.pop(0)


def make_request(texts):
    return {
        "title": "T",
        "language": "en",
        "instructions": "fix",
        "segments": [{"index": i, "text": t} for i, t in enumerate(texts)],
    }


class TestParse(unittest.TestCase):
    def test_plain_array(self):
        self.assertEqual(runner.parse_response('["a", "b"]', 2), ["a", "b"])

    def test_fenced_and_chatty(self):
        raw = 'Sure!\n```json\n["a", "b"]\n```'
        self.assertEqual(runner.parse_response(raw, 2), ["a", "b"])

    def test_segments_object_and_think_block(self):
        raw = '<think>["x"]</think>{"segments": [{"text": "a"}]}'
        self.assertEqual(runner.parse_response(raw, 1), ["a"])

    def test_wrong_count_and_garbage(self):
        with self.assertRaises(runner.RewriteError):
            runner.parse_response('["a"]', 2)
        with self.assertRaises(runner.RewriteError):
            runner.parse_response("no json here", 1)

    def test_half_an_escaped_emoji_is_invalid(self):
        self.assertEqual(runner.parse_response(r'["\ud83d\ude00"]', 1), ["\U0001f600"])
        for raw in (r'["a", "\ud83d"]', r'["\ud83d", "\ude00"]'):
            with self.assertRaises(runner.RewriteError):
                runner.parse_response(raw, 2)


class TestRewrite(unittest.TestCase):
    def test_chunks_and_context(self):
        model = FakeModel(['["A", "B"]', '["C"]'])
        out = runner.rewrite(make_request(["a", "b", "c"]), model, chunk_size=2, context=1)
        self.assertEqual([s["text"] for s in out["segments"]], ["A", "B", "C"])
        self.assertIn("Later segments", model.prompts[0])
        self.assertIn("Earlier segments", model.prompts[1])

    def test_retry_then_success(self):
        model = FakeModel(["oops", '["A"]'])
        out = runner.rewrite(make_request(["a"]), model, retries=1)
        self.assertEqual(out["segments"], [{"text": "A"}])

    def test_failure_raises_or_keeps_original(self):
        with self.assertRaises(runner.RewriteError):
            runner.rewrite(make_request(["a"]), FakeModel(["x", "x"]), retries=1)
        out = runner.rewrite(
            make_request(["a"]),
            FakeModel(["x", "x"]),
            retries=1,
            keep_original_on_failure=True,
        )
        self.assertEqual(out["segments"], [{"text": "a"}])


class PickyModel:
    """Merges two lines whenever ``bad(lines)`` is true."""

    def __init__(self, bad):
        self.bad = bad
        self.sizes = []

    def complete(self, system, user, budget):
        lines = json.loads(user.split("items):\n", 1)[1].split("\n\nReturn", 1)[0])
        self.sizes.append(len(lines))
        out = [line.upper() for line in lines]
        return json.dumps(out[1:] if self.bad(lines) else out)


class TestSplit(unittest.TestCase):
    TEXTS = tuple("line %d" % i for i in range(80))

    def rewrite(self, bad, **options):
        model = PickyModel(bad)
        with mock.patch("sys.stderr", io.StringIO()):
            try:
                out = runner.rewrite(make_request(self.TEXTS), model, **options)
            except runner.RewriteError as exc:
                return model, str(exc)
        return model, [s["text"] for s in out["segments"]]

    def test_bad_chunk_is_split_and_the_rest_untouched(self):
        model, out = self.rewrite(lambda lines: len(lines) > 1 and "line 50" in lines)
        self.assertEqual(out, [t.upper() for t in self.TEXTS])
        self.assertEqual(model.sizes[:4], [40, 40, 20, 10])
        self.assertLessEqual(len(model.sizes), 2 + 11)

    def test_line_that_fails_alone_ends_the_run_or_keeps_only_itself(self):
        def bad(lines):
            return "line 50" in lines

        _, error = self.rewrite(bad)
        self.assertIn("returned 0 segments; expected 1", error)
        model, out = self.rewrite(bad, keep_original_on_failure=True)
        want = [t.upper() for t in self.TEXTS]
        want[50] = "line 50"
        self.assertEqual(out, want)
        self.assertEqual(model.sizes.count(1), 2 + 1)  # tried twice, plus its neighbor

    def test_extra_calls_are_capped(self):
        def bad(lines):
            return len(lines) > 1

        model, error = self.rewrite(bad)
        self.assertIn("limit of 100 extra model calls", error)
        self.assertEqual(len(model.sizes), 2 + 100)
        model, out = self.rewrite(bad, keep_original_on_failure=True)
        self.assertEqual(len(model.sizes), 2 + 100)
        self.assertEqual(out[:40], [t.upper() for t in self.TEXTS[:40]])
        self.assertEqual([t.lower() for t in out], list(self.TEXTS))
        self.assertEqual(out[-1], "line 79")


def scored(text, low_word=None, low=0.2):
    """ScoredText where every char has p=0.99, except those of ``low_word``."""
    probs = [0.99] * len(text)
    if low_word:
        at = text.index(low_word)
        for i in range(at, at + len(low_word)):
            probs[i] = low
    return runner.ScoredText(text, probs)


class TestUncertainSpans(unittest.TestCase):
    def test_low_probability_changed_word_is_reported(self):
        model = FakeModel([scored('["They are going home"]', low_word="They")])
        out = runner.rewrite(make_request(["their going home"]), model)
        item = out["segments"][0]
        self.assertEqual(item["text"], "They are going home")
        self.assertEqual(
            item["uncertain"],
            [{"start": 0, "end": 4, "score": 0.2, "reason": "low token probability"}],
        )

    def test_unchanged_low_probability_word_is_not_reported(self):
        model = FakeModel([scored('["their going home"]', low_word="going")])
        out = runner.rewrite(make_request(["their going home"]), model)
        self.assertEqual(out["segments"], [{"text": "their going home"}])

    def test_confident_edit_and_threshold_zero_report_nothing(self):
        model = FakeModel([scored('["They are going"]')])
        out = runner.rewrite(make_request(["their going"]), model)
        self.assertEqual(out["segments"], [{"text": "They are going"}])
        model = FakeModel([scored('["They are going"]', low_word="They")])
        out = runner.rewrite(make_request(["their going"]), model, unsure_below=0)
        self.assertEqual(out["segments"], [{"text": "They are going"}])

    def test_spans_map_to_the_right_segment_in_a_chunk(self):
        model = FakeModel([scored('["a b", "Their is late"]', low_word="Their")])
        out = runner.rewrite(make_request(["a b", "there is late"]), model)
        self.assertNotIn("uncertain", out["segments"][0])
        self.assertEqual(out["segments"][1]["uncertain"][0]["start"], 0)

    def test_escaped_text_skips_scoring_instead_of_misaligning(self):
        model = FakeModel([scored('["say \\"hi\\" now"]', low_word="hi")])
        out = runner.rewrite(make_request(["say hi now"]), model)
        self.assertNotIn("uncertain", out["segments"][0])

    def test_plain_string_models_still_work(self):
        out = runner.rewrite(make_request(["a"]), FakeModel(['["A"]']))
        self.assertEqual(out["segments"], [{"text": "A"}])


class SavedModel:
    """Upper-cases each line; counts calls and can stop like a killed run."""

    def __init__(self, identity="rev1", stop_after=None):
        self.identity = identity
        self.stop_after = stop_after
        self.calls = 0

    def complete(self, system, user, budget):
        if self.calls == self.stop_after:
            raise KeyboardInterrupt
        self.calls += 1
        lines = json.loads(user.split("items):\n", 1)[1].split("\n\nReturn", 1)[0])
        return scored(json.dumps([line.upper() for line in lines]), low_word="LINE")


class TestSavedChunks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ytt-runner-test-")
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        env = mock.patch.dict(os.environ, {"XDG_CACHE_HOME": self.home, "YTT_NO_CACHE": ""})
        env.start()
        self.addCleanup(env.stop)
        self.request = make_request(["line %d" % i for i in range(10)])

    def run_main(self, model, *argv, request=None):
        """(model calls, stdout text) of one run with five two-line chunks."""
        stdout = io.StringIO()
        before = model.calls
        with mock.patch("sys.stdin", io.StringIO(json.dumps(request or self.request))), mock.patch(
            "sys.stdout", stdout
        ), mock.patch("sys.stderr", io.StringIO()) as self.stderr, contextlib.suppress(
            KeyboardInterrupt
        ):
            runner.main(
                ["--chunk-size", "2", *argv], model_factory=lambda name, max_tokens=None: model
            )
        return model.calls - before, stdout.getvalue()

    def files(self):
        root = os.path.join(self.home, "yt-transcribe")
        return [os.path.join(root, n) for n in sorted(os.listdir(root))]

    def test_stopped_run_continues_with_identical_output(self):
        _, fresh = self.run_main(SavedModel(), "--no-cache")
        self.assertIn("uncertain", fresh)
        self.assertEqual(self.run_main(SavedModel(stop_after=4)), (4, ""))
        self.assertEqual(self.run_main(SavedModel()), (1, fresh))
        self.assertEqual(self.run_main(SavedModel()), (0, fresh))

    def test_anything_that_changes_the_result_misses(self):
        self.run_main(SavedModel())
        titled = dict(self.request, title="Other")
        self.assertEqual(self.run_main(SavedModel("rev2"))[0], 5)
        self.assertEqual(self.run_main(SavedModel(), "--max-tokens", "99")[0], 5)
        self.assertEqual(self.run_main(SavedModel(), "--unsure-below", "0")[0], 5)
        self.assertEqual(self.run_main(SavedModel(), request=titled)[0], 5)
        with mock.patch.object(runner, "SYSTEM_PROMPT", "other"):
            self.assertEqual(self.run_main(SavedModel())[0], 5)
        with mock.patch.object(runner, "CACHE_FORMAT", -1):
            self.assertEqual(self.run_main(SavedModel())[0], 5)
        self.assertEqual(self.run_main(SavedModel())[0], 0)

    def test_half_an_escaped_emoji_is_asked_again_and_never_saved(self):
        model = SavedModel()
        good = model.complete
        replies = [r'["\ud83d"]']
        model.complete = lambda *args: replies.pop() if replies else good(*args)
        request = make_request(["line"])
        _, out = self.run_main(model, request=request)
        self.assertEqual(json.loads(out.encode("utf-8"))["segments"][0]["text"], "LINE")
        self.assertEqual(self.run_main(model, request=request), (0, out))

    def test_no_cache_flag_and_variable(self):
        self.run_main(SavedModel(), "--no-cache")
        with mock.patch.dict(os.environ, {"YTT_NO_CACHE": "1"}):
            self.run_main(SavedModel())
        self.assertFalse(os.path.exists(os.path.join(self.home, "yt-transcribe")))

    def test_unknown_model_version_is_not_saved(self):
        self.run_main(SavedModel(identity=None))
        self.assertFalse(os.path.exists(os.path.join(self.home, "yt-transcribe")))

    def test_damaged_and_expired_entries_are_misses(self):
        _, fresh = self.run_main(SavedModel())
        damaged = ["", "{nope", '[{"text": "one"}]', '[{"text": 1}, {"text": 2}]']
        for path, content in zip(self.files(), damaged):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(content)
        old = time.time() - runner.CACHE_TTL - 60
        os.utime(self.files()[4], (old, old))
        self.assertEqual(self.run_main(SavedModel()), (5, fresh))

    def test_unwritable_cache_never_fails_the_rewrite(self):
        with mock.patch.object(runner.os, "replace", side_effect=OSError("disk full")):
            calls, out = self.run_main(SavedModel())
        self.assertEqual((calls, len(json.loads(out)["segments"])), (5, 10))
        self.assertEqual(self.stderr.getvalue().count("disk full"), 1)
        self.assertEqual(self.files(), [])
        blocker = os.path.join(self.home, "file")
        open(blocker, "w").close()
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": blocker}):
            self.assertEqual(self.run_main(SavedModel()), (5, out))

    def test_split_chunk_is_saved_only_when_every_line_worked(self):
        for bad_alone, calls_again in ((False, 0), (True, 3)):
            request = make_request(["a", "bad %s" % bad_alone])

            def bad(lines, alone=bad_alone):
                return "bad" in lines[-1] and (alone or len(lines) > 1)

            counts = []
            for _ in range(2):
                model = PickyModel(bad)
                model.identity, model.calls = "rev1", 0
                _, out = self.run_main(model, "--keep-original-on-failure", request=request)
                counts.append(len(model.sizes))
            self.assertEqual(counts[1], calls_again)
            self.assertEqual(json.loads(out)["segments"][0]["text"], "A")

    def test_files_are_private_and_reached_by_ytt_cache(self):
        self.run_main(SavedModel())
        self.assertEqual(runner.cache_dir(), ytt_cache.cache_dir())
        self.assertEqual(runner.CACHE_TTL, ytt_cache.DEFAULT_TTL)
        self.assertEqual({stat.S_IMODE(os.stat(p).st_mode) for p in self.files()}, {0o600})
        old = time.time() - runner.CACHE_TTL - 60
        os.utime(self.files()[0], (old, old))
        cache = ytt_cache.Cache()  # prunes on creation
        self.assertEqual(len([p for p in self.files() if "rewrite-" in p]), 4)
        cache.clear()
        self.assertEqual(self.files(), [])


class TestModelIdentity(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ytt-runner-test-")
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def write(self, *parts, text="x"):
        path = os.path.join(self.dir, *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def test_hugging_face_revision(self):
        with mock.patch.dict(os.environ, {"HF_HUB_CACHE": self.dir, "MLXLM_USE_MODELSCOPE": ""}):
            self.assertIsNone(runner.model_identity("org/model"))
            self.write("models--org--model", "refs", "main", text="aaa")
            self.assertIsNone(runner.model_identity("org/model"))  # no such snapshot
            self.write("models--org--model", "snapshots", "aaa", "config.json")
            self.assertEqual(runner.model_identity("org/model"), ["org/model", "aaa"])

    def test_local_folder_follows_size_and_mtime(self):
        path = self.write("local", "model.safetensors")
        folder = os.path.dirname(path)
        os.utime(path, (1000, 1000))
        first = runner.model_identity(folder)
        self.assertEqual(first, runner.model_identity(folder))
        os.utime(path, (2000, 2000))
        second = runner.model_identity(folder)
        self.write("local", "model.safetensors", text="xy")
        os.utime(path, (2000, 2000))
        third = runner.model_identity(folder)
        self.assertNotEqual(first, second)
        self.assertNotEqual(second, third)


class TestMain(unittest.TestCase):
    def run_main(self, request, replies, argv=()):
        stdout = io.StringIO()
        model = FakeModel(replies)
        with mock.patch("sys.stdin", io.StringIO(json.dumps(request))), mock.patch(
            "sys.stdout", stdout
        ):
            code = runner.main(list(argv), model_factory=lambda name, max_tokens=None: model)
        return code, stdout.getvalue()

    def test_success_emits_only_json(self):
        code, out = self.run_main(make_request(["their going"]), ['["They are going"]'])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"segments": [{"text": "They are going"}]})

    def test_empty_segments_skip_model_load(self):
        stdout = io.StringIO()

        def boom(*a, **k):
            raise AssertionError("model should not load")

        with mock.patch("sys.stdin", io.StringIO('{"segments": []}')), mock.patch(
            "sys.stdout", stdout
        ):
            self.assertEqual(runner.main([], model_factory=boom), 0)
        self.assertEqual(json.loads(stdout.getvalue()), {"segments": []})

    def test_failure_exit_code(self):
        code, out = self.run_main(make_request(["a"]), ["x", "x"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")

    def test_bad_request(self):
        with mock.patch("sys.stdin", io.StringIO("not json")):
            self.assertEqual(runner.main([], model_factory=None), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
