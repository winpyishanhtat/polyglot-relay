"""eval/syntax_eval.py: the dev/test/final split, cut points, and the two experiments run on a tiny made-up
FLEURS-style folder with a stand-in translator (no LibreTranslate, no spaCy)."""

import csv
import json
import pathlib
import random
import tempfile
import unittest
from unittest import mock

import hermetic  # noqa: F401

import linguistics
from eval import syntax_eval as E

EN = ["We will meet at the old station near the market tomorrow morning at nine.",
      "The committee decided that the report would be published after the holidays.",
      "She walked into the room and told everyone about the surprising results of the trip.",
      "Because the road was closed we took a long detour through the quiet mountain villages."]


def write_tsv(folder: pathlib.Path, code: str, sentences: dict[str, str]) -> None:
    with open(folder / f"{code}.test.tsv", "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t")
        for sid, text in sentences.items():
            writer.writerow([sid, f"{sid}.wav", text, text.lower(), "", "1", "MALE"])


class SplitTests(unittest.TestCase):
    def test_every_sentence_belongs_to_exactly_one_split(self):
        for sid in map(str, range(1000, 1100)):
            memberships = [E.in_split(sid, name) for name in ("dev", "test", "final")]
            self.assertEqual(sum(memberships), 1, sid)
            self.assertTrue(E.in_split(sid, "all"))

    def test_the_final_split_is_three_tenths(self):
        ids = [str(n) for n in range(1000, 2000)]
        self.assertEqual(sum(E.in_split(i, "final") for i in ids), 300)
        self.assertEqual(sum(E.in_split(i, "dev") for i in ids), 400)


class HelperTests(unittest.TestCase):
    def test_strip_final_removes_only_the_end(self):
        self.assertEqual(E.strip_final('He said "stop."'), "He said \"stop")
        self.assertEqual(E.strip_final("Is it, really?"), "Is it, really")

    def test_cut_points_leave_a_few_words_on_each_side(self):
        words = "one two three four five six seven eight nine ten".split()
        rng = random.Random(0)
        points = {E.cut(words, rng) for _ in range(200)}
        self.assertEqual((min(points), max(points)), (3, 7))

    def test_load_keeps_one_recording_per_sentence(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = pathlib.Path(tmp)
            with open(folder / "en_us.test.tsv", "w", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle, delimiter="\t")
                writer.writerow(["7", "a.wav", "First recording.", "x", "", "1", "M"])
                writer.writerow(["7", "b.wav", "Second recording.", "x", "", "1", "F"])
                writer.writerow(["short"])
            self.assertEqual(E.load(folder, "en"), {"7": "First recording."})

    def test_difference_ci_brackets_a_clear_improvement(self):
        refs = [f"the quick brown fox number {n} jumps over the lazy dog" for n in range(30)]
        worse = [r.replace("quick", "slow").replace("lazy", "tired") for r in refs]
        diff, low, high = E.difference_ci(refs, worse, refs)
        self.assertGreater(diff, 10)
        self.assertGreater(low, 0)
        self.assertLessEqual(low, diff)
        self.assertLessEqual(diff, high)
        self.assertEqual(E.difference_ci(refs, refs, refs)[0], 0.0)


class ExperimentTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(linguistics, "pipeline", return_value=None)      # the rule layer alone, everywhere
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = pathlib.Path(self.tmp.name)
        # All four ids end in 7, 8 or 9: the "final" split.
        ids = {"907": EN[0], "908": EN[1], "909": EN[2], "917": EN[3]}
        write_tsv(self.folder, "en_us", ids)
        for code in ("id_id", "ms_my", "vi_vn", "fil_ph", "th_th"):
            write_tsv(self.folder, code, {sid: f"[{code}] {text}" for sid, text in ids.items()})
        write_tsv(self.folder, "my_mm", {                                   # Burmese: phrases are space-separated, ။ ends a sentence
            "907": "ကျွန်ုပ်တို့ မနက်ဖြန် မြို့ထဲရှိ ရုံးတွင် အစည်းအဝေး ကျင်းပမည် ဖြစ်ပါသည်။",
            "908": "ကျောင်းသားများ သည် ပညာရေးဝန်ကြီးဌာန၏ စာမေးပွဲကို နှစ်စဉ် ဖြေဆိုကြသည်။",
            "909": "သူ သည် အလုပ်မှ ပြန်လာပြီး ညစာကို မိသားစုနှင့်အတူ စားခဲ့သည်။",
            "917": "မနေ့က မိုးအလွန် ကြီးကြီး ရွာသွန်းသဖြင့် ကျင်းပမည့် ပွဲကို ရက်ရွှေ့ဆိုင်းလိုက်ရပါသည်။"})

    def test_completeness_reports_each_language_and_detector(self):
        result = E.completeness(self.folder, split="final")
        self.assertEqual(result["split"], "final")
        self.assertEqual(set(result["languages"]), {"en", "id", "ms", "vi", "tl", "my"})
        english = result["languages"]["en"]
        self.assertEqual(english["sentences"], 4)
        self.assertEqual(list(english["detectors"]), ["lists"])            # no parser patched in: lists only
        self.assertEqual(english["false_alarm_percent_with_final_punctuation"], 0.0)
        flagged = english["detectors"]["lists"]["flagged_percent_of_random_cuts"]
        self.assertTrue(0 <= flagged <= 100)

    def test_burmese_is_scored_with_its_own_rules_and_its_full_stops_are_stripped(self):
        burmese = E.completeness(self.folder, split="final")["languages"]["my"]
        self.assertEqual(burmese["sentences"], 4)
        # Every sentence ends in a verb with its final particle, so none is flagged once the full stop is removed ...
        self.assertEqual(burmese["detectors"]["lists"]["false_alarm_percent_of_full_sentences"], 0.0)
        # ... and a cut after a postposition, a linking particle or a subject marker is noticed.
        self.assertGreater(burmese["detectors"]["lists"]["flagged_percent_of_random_cuts"], 0)

    def test_completeness_on_an_empty_split_does_not_divide_by_zero(self):
        self.assertEqual(E.completeness(self.folder, split="dev")["languages"]["en"]["sentences"], 0)

    def test_mt_scores_every_strategy_against_the_reference(self):
        def fake_libre(url, text, target, retries=3):
            return f"[{ {'id': 'id_id', 'ms': 'ms_my', 'vi': 'vi_vn', 'tl': 'fil_ph', 'th': 'th_th'}[target]}] {text}"
        with mock.patch.object(E, "libre", side_effect=fake_libre):
            result = E.mt(self.folder, "http://unused", 10, split="final")
        self.assertEqual(result["sentences"], 4)
        self.assertEqual(set(result["targets"]), {"id", "ms", "vi", "tl", "th"})
        for target, row in result["targets"].items():
            self.assertEqual(set(row["chrf"]), {"split", "hold_rules", "hold_parse", "whole"}, target)
            self.assertEqual(row["sentences"], 4)
            # A translator that echoes the text (plus the target tag) makes "whole" nearly perfect.
            self.assertGreater(row["chrf"]["whole"], 80)
            self.assertEqual(set(row["chrf_difference_95ci"]), {"hold_parse_minus_split", "hold_rules_minus_split",
                                                              "hold_parse_minus_hold_rules", "whole_minus_split"})
            for diff, low, high in row["chrf_difference_95ci"].values():
                self.assertLessEqual(low, high)

    def test_mt_keeps_its_answers_in_the_cache_file(self):
        cache = self.folder / "cache.json"
        calls = []

        def fake_libre(url, text, target, retries=3):
            calls.append((text, target))
            return f"{target}:{text}"
        with mock.patch.object(E, "libre", side_effect=fake_libre):
            E.mt(self.folder, "http://unused", 10, split="final", cache_file=cache)
            first = len(calls)
            E.mt(self.folder, "http://unused", 10, split="final", cache_file=cache)
        self.assertGreater(first, 0)
        self.assertEqual(len(calls), first)                                 # the second run asked for nothing
        self.assertTrue(json.loads(cache.read_text(encoding="utf-8")))

    def test_burmese_mt_translates_into_english_and_scores_each_strategy(self):
        english = E.load(self.folder, "en")
        burmese = E.load(self.folder, "my")
        by_text = {text: english[sid] for sid, text in burmese.items()}

        def echo_whole_sentences(text: str) -> str:
            # A perfect translator for whole sentences; a fragment comes back as a stub, like a cut-off clause would.
            stripped = text.rstrip("။ ")
            for sentence, reference in by_text.items():
                if sentence.rstrip("။ ") == stripped:
                    return reference
            return "(fragment)"
        result = E.mt_burmese(self.folder, echo_whole_sentences, 10, split="final")
        self.assertEqual((result["sentences"], result["source"], result["target"]), (4, "my", "en"))
        self.assertEqual(set(result["chrf"]), {"split", "hold_rules", "whole"})
        self.assertEqual(result["chrf"]["whole"], 100.0)
        self.assertLess(result["chrf"]["split"], 100.0)
        # Holding can only move the score towards "whole", never past it, and only through held cuts.
        self.assertGreaterEqual(result["chrf"]["hold_rules"], result["chrf"]["split"])
        self.assertLessEqual(result["chrf"]["hold_rules"], result["chrf"]["whole"])
        for diff, low, high in result["chrf_difference_95ci"].values():
            self.assertLessEqual(low, high)

    def test_burmese_mt_asks_for_each_text_once_and_reuses_the_cache_file(self):
        cache = self.folder / "my-cache.json"
        calls = []

        def translate(text: str) -> str:
            calls.append(text)
            return f"en:{text}"
        E.mt_burmese(self.folder, translate, 10, split="final", cache_file=cache)
        first = len(calls)
        E.mt_burmese(self.folder, translate, 10, split="final", cache_file=cache)
        self.assertGreater(first, 0)
        self.assertEqual(len(calls), first)


if __name__ == "__main__":
    unittest.main()
