"""The Parakeet container: its model setting, Parakeet Ultra's first start (download, check, conversion) and what the
image is built from. NeMo, FastAPI and the network are stand-ins; nothing here needs Docker."""

from __future__ import annotations

import hashlib
import importlib.util
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest

from nexusvox.config import MODEL_REGISTRY

DOCKER = Path(__file__).resolve().parents[1] / "docker"
V3_NAME = "nvidia/parakeet-tdt-0.6b-v3"
ULTRA_NAME = "moondream/parakeet-ultra"


class _HttpError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code


def _module(name: str, **attrs) -> ModuleType:
    module = ModuleType(name)
    vars(module).update(attrs)
    return module


def _load(file_name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(file_name, DOCKER / f"{file_name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ── The server ──────────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def serve(monkeypatch):
    """Loads docker/parakeet_server.py with stand-ins for what only the image has; `serve.models` records the loads."""

    class App:
        def _keep(self, *args, **kwargs):
            return lambda function: function

        on_event = get = post = _keep

    models = MagicMock()
    for load in (models.ASRModel.restore_from, models.ASRModel.from_pretrained):
        load.return_value.transcribe.return_value = [SimpleNamespace(text="spoken")]
    asr = _module("nemo.collections.asr", models=models)
    fakes = {
        "nemo": _module("nemo"),
        "nemo.collections": _module("nemo.collections", asr=asr),
        "nemo.collections.asr": asr,
        "soundfile": _module("soundfile", read=lambda path: ([], 16000)),
        "torch": MagicMock(),
        "fastapi": _module(
            "fastapi", FastAPI=App, File=MagicMock(), Form=MagicMock(), UploadFile=object, HTTPException=_HttpError
        ),
        "fastapi.concurrency": _module("fastapi.concurrency", run_in_threadpool=None),
        "fastapi.responses": _module(
            "fastapi.responses",
            JSONResponse=lambda status_code, content: SimpleNamespace(status_code=status_code, content=content),
        ),
        "parakeet_ultra": _load("parakeet_ultra"),  # what the server imports for Ultra
    }
    for name, module in fakes.items():
        monkeypatch.setitem(sys.modules, name, module)

    def load_server(setting: str | None) -> ModuleType:
        if setting is None:
            monkeypatch.delenv("PARAKEET_MODEL", raising=False)
        else:
            monkeypatch.setenv("PARAKEET_MODEL", setting)
        server = _load("parakeet_server")
        server.ULTRA_RETRY_S = 0.0
        return server

    return SimpleNamespace(load=load_server, models=models.ASRModel, weights=fakes["parakeet_ultra"])


@pytest.mark.parametrize("setting", [None, "", "v3", " V3 "])
def test_the_container_runs_v3_unless_told_otherwise(serve, setting):
    server = serve.load(setting)
    server.load_model()
    serve.models.from_pretrained.assert_called_once_with(V3_NAME)
    assert server.health() == {"status": "ok", "model": V3_NAME}
    assert server._transcribe(b"", ".wav", want_words=False) == {"text": "spoken", "model": V3_NAME}


def test_an_unknown_model_setting_stops_the_start(serve):
    with pytest.raises(ValueError, match="PARAKEET_MODEL is 'ulta'"):
        serve.load("ulta")


def test_the_container_gets_ultra_ready_in_the_background(serve, monkeypatch, tmp_path):
    server = serve.load("ultra")
    seen = []

    def prepare():
        seen.append(server.health())
        with pytest.raises(_HttpError) as refused:  # a request that comes too early
            server._transcribe(b"", ".wav", want_words=False)
        seen.append(refused.value.status_code)
        return tmp_path / "ultra.nemo"

    monkeypatch.setattr(serve.weights, "prepare", prepare)
    monkeypatch.setattr(serve.weights, "converted_file", lambda: tmp_path / "not there yet")
    monkeypatch.setattr(server, "threading", SimpleNamespace(Thread=lambda target, **kw: SimpleNamespace(start=target)))
    server.load_model()

    assert (seen[0].status_code, seen[0].content) == (503, {"status": "preparing", "model": ULTRA_NAME})
    assert seen[1] == 503
    serve.models.restore_from.assert_called_once_with(str(tmp_path / "ultra.nemo"))
    assert server.health() == {"status": "ok", "model": ULTRA_NAME}
    reply = server._transcribe(b"", ".wav", want_words=True)
    assert reply == {"text": "spoken", "words": [], "model": ULTRA_NAME}


def test_a_later_start_of_ultra_only_loads(serve, monkeypatch, tmp_path):
    server = serve.load("ultra")
    seen = []
    (tmp_path / "ultra.nemo").touch()
    monkeypatch.setattr(serve.weights, "converted_file", lambda: tmp_path / "ultra.nemo")
    monkeypatch.setattr(serve.weights, "prepare", lambda: seen.append(server.health()) or tmp_path / "ultra.nemo")
    server._load_ultra()
    assert seen[0].content == {"status": "loading", "model": ULTRA_NAME}


def test_a_dropped_connection_is_tried_again(serve, monkeypatch, tmp_path):
    server = serve.load("ultra")
    monkeypatch.setattr(serve.weights, "converted_file", lambda: tmp_path / "not there yet")
    monkeypatch.setattr(serve.weights, "prepare", MagicMock(side_effect=[ConnectionError("reset"), tmp_path / "u"]))
    server._load_ultra()
    assert server.health() == {"status": "ok", "model": ULTRA_NAME}


@pytest.mark.parametrize(("error", "tries"), [("network", 5), ("checksum", 1)])
def test_a_start_that_fails_for_good_says_why(serve, monkeypatch, tmp_path, error, tries):
    server = serve.load("ultra")
    raised = serve.weights.ChecksumMismatch("wrong file") if error == "checksum" else ConnectionError("wrong file")
    prepare = MagicMock(side_effect=raised)
    monkeypatch.setattr(serve.weights, "converted_file", lambda: tmp_path / "not there yet")
    monkeypatch.setattr(serve.weights, "prepare", prepare)
    server._load_ultra()
    answer = server.health()
    assert (answer.status_code, answer.content["status"], answer.content["error"]) == (500, "error", "wrong file")
    assert prepare.call_count == tries  # a wrong file is not downloaded over and over


@pytest.mark.parametrize(
    ("text", "entries", "expected"),
    [
        # A character the model has no token for: a word of its own in the text, part of the next word in the list.
        (
            "R \u2047 D ab",
            [("R", 0.0, 0.4), (" \u2047 D", 1.0, 1.4), ("ab", 2.0, 2.4)],
            [("R", 0.0, 0.4), ("\u2047", 1.0, 1.2), ("D", 1.2, 1.4), ("ab", 2.0, 2.4)],
        ),
        (
            "100% mehr",
            [("100", 0.0, 0.4), ("%", 0.4, 0.5), ("mehr", 1.0, 1.4)],
            [("100%", 0.0, 0.5), ("mehr", 1.0, 1.4)],
        ),
        # An entry without a time is skipped; the rest stays as it came.
        ("ja gut so", [("ja", 0.0, 0.4), ("gut", None, None), ("so", 1.0, 1.4)], [("ja", 0.0, 0.4), ("so", 1.0, 1.4)]),
        ("", [], []),
    ],
)
def test_the_words_are_split_like_the_text(serve, text, entries, expected):
    server = serve.load("v3")
    timestamp = {"word": [{"word": w, "start": s, "end": e} for w, s, e in entries]}
    words = server._words(SimpleNamespace(timestamp=timestamp), text)
    assert [w["word"] for w in words] == [w for w, _, _ in expected]
    assert [(w["start"], w["end"]) for w in words] == [pytest.approx((s, e)) for _, s, e in expected]


# ── Ultra's weights ─────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def weights(monkeypatch, tmp_path):
    """docker/parakeet_ultra.py with a small file in place of the 1.3 GB, and a conversion that joins its inputs."""
    import huggingface_hub

    module = _load("parakeet_ultra")
    data = b"ultra's weights"
    state = SimpleNamespace(module=module, folder=tmp_path / "nexusvox", data=data, asked=[], conversions=0, fail=None)

    def download(repo, name, *, revision=None, local_dir=None):
        state.asked.append((repo, name, revision))
        path = Path(local_dir or tmp_path / "hub") / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(state.data if repo == module.REPO else b"v3")
        return str(path)

    def convert(args, check):
        assert check and Path(args[1]).name == "parakeet_ultra_convert.py"
        state.conversions += 1
        named = dict(zip(args[2::2], args[3::2], strict=True))
        Path(named["--out"]).write_bytes(Path(named["--nemo"]).read_bytes() + Path(named["--weights"]).read_bytes())
        if state.fail:
            raise state.fail

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", download)
    monkeypatch.setattr(module, "subprocess", SimpleNamespace(run=convert))
    monkeypatch.setattr(module, "WEIGHTS_SHA256", hashlib.sha256(data).hexdigest())
    return state


def test_the_weights_are_pinned():
    module = _load("parakeet_ultra")
    assert module.REPO == MODEL_REGISTRY["parakeet-tdt-0.6b-ultra"]["hf_name"]
    assert re.fullmatch(r"[0-9a-f]{40}", module.REVISION)
    assert module.WEIGHTS_SHA256 == "c9608f36d0ab956c14bfcc525479b0746b3b42a56f6949ec85c14eb7466717dc"


def test_the_first_start_downloads_converts_and_tidies_up(weights):
    done = weights.module.prepare(weights.folder)
    assert done.read_bytes() == b"v3" + weights.data
    assert weights.asked[0] == (ULTRA_NAME, "model.safetensors", weights.module.REVISION)
    assert list(weights.folder.iterdir()) == [done]  # neither the weights nor a half file


def test_a_later_start_does_nothing(weights):
    weights.module.prepare(weights.folder)
    weights.asked.clear()
    weights.module.prepare(weights.folder)
    assert (weights.asked, weights.conversions) == ([], 1)


def test_weights_with_another_checksum_are_refused_and_fetched_again(weights):
    good, weights.data = weights.data, b"swapped"
    with pytest.raises(weights.module.ChecksumMismatch, match="instead of"):
        weights.module.prepare(weights.folder)
    assert weights.conversions == 0 and not list(weights.folder.rglob("model.safetensors"))
    weights.data = good
    assert weights.module.prepare(weights.folder).exists()


def test_an_interrupted_conversion_starts_over(weights):
    weights.fail = subprocess.CalledProcessError(137, "convert")
    with pytest.raises(subprocess.CalledProcessError):
        weights.module.prepare(weights.folder)
    assert not weights.module.converted_file(weights.folder).exists()  # the half file does not count
    assert (weights.folder / "converting.nemo").exists()
    weights.fail = None
    assert weights.module.prepare(weights.folder).read_bytes() == b"v3" + weights.data
    assert weights.conversions == 2


# ── The image ───────────────────────────────────────────────────────────────────────────────────


def _service(profile: str) -> str:
    compose = (DOCKER / "docker-compose.yml").read_text(encoding="utf-8")
    services = re.findall(r"^  \S+:\n(?:    .*\n|\n)+", compose, re.M)
    return next(service for service in services if f'[ "{profile}" ]' in service)


def test_ultra_has_a_container_of_its_own_on_v3s_port():
    v3, ultra = _service("parakeet"), _service("parakeet-ultra")
    assert "PARAKEET_MODEL: ultra" in ultra and "PARAKEET_MODEL" not in v3
    assert "container_name: nexusvox-parakeet-ultra\n" in ultra and "container_name: nexusvox-parakeet\n" in v3
    # An image of its own name: a v3 image from before can never be started as Ultra.
    assert "image: nexusvox-parakeet-ultra:latest" in ultra and "image: nexusvox-parakeet:latest" in v3
    assert all('"127.0.0.1:8002:8000"' in service for service in (v3, ultra))
    assert all("context: .." in service and "docker/Dockerfile.parakeet" in service for service in (v3, ultra))


def test_every_file_the_image_copies_is_in_its_build_context():
    root = DOCKER.parent
    copied = re.findall(r"^COPY (.+) \S+$", (DOCKER / "Dockerfile.parakeet").read_text(encoding="utf-8"), re.M)
    files = " ".join(copied).split()
    assert "scripts/parakeet_ultra_convert.py" in files
    allowed = (root / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert "*" in allowed  # nothing else of the repository reaches the build
    for name in files:
        assert (root / name).is_file()
        assert f"!{name}" in allowed
