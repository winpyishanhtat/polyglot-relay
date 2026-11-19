"""eval/comet_score.py without the COMET model: reading runs, per-language means, the paired comparison and the
low-memory loader's buffer repair (the model itself needs unbabel-comet and a 2.3 GB download)."""

import json
import pathlib
import tempfile
import unittest

import hermetic  # noqa: F401

from eval import comet_score

try:
    import torch
except ImportError:  # the relay itself does not need PyTorch
    torch = None


class CometReportTests(unittest.TestCase):
    ROWS = [{"id": f"{lang}-{n}", "lang": lang, "source": "s", "output": "o", "reference": "r"}
            for lang in ("my", "th") for n in range(20)]

    def test_rows_without_a_reference_are_left_out(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = pathlib.Path(directory.name) / "run.json"
        path.write_text(json.dumps({"results": [{"id": "a", "lang": "my", "reference": "x"},
                                                {"id": "b", "lang": "my", "reference": ""}]}), encoding="utf-8")
        self.assertEqual([r["id"] for r in comet_score.load(path)], ["a"])

    def test_scores_are_averaged_per_language(self):
        scores = [0.5] * 20 + [0.9] * 20
        self.assertEqual(comet_score.by_language(self.ROWS, scores),
                         {"my": {"sentences": 20, "comet": 0.5}, "th": {"sentences": 20, "comet": 0.9}})

    def test_a_consistent_improvement_is_significant_and_noise_is_not(self):
        before = [0.6] * 40
        after = [0.7] * 20 + [0.6 + (0.02 if n % 2 else -0.02) for n in range(20)]
        report = comet_score.paired(self.ROWS, before, self.ROWS, after)
        self.assertTrue(report["my"]["significant"])
        self.assertAlmostEqual(report["my"]["difference"], 0.1)
        self.assertFalse(report["th"]["significant"])
        self.assertLessEqual(report["th"]["difference_ci95"][0], 0)
        self.assertGreaterEqual(report["th"]["difference_ci95"][1], 0)

    def test_only_sentences_in_both_runs_are_compared(self):
        report = comet_score.paired(self.ROWS, [0.5] * 40, self.ROWS[:5], [0.6] * 5)
        self.assertEqual(list(report), ["my"])
        self.assertEqual(report["my"]["sentences"], 5)


@unittest.skipIf(torch is None, "PyTorch is not installed")
class MetaBufferTests(unittest.TestCase):
    def test_xlmr_index_buffers_are_rebuilt_on_the_cpu(self):
        module = torch.nn.Module()
        module.register_buffer("position_ids", torch.empty((1, 6), dtype=torch.long, device="meta"), persistent=False)
        module.register_buffer("token_type_ids", torch.empty((1, 6), dtype=torch.long, device="meta"), persistent=False)
        comet_score._rebuild_meta_buffers(module, torch)
        self.assertEqual(module.position_ids.tolist(), [[0, 1, 2, 3, 4, 5]])
        self.assertEqual(module.token_type_ids.tolist(), [[0] * 6])

    def test_any_other_missing_buffer_is_an_error(self):
        module = torch.nn.Module()
        module.register_buffer("running_mean", torch.empty(3, device="meta"))
        with self.assertRaises(RuntimeError):
            comet_score._rebuild_meta_buffers(module, torch)


if __name__ == "__main__":
    unittest.main()
