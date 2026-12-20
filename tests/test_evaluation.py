import unittest
from eval.evaluate import cer, corpus_bleu, evaluate, wer

class EvaluationTests(unittest.TestCase):
    def test_wer(self):
        self.assertAlmostEqual(wer([{"reference": "one two three", "hypothesis": "one three"}]), 1 / 3)

    def test_wer_leaves_out_languages_written_without_spaces(self):
        pairs = [{"reference": "one two three", "hypothesis": "one three", "lang": "en"},
                 {"reference": "အားလုံး မင်္ဂလာပါ", "hypothesis": "အားလုံး", "lang": "my"}]
        self.assertAlmostEqual(wer(pairs), 1 / 3)      # only the English pair counts
        self.assertEqual(wer(pairs[1:]), 0.0)          # nothing meaningful left to score

    def test_cer_scores_unspaced_languages_by_character_ignoring_spaces(self):
        same = {"reference": "สวัสดี ครับ", "hypothesis": "สวัสดีครับ", "lang": "th"}
        self.assertEqual(cer([same]), {"th": 0.0})     # a space the recogniser put elsewhere is not an error
        wrong = {"reference": "abcd", "hypothesis": "abxd", "lang": "lo"}
        self.assertEqual(cer([wrong]), {"lo": 0.25})
        self.assertEqual(cer([{"reference": "a b", "hypothesis": "a", "lang": "en"}]), {})

    def test_evaluate_adds_cer_only_when_there_are_unspaced_pairs(self):
        import json, pathlib, tempfile
        folder = pathlib.Path(tempfile.mkdtemp())
        plain, mixed = folder / "plain.json", folder / "mixed.json"
        plain.write_text(json.dumps({"transcription": [{"reference": "a b", "hypothesis": "a b"}]}), encoding="utf-8")
        mixed.write_text(json.dumps({"transcription": [{"reference": "a b", "hypothesis": "a b", "lang": "en"},
                                                       {"reference": "abcd", "hypothesis": "abxd", "lang": "my"}]}),
                         encoding="utf-8")
        self.assertNotIn("cer", evaluate(plain))
        result = evaluate(mixed)
        self.assertEqual(result["cer"], {"my": 0.25})
        self.assertEqual(result["wer"], 0.0)

    def test_identical_bleu_is_one_hundred(self):
        pair = [{"reference": "this is a complete sentence", "hypothesis": "this is a complete sentence"}]
        self.assertAlmostEqual(corpus_bleu(pair), 100.0)

if __name__ == "__main__": unittest.main()
