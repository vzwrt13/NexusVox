"""The scoring and conversion helpers of the Parakeet Ultra benchmark (`scripts/parakeet_ultra_*.py`)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load(name: str):
    """Import a script by file name; the scripts import their siblings by name, so the folder is on sys.path."""
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(SCRIPTS))


score = _load("parakeet_ultra_score")
convert = _load("parakeet_ultra_convert")
vocab = _load("parakeet_ultra_vocab")


# ---- number-aware normaliser --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lang", "text", "expected"),
    [
        ("en", "by 25 to 30 years", ["by", "25", "to", "30", "years"]),
        ("en", "twenty-three people", ["23", "people"]),
        ("en", "23 people", ["23", "people"]),
        ("en", "in nineteen ninety", ["in", "1990"]),
        ("en", "in 1990", ["in", "1990"]),
        ("en", "nineteen oh five", ["1905"]),
        ("en", "twenty twenty three", ["2023"]),
        ("en", "two thousand and five", ["2005"]),
        ("en", "one hundred and twenty", ["120"]),
        ("en", "2,005 and 3.5 percent", ["2005", "and", "3.5", "percent"]),
        ("en", "3.5%", ["3.5", "percent"]),
        ("en", "three point five", ["3.5"]),
        ("en", "the twenty first", ["the", "21"]),
        ("en", "the 21st", ["the", "21"]),
        ("en", "T-Rex and E-mail", ["t", "rex", "and", "e", "mail"]),
        ("de", "dreiundzwanzig Leute", ["23", "leute"]),
        ("de", "23 Leute", ["23", "leute"]),
        ("de", "neunzehnhundertneunzig", ["1990"]),
        ("de", "1990", ["1990"]),
        ("de", "zweihundertdreiundzwanzig", ["223"]),
        ("de", "einhundert", ["100"]),
        ("de", "ein Mann", ["ein", "mann"]),
        ("de", "1.000 und 3,5 Prozent", ["1000", "und", "3.5", "prozent"]),
        ("de", "3,5 %", ["3.5", "prozent"]),
        ("de", "drei komma fünf", ["3.5"]),
        ("de", "am dritten Oktober", ["am", "3", "oktober"]),
        ("de", "am 3. Oktober", ["am", "3", "oktober"]),
        ("de", "Dreißig Grad", ["30", "grad"]),
    ],
)
def test_normalize_writes_numbers_one_way(lang: str, text: str, expected: list[str]) -> None:
    assert score.normalize(text, lang) == expected


def test_mixed_text_gets_the_number_rules_of_both_languages() -> None:
    assert score.normalize("since nineteen sixty six, 10,000 und dreiundzwanzig", "mixed") == score.normalize(
        "since 1966 10000 und 23", "mixed"
    )


def test_normalize_without_numbers_keeps_them_as_written() -> None:
    assert score.normalize("Twenty-three 23", "en", numbers=False) == ["twenty", "three", "23"]


def test_digits_and_words_count_as_the_same_number() -> None:
    for lang, words, digits in (("en", "twenty-three", "23"), ("de", "dreiundzwanzig", "23")):
        ref, hyp = score.normalize(digits, lang), score.normalize(words, lang)
        assert score.edit_distance(ref, hyp) == 0


def test_has_number_sees_digits_and_number_words() -> None:
    assert score.has_number("im Jahr zweitausendzwanzig", "de")
    assert score.has_number("it costs 5 dollars", "en")
    assert not score.has_number("no numbers in this sentence", "en")


def test_edit_distance_and_wer() -> None:
    assert score.edit_distance("a b c".split(), "a x c d".split()) == 2
    assert score.wer([(1, 4), (1, 6)]) == 0.2


# ---- the report -----------------------------------------------------------------------------------


def _row(model: str, lang: str, name: str, ref: str, hyp: str, audio: float = 5.0) -> str:
    row = {"model": model, "lang": lang, "file": name, "audio_s": audio, "wall_s": 0.2, "ref": ref, "hyp": hyp}
    return json.dumps(row, ensure_ascii=False)


def test_score_report(tmp_path: Path) -> None:
    lines = [
        json.dumps({"event": "load", "model": "v3", "load_s": 2.0}),
        json.dumps({"event": "load", "model": "ultra", "load_s": 2.5}),
    ]
    clips = [
        ("a.wav", "wir treffen uns um 23 uhr", "Wir treffen uns um 23 Uhr.", "Wir treffen uns um 23 Uhr."),
        ("b.wav", "wir treffen uns um 23 uhr", "Wir treffen uns um dreiundzwanzig Uhr.", "Wir treffen uns um 23 Uhr."),
        ("c.wav", "das ist ein kleiner test", "Das ist ein klein Test.", "Das ist ein kleiner Test."),
        ("d.wav", "ein tiebreak war nötig", "Ein Tie Break war nötig.", "Ein Tiebreak war nötig."),
    ]
    for name, ref, v3, ultra in clips:
        lines += [_row("v3", "de_de", name, ref, v3), _row("ultra", "de_de", name, ref, ultra)]
    path = tmp_path / "r.jsonl"
    path.write_text("\n".join(lines), encoding="utf-8")

    report = score.score(path, 10)
    de = report["languages"]["de_de"]

    assert de["clips"] == 4
    assert de["clips_without_number"] == 2  # the two clips whose reference holds no number
    # "dreiundzwanzig" is not an error against the digits; only the "klein" and the "Tie Break" clips differ.
    assert de["wer_numbers"]["ultra"] == 0.0
    assert de["wer_numbers"]["v3"] > 0.0
    assert de["wer_plain"]["v3"] > de["wer_numbers"]["v3"]  # numbers written out count against v3 without the rules
    assert de["wer_no_number_clips"]["ultra"] == 0.0
    # b.wav (23 / dreiundzwanzig) and d.wav (Tiebreak / Tie Break) are style differences, not errors.
    assert report["style_differences"]["clips"] == 2
    assert report["loads"]["ultra"]["load_s"] == 2.5


# ---- weight conversion ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "target"),
    [
        ("encoder.layers.3.self_attn.q_proj.weight", "encoder.layers.3.self_attn.linear_q.weight"),
        ("encoder.layers.3.self_attn.o_proj.weight", "encoder.layers.3.self_attn.linear_out.weight"),
        ("encoder.layers.3.self_attn.relative_k_proj.weight", "encoder.layers.3.self_attn.linear_pos.weight"),
        ("encoder.layers.3.self_attn.bias_u", "encoder.layers.3.self_attn.pos_bias_u"),
        ("encoder.layers.23.conv.norm.running_var", "encoder.layers.23.conv.batch_norm.running_var"),
        ("encoder.layers.0.feed_forward2.linear1.weight", "encoder.layers.0.feed_forward2.linear1.weight"),
        ("encoder.subsampling.layers.2.weight", "encoder.pre_encode.conv.2.weight"),
        ("encoder.subsampling.linear.bias", "encoder.pre_encode.out.bias"),
        ("decoder.embedding.weight", "decoder.prediction.embed.weight"),
        ("decoder.lstm.weight_hh_l1", "decoder.prediction.dec_rnn.lstm.weight_hh_l1"),
        ("encoder_projector.weight", "joint.enc.weight"),
        ("decoder.decoder_projector.bias", "joint.pred.bias"),
        ("joint.head.weight", "joint.joint_net.2.weight"),
    ],
)
def test_conversion_renames_to_the_nemo_names(source: str, target: str) -> None:
    assert convert.nemo_name(source) == target


def test_conversion_drops_the_vad_head_and_refuses_unknown_tensors() -> None:
    assert convert.nemo_name("vad_head.ctx.weight") is None
    with pytest.raises(ValueError, match="no rename rule"):
        convert.nemo_name("encoder.layers.0.something_new.weight")


# ---- the dictionary check ---------------------------------------------------------------------------


def test_dictionary_halves_never_share_a_sentence(tmp_path: Path) -> None:
    """Two readers of one sentence must land in the same half, or an entry is scored on what it was learned from."""
    lines = []
    for name, ref, hyp in (
        ("a.wav", "wir fahren nach kowloon", "wir fahren nach kovlum"),
        ("b.wav", "wir fahren nach kowloon", "wir fahren nach kovlum"),
        ("c.wav", "das wetter ist schön", "das wetter ist schön"),
        ("d.wav", "das wetter ist schön", "das wetter ist schön"),
    ):
        lines += [_row("v3", "de_de", name, ref, hyp), _row("ultra", "de_de", name, ref, hyp)]
    path = tmp_path / "r.jsonl"
    path.write_text("\n".join(lines), encoding="utf-8")

    result = vocab.check(path)["de_de"]["entries_from_v3_applied_to_v3"]

    assert result["replacements_made"] == 0  # "kovlum" is only learnable from a sentence that is then not evaluated
    assert result["wer_with_dictionary"] == result["wer_without_dictionary"]


# ---- the other Parakeet benchmarks ----------------------------------------------------------------


def test_the_cpu_benchmarks_load_the_model_the_engine_names(monkeypatch):
    """They call the engine's private loader, so a change of it must not leave them behind."""
    import numpy as np

    from nexusvox.config import InferenceConfig
    from nexusvox.transcribers.local_parakeet import LocalParakeetTranscriber

    class Model:
        def recognize(self, samples, *, sample_rate):
            return "spoken"

    loaded: list[tuple] = []
    monkeypatch.setattr(
        LocalParakeetTranscriber, "_get_model", classmethod(lambda cls, *args: loaded.append(args) or Model())
    )

    _load("parakeet_long_bench").CpuBackend()
    _load("parakeet_cpu_bench").CpuBackend(None).load()
    drift = _load("parakeet_language_drift").Parakeet.__new__(sys.modules["parakeet_language_drift"].Parakeet)
    drift.url, drift.client = None, LocalParakeetTranscriber(InferenceConfig(device="cpu"))
    assert drift._piece(np.zeros(16_000, dtype=np.int16), 20) == "spoken"

    assert loaded == [("parakeet-tdt-0.6b",)] * 3
