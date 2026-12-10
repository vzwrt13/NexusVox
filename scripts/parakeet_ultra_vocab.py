"""Vocabulary check: does the correction dictionary work with Parakeet Ultra as it does with v3?

The app gives the speech model no vocabulary hints (neither model takes any); words the model keeps writing wrong are
fixed afterwards by the correction dictionary (`dictation/dictionary.py`: "what the model wrote" -> "what was meant").
So the question is whether Ultra's output is as correctable. On the raw output of `parakeet_ultra_bench.py`, run
separately from the WER comparison:

1. Learn dictionary entries from one half of the sentences (every word or short phrase a model wrote differently
   from the reference, if the wrong form is never a correct word in the learning half's references), then apply them
   with the app's own `apply_dictionary` to the other half, and the other way round. FLEURS has several readers per
   sentence, so the halves are cut by sentence: no sentence, whoever reads it, is in both. Reported: WER without and
   with the dictionary, entries learned, replacements made, clips helped and hurt.
2. The entries learned from v3's mistakes applied to Ultra's output: do they still help, or do they hurt?

    uv run python scripts/parakeet_ultra_vocab.py E:/test/results/cpu.jsonl
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from difflib import SequenceMatcher
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from parakeet_ultra_score import LANG_OF, edit_distance, normalize  # noqa: E402

from nexusvox.dictation.dictionary import apply_dictionary_counted  # noqa: E402
from nexusvox.storage.vocabulary import DictionaryEntry  # noqa: E402

MODELS = ("v3", "ultra")
MAX_PHRASE = 3  # words


def learn(rows: list[dict], lang: str, known_good: set[str]) -> list[DictionaryEntry]:
    """Entries for the words and short phrases the rows' hypotheses got wrong, one entry per wrong phrase."""
    counts: dict[tuple[str, str], int] = defaultdict(int)
    for row in rows:
        ref, hyp = normalize(row["ref"], lang), normalize(row["hyp"], lang)
        for op, i1, i2, j1, j2 in SequenceMatcher(a=ref, b=hyp, autojunk=False).get_opcodes():
            if op == "replace" and i2 - i1 == j2 - j1 <= MAX_PHRASE:
                counts[(" ".join(hyp[j1:j2]), " ".join(ref[i1:i2]))] += 1
    best: dict[str, tuple[int, str]] = {}
    for (wrong, right), n in counts.items():
        if wrong in known_good or any(c.isdigit() for c in wrong + right):
            continue  # a word the references use themselves would be damaged by the entry
        if n > best.get(wrong, (0, ""))[0]:
            best[wrong] = (n, right)
    return [DictionaryEntry(wrong, right) for wrong, (_, right) in best.items()]


def errors(ref: str, text: str, lang: str) -> int:
    return edit_distance(normalize(ref, lang), normalize(text, lang))


def check(path: Path) -> dict:
    rows = [json.loads(ln) for ln in path.read_text("utf-8").splitlines()]
    rows = [r for r in rows if r.get("event") != "load"]
    report: dict = {}
    for lang_code, lang in LANG_OF.items():
        by_model = {
            m: sorted((r for r in rows if r["lang"] == lang_code and r["model"] == m), key=lambda r: r["file"])
            for m in MODELS
        }
        if not by_model["v3"]:
            continue
        # FLEURS has several readers per sentence: the halves are cut by sentence, so no sentence (and no
        # reader's version of it) is on both sides.
        sentences = sorted({" ".join(normalize(r["ref"], lang)) for r in by_model["v3"]})
        half_of = {sentence: i % 2 for i, sentence in enumerate(sentences)}
        halves = [[r for r in by_model["v3"] if half_of[" ".join(normalize(r["ref"], lang))] == h] for h in (0, 1)]
        files = [{r["file"] for r in half} for half in halves]
        entry: dict = {}
        words = sum(len(normalize(r["ref"], lang)) for r in by_model["v3"])
        for source in MODELS:  # whose mistakes the dictionary was built from
            for target in MODELS:  # whose output it is applied to
                err_plain = err_dict = fired = helped = hurt = learned = 0
                for learn_files, eval_files, learn_refs in (
                    (files[0], files[1], halves[0]),
                    (files[1], files[0], halves[1]),
                ):
                    # A word the learning half's references use is protected; the other half is not looked at.
                    known_good = {w for r in learn_refs for w in normalize(r["ref"], lang)}
                    entries = learn([r for r in by_model[source] if r["file"] in learn_files], lang, known_good)
                    learned += len(entries)
                    for r in (r for r in by_model[target] if r["file"] in eval_files):
                        fixed, hits = apply_dictionary_counted(r["hyp"], entries)
                        before, after = errors(r["ref"], r["hyp"], lang), errors(r["ref"], fixed, lang)
                        err_plain += before
                        err_dict += after
                        fired += sum(hits.values())
                        helped += after < before
                        hurt += after > before
                entry[f"entries_from_{source}_applied_to_{target}"] = {
                    "entries_learned_over_both_folds": learned,
                    "wer_without_dictionary": round(100 * err_plain / words, 2),
                    "wer_with_dictionary": round(100 * err_dict / words, 2),
                    "replacements_made": fired,
                    "clips_helped": helped,
                    "clips_hurt": hurt,
                }
        report[lang_code] = entry
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("results", type=Path, help="the .jsonl of parakeet_ultra_bench.py")
    ap.add_argument("--json", type=Path)
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")  # the report holds model output: any character
    text = json.dumps(check(args.results), indent=2, ensure_ascii=False)
    print(text)
    if args.json:
        args.json.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
