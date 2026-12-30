"""Malformed captions must not cost quadratic time. Counts work, not seconds."""

import os
import random
import re
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ytt import captions, segments
from ytt.segments import Segment

CUE = "00:00:01.000 --> 00:00:02.000\n"


def _reference_dedupe(segs):
    """The rules of _dedupe, working out the previous key afresh every time."""
    out = []
    for seg in segs:
        key = segments._norm_key(seg.text)
        if not key:
            continue
        if out:
            pkey = segments._norm_key(out[-1].text)
            if key == pkey:
                if seg.duration_ms > out[-1].duration_ms:
                    out[-1] = seg
                continue
            if key.startswith(pkey):
                out[-1] = seg
                continue
            if pkey.startswith(key):
                continue
        out.append(seg)
    return out


class TestUnclosedTags(unittest.TestCase):
    def test_regex_never_scans_past_the_last_closing_bracket(self):
        unclosed = "<" * 5000
        for parse, head in ((captions.parse_vtt, "WEBVTT\n\n"), (captions.parse_srt, "1\n")):
            for body, expected in (
                ("hi " + unclosed, "hi " + unclosed),
                ("<i>hi</i> " + unclosed, "hi " + unclosed),
            ):
                with self.subTest(parse=parse.__name__, body=body[:12]):
                    tag_re = mock.Mock(wraps=captions._TAG_RE)
                    with mock.patch.object(captions, "_TAG_RE", tag_re):
                        segs = parse(head + CUE + body)
                    self.assertEqual([s.text for s in segs], [expected])
                    # Text ending in ">" (or empty) leaves no "<" unclosed, so
                    # the regex never rescans to the end of the cue.
                    scanned = [call[0][1] for call in tag_re.sub.call_args_list]
                    self.assertEqual(len(scanned), 1)
                    self.assertIn(scanned[0][-1:], ("", ">"))

    def test_same_result_as_the_plain_regex(self):
        rng = random.Random(5)
        for _ in range(5000):
            text = "".join(rng.choice("<>/ab\n é") for _ in range(rng.randrange(20)))
            self.assertEqual(captions._strip_tags(text), re.sub(r"<[^>]*>", "", text))


class TestStaleRepeats(unittest.TestCase):
    def test_each_line_is_normalised_once(self):
        segs = [Segment(0, 9, "abc " * 1000)]
        segs += [Segment(i, i + 1, "a") for i in range(1, 500)]
        with mock.patch.object(segments, "_norm_key", wraps=segments._norm_key) as norm_key:
            out = segments._dedupe(segs)
        self.assertEqual(out, segs[:1])
        self.assertEqual(norm_key.call_count, len(segs))

    def test_same_result_as_recomputing_the_previous_key(self):
        rng = random.Random(9)
        texts = ["a", "A.", "ab", "ab c", "b", "абв", "аб", "!", "", "ß", "ss", "日本語", "日"]
        for _ in range(5000):
            segs = [
                Segment(i, i + rng.randrange(4), rng.choice(texts))
                for i in range(rng.randrange(12))
            ]
            self.assertEqual(segments._dedupe(segs), _reference_dedupe(segs))


if __name__ == "__main__":
    unittest.main(verbosity=2)
