"""Measures what the syntactic analysis (linguistics.py) is worth before it is trusted with live speech.

    python -m eval.syntax_eval completeness --tsv D:/UIT/fleurs_data/tsv --out results/syntax_completeness.json
    python -m eval.syntax_eval mt --tsv D:/UIT/fleurs_data/tsv --out results/syntax_mt.json

Both use the FLEURS test transcripts (n-way parallel, CC-BY-4.0), written without final punctuation to imitate a
transcript that stops where the speaker paused.

`completeness` - does the "unfinished clause" test fire where it should and stay quiet where it should?
  Every full sentence is finished, so the share of full sentences it flags is its false-alarm rate (a false alarm
  only delays a caption by the hold time). Each sentence is also cut at a random word boundary, the way a pause
  cuts live speech; the share of cuts it flags is how often it notices a break. Many random cuts fall at a clause
  boundary, where there is nothing to notice, so this is a floor on recall, not recall. Two detectors are
  compared on English: the word lists alone, and the lists plus the dependency parse.

`mt-burmese` - the same test for Burmese speech, translated into English by the relay's Gemini translator (needs
  GEMINI_API_KEY in the environment of this process only; see mt_burmese).

`mt` - does holding a fragment actually improve the translation?
  English sentences are cut at a random word boundary into A and B. Four strategies translate them into
  Indonesian, Malay, Vietnamese, Tagalog and Thai with the project's own LibreTranslate and are scored with chrF
  against the FLEURS sentence in that language: `split` (A and B each on their own, what happens today),
  `hold_rules` and `hold_parse` (A and B are translated together when the detector says A is unfinished,
  otherwise split) and `whole` (the uncut sentence, the best a hold could do). The numbers say how much of the
  gap between `split` and `whole` the detector closes, and the subset of held cuts shows the gain where it acts.
"""
from __future__ import annotations

import argparse
import collections
import csv
import json
import os
import pathlib
import random
import statistics
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import linguistics  # noqa: E402
from eval import metrics  # noqa: E402

FLEURS = {"en": "en_us", "id": "id_id", "ms": "ms_my", "vi": "vi_vn", "tl": "fil_ph", "th": "th_th", "my": "my_mm"}
TRAILING = ".!?\u3002\u104b\"'\u201d\u2019) "


def in_split(sentence_id: str, split: str) -> bool:
    """Three disjoint parts, by the last digit of the FLEURS sentence id. The rules were written while looking at
    "dev" (0-3) and checked against "test" (4-6), whose misses were read and fixed; "final" (7-9) was not looked at
    until the rules were frozen, and is the one reported."""
    digit = sentence_id[-1:]
    return {"dev": digit in "0123", "test": digit in "456", "final": digit in "789"}.get(split, True)


def load(tsv: pathlib.Path, lang: str) -> dict[str, str]:
    """FLEURS sentence id -> raw transcript, one recording per sentence."""
    sentences: dict[str, str] = {}
    with open(tsv / f"{FLEURS[lang]}.test.tsv", encoding="utf-8", newline="") as handle:
        for row in csv.reader(handle, delimiter="\t"):
            if len(row) > 3 and row[0] not in sentences:
                sentences[row[0]] = " ".join(row[2].split())
    return sentences


def strip_final(text: str) -> str:
    return text.rstrip(TRAILING)


def cut(words: list[str], rng: random.Random) -> int:
    return rng.randint(3, len(words) - 3)


def rate(count: int, total: int) -> float:
    return round(100 * count / total, 1) if total else 0.0


def completeness(tsv: pathlib.Path, seed: int = 0, cuts: int = 3, split: str = "final") -> dict:
    out: dict = {"split": split, "cuts_per_sentence": cuts, "languages": {}}
    for lang in ("en", "id", "ms", "vi", "tl", "my"):
        shortest = 6 if lang == "my" else 8             # Burmese phrases are longer: about 10 per FLEURS sentence
        sentences = [s for sid, s in load(tsv, lang).items() if len(s.split()) >= shortest and in_split(sid, split)]
        rng = random.Random(seed)
        detectors = {"lists": lambda t: linguistics._complete(t, lang, None)}
        if linguistics.backend(lang) == "spacy":
            detectors["lists_and_parse"] = lambda t: linguistics.completeness(t, lang)
        result: dict = {"sentences": len(sentences), "detectors": {}}
        for name, decide in detectors.items():
            false_alarm = flagged = total_cuts = 0
            reasons: collections.Counter = collections.Counter()
            false_alarms: list[str] = []
            for sentence in sentences:
                plain = strip_final(sentence)
                if not decide(plain)[0]:
                    false_alarm += 1
                    false_alarms.append(f"{plain[-45:]} <- {decide(plain)[1]}")
                words = plain.split()
                for _ in range(cuts):
                    piece = " ".join(words[:cut(words, rng)])
                    if piece.rstrip("\"'\u201d\u2019) ").endswith("\u104b"):
                        continue                         # the cut fell right after a Burmese full stop: that piece is finished
                    done, why = decide(piece)
                    total_cuts += 1
                    if not done:
                        flagged += 1
                        reasons[why.split("'")[0].strip()] += 1
            result["detectors"][name] = {
                "false_alarm_percent_of_full_sentences": rate(false_alarm, len(sentences)),
                "false_alarms": false_alarms[:8],
                "flagged_percent_of_random_cuts": rate(flagged, total_cuts),
                "why_flagged": dict(reasons.most_common(8)),
            }
        punctuated = sum(not linguistics._complete(s, lang, None)[0] for s in sentences)
        result["false_alarm_percent_with_final_punctuation"] = rate(punctuated, len(sentences))
        out["languages"][lang] = result
    return out


def libre(url: str, text: str, target: str, retries: int = 3) -> str:
    body = json.dumps({"q": text, "source": "en", "target": target, "format": "text"}).encode()
    for attempt in range(retries):
        try:
            request = urllib.request.Request(url.rstrip("/") + "/translate", data=body,
                                             headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.loads(response.read())["translatedText"]
        except (urllib.error.URLError, TimeoutError, KeyError, json.JSONDecodeError):
            time.sleep(1 + attempt)
    raise RuntimeError(f"LibreTranslate failed for {text[:40]!r}")


def difference_ci(refs: list[str], base: list[str], other: list[str]) -> list[float]:
    """chrF(other) - chrF(base) with a 95% paired bootstrap interval over sentences: [difference, low, high]."""
    pairs = [(metrics.chrf_stats(r, b), metrics.chrf_stats(r, o)) for r, b, o in zip(refs, base, other)]

    def statistic(sample) -> float:
        return metrics.chrf_from_stats([o for _, o in sample]) - metrics.chrf_from_stats([b for b, _ in sample])
    low, high = metrics.bootstrap_ci(pairs, statistic)
    return [round(statistic(pairs), 2), round(low, 2), round(high, 2)]


def mt(tsv: pathlib.Path, url: str, sentences: int, seed: int = 0, threads: int = 4, split: str = "final",
       cache_file: pathlib.Path | None = None) -> dict:
    english = load(tsv, "en")
    rng = random.Random(seed)
    chosen = [(sid, text) for sid, text in sorted(english.items()) if len(text.split()) >= 10 and in_split(sid, split)]
    rng.shuffle(chosen)
    chosen = chosen[:sentences]
    pieces = []
    for sid, text in chosen:
        words = strip_final(text).split()
        k = cut(words, rng)
        first, rest = " ".join(words[:k]), " ".join(words[k:]) + text[len(strip_final(text)):]
        pieces.append((sid, first, rest, f"{first} {rest}"))
    held_rules = [not linguistics._complete(first, "en", None)[0] for _, first, _, _ in pieces]
    held_parse = [not linguistics.completeness(first, "en")[0] for _, first, _, _ in pieces]
    out: dict = {"split": split, "sentences": len(pieces), "engine": "LibreTranslate", "targets": {},
                 "held_percent": {"hold_rules": rate(sum(held_rules), len(pieces)),
                                  "hold_parse": rate(sum(held_parse), len(pieces))}}
    cache: dict[tuple[str, str], str] = {}
    if cache_file and cache_file.exists():                      # translations are deterministic: reuse them on a rerun
        cache = {tuple(key.split("\t", 1))[::-1]: value for key, value in json.loads(cache_file.read_text(encoding="utf-8")).items()}

    def translate(text: str, target: str) -> str:
        key = (text, target)
        if key not in cache:
            cache[key] = libre(url, text, target)
        return cache[key]

    for target in ("id", "ms", "vi", "tl", "th"):
        reference = load(tsv, target)
        usable = [i for i, (sid, *_) in enumerate(pieces) if sid in reference]
        jobs = [(text, target) for i in usable for text in pieces[i][1:]]
        with ThreadPoolExecutor(threads) as pool:
            list(pool.map(lambda job: translate(*job), jobs))
        refs = [reference[pieces[i][0]] for i in usable]
        split = [f"{translate(pieces[i][1], target)} {translate(pieces[i][2], target)}" for i in usable]
        whole = [translate(pieces[i][3], target) for i in usable]
        hold_rules = [whole[n] if held_rules[i] else split[n] for n, i in enumerate(usable)]
        hold_parse = [whole[n] if held_parse[i] else split[n] for n, i in enumerate(usable)]
        scores = {name: round(metrics.chrf(refs, hyps), 2)
                  for name, hyps in (("split", split), ("hold_rules", hold_rules), ("hold_parse", hold_parse), ("whole", whole))}
        intervals = {"hold_parse_minus_split": difference_ci(refs, split, hold_parse),
                     "hold_rules_minus_split": difference_ci(refs, split, hold_rules),
                     "hold_parse_minus_hold_rules": difference_ci(refs, hold_rules, hold_parse),
                     "whole_minus_split": difference_ci(refs, split, whole)}
        held = [n for n, i in enumerate(usable) if held_parse[i]]
        subset = ({"cuts": len(held),
                   "split": round(metrics.chrf([refs[n] for n in held], [split[n] for n in held]), 2),
                   "whole": round(metrics.chrf([refs[n] for n in held], [whole[n] for n in held]), 2)} if held else {})
        # Sentence-level change from holding, to say whether the gain is steady or a few large swings.
        deltas = [metrics.chrf([refs[n]], [whole[n]]) - metrics.chrf([refs[n]], [split[n]]) for n in held]
        if deltas:
            subset["sentences_improved_percent"] = rate(sum(d > 0 for d in deltas), len(deltas))
            subset["sentences_worse_percent"] = rate(sum(d < 0 for d in deltas), len(deltas))
            subset["median_chrf_change"] = round(statistics.median(deltas), 2)
        out["targets"][target] = {"sentences": len(usable), "chrf": scores, "chrf_difference_95ci": intervals,
                                  "held_cuts_hold_parse": subset}
    if cache_file:
        cache_file.write_text(json.dumps({f"{target}\t{text}": value for (text, target), value in cache.items()},
                                         ensure_ascii=False), encoding="utf-8")
    return out


def mt_burmese(tsv: pathlib.Path, translate: Callable[[str], str], sentences: int, seed: int = 0, threads: int = 4,
               split: str = "final", cache_file: pathlib.Path | None = None, engine: str = "") -> dict:
    """The same question as `mt`, for Burmese speech: a Burmese sentence is cut at a random phrase boundary into A
    and B, translated INTO ENGLISH (LibreTranslate cannot read Burmese, so `translate` is the relay's Gemini
    translator) and scored with chrF against the FLEURS English sentence of the same id. `split` translates A and B
    on their own, `hold_rules` translates them together when the Burmese rule says A is unfinished, and `whole` is
    the uncut sentence. A cut that is not held gives the same text as `split`, so only held cuts can differ."""
    burmese, english = load(tsv, "my"), load(tsv, "en")
    rng = random.Random(seed)
    chosen = [(sid, text) for sid, text in sorted(burmese.items())
              if len(text.split()) >= 6 and sid in english and in_split(sid, split)]
    rng.shuffle(chosen)
    chosen = chosen[:sentences]
    pieces = []
    for sid, text in chosen:
        plain = strip_final(text)
        words = plain.split()
        k = cut(words, rng)
        first, rest = " ".join(words[:k]), " ".join(words[k:]) + text[len(plain):]
        pieces.append((sid, first, rest, f"{first} {rest}"))
    held = [not linguistics._complete(first, "my", None)[0] for _, first, _, _ in pieces]
    cache: dict[str, str] = {}
    if cache_file and cache_file.exists():                      # translations vary between calls: reuse them on a rerun
        cache = json.loads(cache_file.read_text(encoding="utf-8"))

    def cached(text: str) -> str:
        if text not in cache:
            cache[text] = translate(text)
        return cache[text]

    try:
        with ThreadPoolExecutor(threads) as pool:
            list(pool.map(cached, [text for piece in pieces for text in piece[1:]]))
    finally:
        if cache_file:
            cache_file.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    refs = [english[sid] for sid, *_ in pieces]
    split_out = [f"{cache[first]} {cache[rest]}" for _, first, rest, _ in pieces]
    whole = [cache[full] for *_, full in pieces]
    hold = [whole[n] if held[n] else split_out[n] for n in range(len(pieces))]
    scores = {name: round(metrics.chrf(refs, hyps), 2)
              for name, hyps in (("split", split_out), ("hold_rules", hold), ("whole", whole))}
    out: dict = {"split": split, "sentences": len(pieces), "source": "my", "target": "en", "engine": engine,
                 "held_percent": rate(sum(held), len(pieces)), "chrf": scores,
                 "chrf_difference_95ci": {"hold_rules_minus_split": difference_ci(refs, split_out, hold),
                                          "whole_minus_split": difference_ci(refs, split_out, whole)}}
    chosen_held = [n for n in range(len(pieces)) if held[n]]
    if chosen_held:
        deltas = [metrics.chrf([refs[n]], [whole[n]]) - metrics.chrf([refs[n]], [split_out[n]]) for n in chosen_held]
        out["held_cuts"] = {"cuts": len(chosen_held),
                            "split": round(metrics.chrf([refs[n] for n in chosen_held], [split_out[n] for n in chosen_held]), 2),
                            "whole": round(metrics.chrf([refs[n] for n in chosen_held], [whole[n] for n in chosen_held]), 2),
                            "sentences_improved_percent": rate(sum(d > 0 for d in deltas), len(deltas)),
                            "sentences_worse_percent": rate(sum(d < 0 for d in deltas), len(deltas)),
                            "median_chrf_change": round(statistics.median(deltas), 2)}
    return out


def relay_translator() -> Callable[[str], str]:
    """Burmese -> English through the relay's own Translator (the Gemini backend; it reads GEMINI_API_KEY and
    GEMINI_TEXT_MODEL from the environment, which the caller sets for this process only)."""
    from eval.fleurs_eval import default_translator
    translate = default_translator("en")
    return lambda text: translate(text, "my")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=("completeness", "mt", "mt-burmese"))
    parser.add_argument("--tsv", type=pathlib.Path, required=True, help="folder with <fleurs code>.test.tsv files")
    parser.add_argument("--out", type=pathlib.Path)
    parser.add_argument("--libretranslate", default="http://127.0.0.1:5001")
    parser.add_argument("--sentences", type=int, default=150)
    parser.add_argument("--cache", type=pathlib.Path, help="file that keeps LibreTranslate's answers between runs")
    parser.add_argument("--seed", type=int, default=0, help="seed of the random cuts (mt-burmese)")
    parser.add_argument("--split", choices=("dev", "test", "final", "all"), default="final",
                        help="dev and test were used to write the rules; report on final")
    args = parser.parse_args()
    if args.mode == "completeness":
        result = completeness(args.tsv, split=args.split)
    elif args.mode == "mt-burmese":
        result = mt_burmese(args.tsv, relay_translator(), args.sentences, seed=args.seed, split=args.split,
                            cache_file=args.cache, engine=os.getenv("GEMINI_TEXT_MODEL", ""))
    else:
        result = mt(args.tsv, args.libretranslate, args.sentences, split=args.split, cache_file=args.cache)
    text = json.dumps(result, indent=2, ensure_ascii=False)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
