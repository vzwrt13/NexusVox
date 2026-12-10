"""Score the raw output of `parakeet_ultra_bench.py`: WER, a number-free control, speed and style differences.

    uv run python scripts/parakeet_ultra_score.py E:/test/results/cpu.jsonl [--examples 12] [--json out.json]

The text of both models is compared with the reference after one normaliser that is the same for the reference and
for both models: lower case, punctuation and hyphens removed, and numbers written one way. "23", "twenty-three" and
"dreiundzwanzig" all become `23`, so a model that writes digits where the reference spells the number out (or the other
way round) is not counted wrong. The report holds:

- WER per language, plain (letters and spaces only) and number-normalised, with a paired bootstrap interval for the
  difference between the models;
- the same WER on the clips whose reference has no number at all, as a control;
- speed (real-time factor, median latency per clip) and load times;
- clips where the two models write the same words differently (numbers, units, compounds): a style difference users
  see, not an error.

The number rules cover the usual written forms in English and German (digits with thousands separators and decimals,
number words up to the billions, compounds such as "dreiundzwanzig", years such as "nineteen ninety" and
"neunzehnhundertneunzig", ordinals, percent). A form the rules do not know stays as it is for both sides.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import statistics
import sys
from collections import defaultdict
from pathlib import Path

LANG_OF = {"de_de": "de", "en_us": "en"}

# ---- number words ----------------------------------------------------------------------------

EN_UNITS = {
    w: i
    for i, w in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
        "seventeen eighteen nineteen".split()
    )
}
EN_TENS = {
    w: 10 * i for i, w in enumerate("_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()) if w != "_"
}
EN_SCALES = {"hundred": 100, "thousand": 1000, "million": 10**6, "billion": 10**9}
EN_ORDINALS = {
    "first": 1,
    "third": 3,
    "fourth": 4,
    "fifth": 5,
    "sixth": 6,
    "seventh": 7,
    "eighth": 8,
    "ninth": 9,
    "tenth": 10,
    "eleventh": 11,
    "twelfth": 12,
    "thirteenth": 13,
    "fourteenth": 14,
    "fifteenth": 15,
    "sixteenth": 16,
    "seventeenth": 17,
    "eighteenth": 18,
    "nineteenth": 19,
    "twentieth": 20,
    "thirtieth": 30,
    "fortieth": 40,
    "fiftieth": 50,
    "sixtieth": 60,
    "seventieth": 70,
    "eightieth": 80,
    "ninetieth": 90,
    "hundredth": 100,
    "thousandth": 1000,
}

DE_UNITS = {
    "null": 0,
    "ein": 1,
    "eins": 1,
    "eine": 1,
    "einen": 1,
    "einem": 1,
    "einer": 1,
    "zwei": 2,
    "drei": 3,
    "vier": 4,
    "fünf": 5,
    "fuenf": 5,
    "sechs": 6,
    "sieben": 7,
    "acht": 8,
    "neun": 9,
    "zehn": 10,
    "elf": 11,
    "zwölf": 12,
    "zwoelf": 12,
    "dreizehn": 13,
    "vierzehn": 14,
    "fünfzehn": 15,
    "fuenfzehn": 15,
    "sechzehn": 16,
    "siebzehn": 17,
    "achtzehn": 18,
    "neunzehn": 19,
}
DE_TENS = {
    "zwanzig": 20,
    "dreißig": 30,
    "dreissig": 30,
    "vierzig": 40,
    "fünfzig": 50,
    "fuenfzig": 50,
    "sechzig": 60,
    "siebzig": 70,
    "achtzig": 80,
    "neunzig": 90,
}
DE_SCALES = {
    "hundert": 100,
    "tausend": 1000,
    "million": 10**6,
    "millionen": 10**6,
    "milliarde": 10**9,
    "milliarden": 10**9,
}
DE_ARTICLE_FORMS = {
    "ein",
    "eine",
    "einen",
    "einem",
    "einer",
}  # also the indefinite article: a number only in a compound
DE_ORDINAL_STEMS = {
    "erst": 1,
    "zweit": 2,
    "dritt": 3,
    "viert": 4,
    "fünft": 5,
    "sechst": 6,
    "siebt": 7,
    "acht": 8,
    "neunt": 9,
    "zehnt": 10,
    "elft": 11,
    "zwölft": 12,
}
DE_ATOMS = sorted({*DE_UNITS, *DE_TENS, *DE_SCALES, "und"}, key=len, reverse=True)

# An atom is (kind, value): "unit" 0-19, "tens" 20-90, "scale" 100 and up.


def _en_atom(word: str) -> tuple[str, int] | None:
    if word in EN_UNITS:
        return ("unit", EN_UNITS[word])
    if word in EN_TENS:
        return ("tens", EN_TENS[word])
    if word in EN_SCALES:
        return ("scale", EN_SCALES[word])
    if word in EN_ORDINALS:
        value = EN_ORDINALS[word]
        return ("unit" if value < 20 else "tens" if value < 100 else "scale", value)
    return None


def _de_split(word: str) -> list[str] | None:
    """The number atoms of a German word ("dreiundzwanzig" -> drei, und, zwanzig); None if it is no number."""
    if not word:
        return []
    for atom in DE_ATOMS:
        if word.startswith(atom):
            rest = _de_split(word[len(atom) :])
            if rest is not None:
                return [atom, *rest]
    return None


def _de_atoms(word: str) -> list[tuple[str, int]] | None:
    if word in DE_ARTICLE_FORMS:
        return None
    parts = _de_split(word)
    if not parts or parts[0] == "und" or parts[-1] == "und":
        return None
    atoms: list[tuple[str, int]] = []
    for p in parts:
        if p == "und":
            continue
        if p in DE_UNITS:
            atoms.append(("unit", DE_UNITS[p]))
        elif p in DE_TENS:
            atoms.append(("tens", DE_TENS[p]))
        else:
            atoms.append(("scale", DE_SCALES[p]))
    return atoms


def _de_ordinal(word: str) -> int | None:
    """ "dritten" -> 3, "zwanzigsten" -> 20; None for any other word."""
    m = re.fullmatch(r"(.+?)(e|en|er|es|em)?", word)
    stem = m.group(1) if m else word
    if stem in DE_ORDINAL_STEMS:
        return DE_ORDINAL_STEMS[stem]
    m = re.fullmatch(r"(.+?)(ste|sten|ster|stes|stem)", word)
    if m:
        atoms = _de_atoms(m.group(1))
        if atoms and _value(atoms) >= 20:
            return _value(atoms)
    return None


def _value(atoms: list[tuple[str, int]]) -> int:
    total = current = 0
    for kind, v in atoms:
        if kind == "scale":
            if v == 100:
                current = (current or 1) * 100
            else:
                total += (current or 1) * v
                current = 0
        else:
            current += v
    return total + current


def _groups(atoms: list[tuple[str, int]], lang: str) -> list[list[tuple[str, int]]]:
    """Split a run of atoms where one number ends and the next begins ("twenty twenty", "two three")."""
    groups: list[list[tuple[str, int]]] = []
    for atom in atoms:
        if groups:
            prev = groups[-1][-1]
            joins = (
                atom[0] == "scale"
                or (prev[0] == "scale" and atom[0] in {"unit", "tens"})
                or (prev[0] == "tens" and atom[0] == "unit" and 1 <= atom[1] <= 9)
                # German puts the unit first: "dreiundzwanzig"
                or (lang == "de" and prev[0] == "unit" and 1 <= prev[1] <= 9 and atom[0] == "tens")
            )
            if joins:
                groups[-1].append(atom)
                continue
        groups.append([atom])
    return groups


def _merge_years(values: list[str]) -> list[str]:
    """Two-digit numbers read as a year ("nineteen ninety" -> 1990, "twenty twenty" -> 2020)."""
    out: list[str] = []
    i = 0
    while i < len(values):
        a = values[i]
        b = values[i + 1] if i + 1 < len(values) else None
        if b and len(a) == 2 and len(b) == 2 and a[0] != "0":
            out.append(a + b)
            i += 2
        else:
            out.append(a)
            i += 1
    return out


def _spoken_numbers(tokens: list[str], lang: str) -> list[str]:
    """Replace the number words in `tokens` by digits; digits and other words stay."""
    out: list[str] = []
    i = 0
    while i < len(tokens):
        run: list[tuple[str, int]] = []
        j = i
        while j < len(tokens):
            tok = tokens[j]
            if lang == "en":
                atom = _en_atom(tok)
                if atom is None and tok == "and" and run and run[-1][0] == "scale" and j + 1 < len(tokens):
                    nxt = _en_atom(tokens[j + 1])
                    if nxt and nxt[0] != "scale":
                        j += 1
                        continue
                if atom is None and tok == "oh" and run and j + 1 < len(tokens) and tokens[j + 1] in EN_UNITS:
                    run.append(("unit", 0))  # "nineteen oh five": the zero is kept as a leading digit below
                    j += 1
                    continue
                if atom is None:
                    break
                run.append(atom)
            else:
                atoms = _de_atoms(tok)
                if (
                    atoms is None
                    and tok in DE_ARTICLE_FORMS
                    and j + 1 < len(tokens)
                    and tokens[j + 1].startswith(("hundert", "tausend", "million"))
                ):
                    atoms = [("unit", 1)]
                if atoms is None:
                    ordinal = _de_ordinal(tok)
                    if ordinal is not None and not run:
                        run.append(("unit" if ordinal < 20 else "tens", ordinal))
                        j += 1
                    break
                run.extend(atoms)
            j += 1
        if not run:
            out.append(tokens[i])
            i += 1
            continue
        # "oh" markers: a zero before a unit makes a two-digit year part ("nineteen oh five" -> 19 05).
        values: list[str] = []
        pending_zero = False
        for group in _groups(run, lang):
            if group == [("unit", 0)] and len(group) == 1 and lang == "en" and values:
                pending_zero = True
                continue
            number = str(_value(group))
            if pending_zero:
                number, pending_zero = "0" + number, False
            values.append(number)
        out.extend(_merge_years(values) if lang == "en" else values)
        i = max(j, i + 1)
    return out


# ---- normaliser ------------------------------------------------------------------------------

_DIGIT_RUN = re.compile(r"\d+(?:[.,]\d+)*")


def _digits(text: str, lang: str) -> str:
    """Digits with thousands separators and decimals as one token: "1,000" / "1.000" -> 1000, "3,5" -> 3_5."""
    thousands = "," if lang == "en" else "."

    def fix(m: re.Match[str]) -> str:
        s = m.group(0)
        if re.fullmatch(rf"\d{{1,3}}(?:{re.escape(thousands)}\d{{3}})+", s):
            return s.replace(thousands, "")
        return re.sub(r"(?<=\d)[.,](?=\d)", "_", s)  # a decimal mark; "_" survives the punctuation removal

    return _DIGIT_RUN.sub(fix, text)


def normalize(text: str, lang: str, numbers: bool = True) -> list[str]:
    """Words of `text` as the scorer compares them; `numbers=False` leaves numbers as written.

    `lang` "mixed" is for text that holds both languages: the English number rules, then the German ones.
    """
    if lang == "mixed":
        return normalize(" ".join(normalize(text, "en", numbers)), "de", numbers)
    text = text.lower().replace("%", " percent " if lang == "en" else " prozent ")
    if numbers:
        text = _digits(text, lang)
        text = re.sub(r"\b(\d+)(?:st|nd|rd|th)\b", r"\1", text) if lang == "en" else text
    text = re.sub(r"[-‐‑–—]", " ", text)
    text = re.sub(r"[^\w\s]", " ", text)
    tokens = [re.sub(r"(?<=\d)_(?=\d)", ".", t) for t in text.split()]
    if numbers:
        tokens = _decimals(_spoken_numbers(tokens, lang), lang)
    return tokens


def _decimals(tokens: list[str], lang: str) -> list[str]:
    """ "3 point 5" / "3 komma 5" -> 3.5."""
    mark = "point" if lang == "en" else "komma"
    out: list[str] = []
    i = 0
    while i < len(tokens):
        if tokens[i] == mark and out and out[-1].isdigit() and i + 1 < len(tokens) and tokens[i + 1].isdigit():
            out[-1] = f"{out[-1]}.{tokens[i + 1]}"
            i += 2
        else:
            out.append(tokens[i])
            i += 1
    return out


def has_number(text: str, lang: str) -> bool:
    """Whether the text holds a digit or a spoken number."""
    return any(any(c.isdigit() for c in t) for t in normalize(text, lang))


# ---- scoring ---------------------------------------------------------------------------------


def edit_distance(a: list[str], b: list[str]) -> int:
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y)))
        prev = cur
    return prev[-1]


def wer(items: list[tuple[int, int]]) -> float:
    words = sum(w for _, w in items)
    return sum(e for e, _ in items) / words if words else float("nan")


def paired_bootstrap(a: list[tuple[int, int]], b: list[tuple[int, int]], rounds: int = 2000) -> tuple[float, float]:
    """95% interval of WER(b) - WER(a) over resampled clips (the same clips for both)."""
    rng = random.Random(1)
    n = len(a)
    diffs = []
    for _ in range(rounds):
        idx = [rng.randrange(n) for _ in range(n)]
        diffs.append(wer([b[i] for i in idx]) - wer([a[i] for i in idx]))
    diffs.sort()
    return diffs[int(0.025 * rounds)], diffs[int(0.975 * rounds)]


def load(path: Path) -> tuple[dict, dict]:
    loads: dict[str, dict] = {}
    rows: dict[tuple[str, str, str], dict] = {}
    for line in path.read_text("utf-8").splitlines():
        obj = json.loads(line)
        if obj.get("event") == "load":
            loads[obj["model"]] = obj
        else:
            rows[(obj["lang"], obj["file"], obj["model"])] = obj
    return loads, rows


def score(path: Path, n_examples: int) -> dict:
    loads, rows = load(path)
    files = sorted({(lang, f) for lang, f, _ in rows})
    report: dict = {"loads": loads, "languages": {}}
    examples: dict[str, list[dict]] = defaultdict(list)
    for lang_code in sorted({lang for lang, _ in files}):
        lang = LANG_OF[lang_code]
        entry: dict = {}
        per: dict[str, dict[str, list]] = {m: defaultdict(list) for m in ("v3", "ultra")}
        clips = [f for lc, f in files if lc == lang_code]
        for f in clips:
            ref_row = rows[(lang_code, f, "v3")]
            for m in ("v3", "ultra"):
                row = rows[(lang_code, f, m)]
                for key, numbers in (("plain", False), ("numbers", True)):
                    r, h = normalize(row["ref"], lang, numbers), normalize(row["hyp"], lang, numbers)
                    per[m][key].append((edit_distance(r, h), len(r)))
                per[m]["time"].append((row["wall_s"], row["audio_s"]))
            free = not has_number(ref_row["ref"], lang)
            per["v3"]["free"].append(free)
            # Style differences: the models write different words that are the same once spaces and case go.
            a, b = rows[(lang_code, f, "v3")]["hyp"], rows[(lang_code, f, "ultra")]["hyp"]
            na, nb = normalize(a, lang, False), normalize(b, lang, False)
            if na != nb and (normalize(a, lang) == normalize(b, lang) or "".join(na) == "".join(nb)):
                examples["style"].append({"lang": lang_code, "v3": a, "ultra": b, "ref": ref_row["ref"]})
        entry["clips"] = len(clips)
        entry["audio_s"] = round(sum(a for _, a in per["v3"]["time"]), 1)
        entry["clips_without_number"] = sum(per["v3"]["free"])
        for key in ("plain", "numbers"):
            entry[f"wer_{key}"] = {m: round(100 * wer(per[m][key]), 2) for m in per}
            lo, hi = paired_bootstrap(per["v3"][key], per["ultra"][key])
            entry[f"wer_{key}"]["ultra_minus_v3_95ci"] = [round(100 * lo, 2), round(100 * hi, 2)]
        keep = [i for i, free in enumerate(per["v3"]["free"]) if free]
        entry["wer_no_number_clips"] = {m: round(100 * wer([per[m]["numbers"][i] for i in keep]), 2) for m in per}
        lo, hi = paired_bootstrap([per["v3"]["numbers"][i] for i in keep], [per["ultra"]["numbers"][i] for i in keep])
        entry["wer_no_number_clips"]["ultra_minus_v3_95ci"] = [round(100 * lo, 2), round(100 * hi, 2)]
        entry["wer_by_clip_length"] = {}
        for name, lo_s, hi_s in (("up_to_8s", 0, 8), ("8_to_20s", 8, 20), ("over_20s", 20, 1e9)):
            idx = [
                i for i, (_, a) in enumerate(per["v3"]["time"]) if lo_s <= a < hi_s or (name == "up_to_8s" and a == 8)
            ]
            if idx:
                entry["wer_by_clip_length"][name] = {"clips": len(idx)} | {
                    m: round(100 * wer([per[m]["numbers"][i] for i in idx]), 2) for m in per
                }
        entry["clips_ultra_better"] = sum(
            1 for i in range(len(clips)) if per["ultra"]["numbers"][i][0] < per["v3"]["numbers"][i][0]
        )
        entry["clips_v3_better"] = sum(
            1 for i in range(len(clips)) if per["v3"]["numbers"][i][0] < per["ultra"]["numbers"][i][0]
        )
        for m in per:
            wall = sum(w for w, _ in per[m]["time"])
            audio = sum(a for _, a in per[m]["time"])
            entry[f"speed_{m}"] = {
                "rtf": round(wall / audio, 4),
                "latency_median_s": round(statistics.median(w for w, _ in per[m]["time"]), 3),
            }
        report["languages"][lang_code] = entry
    report["style_differences"] = {
        "clips": len(examples["style"]),
        "examples": examples["style"][:n_examples],
    }
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("results", type=Path, help="the .jsonl of parakeet_ultra_bench.py")
    ap.add_argument("--examples", type=int, default=12)
    ap.add_argument("--json", type=Path, help="write the report here as well")
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")  # the report holds model output: any character
    report = score(args.results, args.examples)
    text = json.dumps(report, indent=2, ensure_ascii=False)
    print(text)
    if args.json:
        args.json.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
