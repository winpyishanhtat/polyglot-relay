"""COMET scores for FLEURS translation runs (eval/fleurs_eval.py mt output), alongside chrF++.

    python -m eval.comet_score results/mt_plain.json [results/mt_context.json] --out results/comet.json

COMET is a neural metric: a model trained on human quality judgements compares each translation with its
source sentence and the human reference, so it rewards meaning that chrF++'s character overlap can miss (and
penalises fluent text that says the wrong thing). It needs PyTorch and the unbabel-comet package plus a 2.3 GB
model (Unbabel/wmt22-comet-da), so it is not part of the relay's own requirements; run it in a separate
environment with HF_HOME pointing at a drive with room. With two runs it also reports, per language, the
difference with a paired-bootstrap 95% interval, like eval/compare_mt.py.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import random
import sys

MODEL = "Unbabel/wmt22-comet-da"


def load(path: pathlib.Path) -> list[dict]:
    rows = json.loads(path.read_text(encoding="utf-8"))["results"]
    return [r for r in rows if r.get("reference")]


def load_model(model_name: str = MODEL):
    """The COMET model, holding its 2.3 GB of weights once instead of twice.

    The usual loader builds a randomly initialised model and then copies the checkpoint into it, so for a moment
    both are in memory (about 5 GB): more than an 8 GB laptop running Docker can commit. Here the checkpoint is
    read first, the model is built on PyTorch's "meta" device (shapes only, no memory), and the checkpoint's
    tensors become its weights directly. The scores are the same; only the peak memory differs."""
    import torch  # type: ignore
    from comet import download_model, load_from_checkpoint  # type: ignore
    from lightning_fabric.utilities import cloud_io  # type: ignore
    from pytorch_lightning.core import saving  # type: ignore

    path = pathlib.Path(download_model(model_name))
    checkpoint_file = path / "checkpoints" / "model.ckpt" if path.is_dir() else path
    checkpoint = torch.load(str(checkpoint_file), map_location="cpu", weights_only=False, mmap=True)
    original_pl_load, original_load_state_dict = saving.pl_load, torch.nn.Module.load_state_dict

    def adopt(module, state_dict, strict=True, assign=False):
        result = original_load_state_dict(module, state_dict, strict=strict, assign=True)
        _rebuild_meta_buffers(module, torch)
        return result

    saving.pl_load = cloud_io._load = lambda *args, **kwargs: checkpoint
    torch.nn.Module.load_state_dict = adopt
    try:
        with torch.device("meta"):
            return load_from_checkpoint(str(checkpoint_file))
    finally:
        saving.pl_load = cloud_io._load = original_pl_load
        torch.nn.Module.load_state_dict = original_load_state_dict


def _rebuild_meta_buffers(model, torch) -> None:
    """Buffers that are not saved in a checkpoint are still on the meta device: recreate the ones XLM-R has
    (the position and token-type index tensors) and refuse to go on if any other is left."""
    for name, module in model.named_modules():
        for key, buffer in list(module._buffers.items()):
            if buffer is None or buffer.device.type != "meta":
                continue
            if key == "position_ids":
                module._buffers[key] = torch.arange(buffer.shape[-1], device="cpu").expand(buffer.shape).contiguous()
            elif key == "token_type_ids":
                module._buffers[key] = torch.zeros(buffer.shape, dtype=buffer.dtype, device="cpu")
            else:
                raise RuntimeError(f"COMET model buffer {name}.{key} was not in the checkpoint")


def score(rows: list[dict], model_name: str = MODEL, batch_size: int = 16, gpus: int = 0, model=None) -> list[float]:
    model = model or load_model(model_name)
    data = [{"src": r.get("source") or "", "mt": r.get("output") or "", "ref": r["reference"]} for r in rows]
    prediction = model.predict(data, batch_size=batch_size, gpus=gpus, progress_bar=False)
    return [float(s) for s in prediction.scores]


def by_language(rows: list[dict], scores: list[float]) -> dict[str, dict]:
    out: dict[str, list[float]] = {}
    for row, value in zip(rows, scores):
        out.setdefault(row["lang"], []).append(value)
    return {lang: {"sentences": len(v), "comet": round(sum(v) / len(v), 4)} for lang, v in sorted(out.items())}


def paired(a_rows, a_scores, b_rows, b_scores, samples: int = 2000, seed: int = 0) -> dict[str, dict]:
    a = {r["id"]: s for r, s in zip(a_rows, a_scores)}
    b = {r["id"]: s for r, s in zip(b_rows, b_scores)}
    langs = {r["id"]: r["lang"] for r in a_rows}
    rng = random.Random(seed)
    report = {}
    for lang in sorted(set(langs.values())):
        ids = [i for i in a if i in b and langs[i] == lang]
        if not ids:
            continue
        diffs = [b[i] - a[i] for i in ids]
        boots = sorted(sum(diffs[rng.randrange(len(diffs))] for _ in diffs) / len(diffs) for _ in range(samples))
        low, high = boots[int(0.025 * samples)], boots[int(0.975 * samples) - 1]
        report[lang] = {"sentences": len(ids), "before": round(sum(a[i] for i in ids) / len(ids), 4),
                        "after": round(sum(b[i] for i in ids) / len(ids), 4), "difference": round(sum(diffs) / len(diffs), 4),
                        "difference_ci95": [round(low, 4), round(high, 4)], "significant": low > 0 or high < 0}
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("runs", nargs="+", type=pathlib.Path, help="one or two fleurs_eval mt result files")
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument("--out", type=pathlib.Path, required=True)
    args = parser.parse_args(argv)
    if len(args.runs) > 2:
        parser.error("give one run, or two to compare")
    loaded = [load(path) for path in args.runs]
    model = load_model(args.model)
    scores = [score(rows, args.model, args.batch_size, model=model) for rows in loaded]
    report = {"model": args.model, "runs": {f"{path.parent.name}/{path.name}": by_language(rows, s) for path, rows, s in zip(args.runs, loaded, scores)}}
    if len(loaded) == 2:
        report["comparison"] = paired(loaded[0], scores[0], loaded[1], scores[1])
    args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    for path, langs in report["runs"].items():
        print(path)
        for lang, row in langs.items():
            print(f"  {lang}: COMET {row['comet']:.4f} over {row['sentences']} sentences")
    for lang, row in report.get("comparison", {}).items():
        mark = "" if row["significant"] else " (not significant)"
        print(f"  {lang}: {row['before']:.4f} -> {row['after']:.4f} ({row['difference']:+.4f}, "
              f"95% {row['difference_ci95'][0]:+.4f} to {row['difference_ci95'][1]:+.4f}){mark}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
