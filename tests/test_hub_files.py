"""The speech model's download (`system/hub_files.py`): it goes on after a stall or a trickle with the bytes it has,
leaves a slow steady line alone, and says what has really arrived. The server, the clock and the sleep are fakes."""

from __future__ import annotations

import hashlib
import http.server
import json
import re
import shutil
import subprocess
import threading
from itertools import pairwise
from pathlib import Path

import httpx
import pytest
from dashboard_js import STATIC

from nexusvox.system import hub_files
from nexusvox.system import transfer as transfer_module
from nexusvox.system.hub_files import download, download_latest
from nexusvox.system.pinned_files import ChecksumMismatch
from nexusvox.system.transfer import STALL_S, Transfer
from nexusvox.transcription import model_download as md

REPO = "someone/some-model"
COMMIT = "a" * 40
BIG = bytes(range(256)) * 4000  # about 1 MB
FILES = {"config.json": b"{}", "model.onnx": BIG}
V3 = "parakeet-tdt-0.6b"
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")


def _blob_id(data: bytes) -> str:
    """What git (and Hugging Face, for a small file) names a file by."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class Line(httpx.SyncByteStream):
    """One connection that delivers `data` as `plan` says: (bytes, seconds it takes) pairs, the last one repeated; a
    byte count of None is a connection that hangs until the read timeout."""

    def __init__(self, data: bytes, plan: list[tuple], clock: Clock) -> None:
        self.data, self.plan, self.clock = data, plan, clock

    def __iter__(self):
        at = step = 0
        while at < len(self.data):
            count, seconds = self.plan[min(step, len(self.plan) - 1)]
            step += 1
            self.clock.now += seconds
            if count is None:
                raise httpx.ReadTimeout("timed out")
            yield self.data[at : at + count]
            at += count


class Hub(httpx.BaseTransport):
    """huggingface.co and its storage. `plans[name]` is a list with one plan per connection, the last one repeated."""

    def __init__(self, files: dict[str, bytes], clock: Clock) -> None:
        self.files, self.clock = dict(files), clock
        self.plans: dict[str, list[list[tuple]]] = {}
        self.gets: list[tuple[str, int]] = []  # (name, the byte it starts at)
        self.heads = 0
        self.online = True
        self.ranges = True
        self.status = 200
        self.headers: dict[str, str] | None = None
        self.tampered: dict[str, bytes] = {}  # what arrives instead of the file the HEAD names

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if not self.online:
            raise httpx.ConnectError("no route", request=request)
        if self.status != 200:
            return httpx.Response(self.status)
        _, name = request.url.path.rsplit("/", 1)
        data = self.files.get(name, b"a login page")
        etag = hashlib.sha256(data).hexdigest() if name.endswith(".onnx") else _blob_id(data)
        if request.method == "HEAD":
            self.heads += 1
            headers = {"x-repo-commit": COMMIT, "x-linked-etag": f'"{etag}"', "x-linked-size": str(len(data))}
            location = {"location": f"https://storage.hf.co/{name}"}
            return httpx.Response(302, headers=self.headers if self.headers is not None else {**headers, **location})
        start = 0
        if "range" in request.headers and self.ranges:
            start = int(re.fullmatch(r"bytes=(\d+)-", request.headers["range"]).group(1))
        data = self.tampered.get(name, data)
        plans = self.plans.get(name, [[(len(data), 0.1)]])
        plan = plans[min(sum(got == name for got, _ in self.gets), len(plans) - 1)]
        self.gets.append((name, start))
        headers = {"content-range": f"bytes {start}-{len(data) - 1}/{len(data)}"} if start else {}
        return httpx.Response(206 if start else 200, headers=headers, stream=Line(data[start:], plan, self.clock))


@pytest.fixture
def clock(monkeypatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(hub_files, "_clock", clock)
    monkeypatch.setattr(transfer_module, "_clock", clock)
    monkeypatch.setattr(hub_files, "_sleep", clock.sleep)
    return clock


@pytest.fixture
def hub(monkeypatch, clock) -> Hub:
    constants = pytest.importorskip("huggingface_hub.constants")
    monkeypatch.setattr(constants, "HF_HUB_OFFLINE", False)  # nothing here reaches the network
    hub = Hub(FILES, clock)
    monkeypatch.setattr(hub_files, "_transport", hub)
    return hub


def _fetch(tmp_path: Path, transfer: Transfer | None = None) -> Path:
    return download(REPO, FILES, COMMIT, tmp_path, transfer or Transfer())


def _part(tmp_path: Path) -> Path:
    return hub_files.repo_folder(tmp_path, REPO) / "blobs" / f"{hashlib.sha256(BIG).hexdigest()}{hub_files.PART_SUFFIX}"


def _starts(hub: Hub, name: str = "model.onnx") -> list[int]:
    return [start for got, start in hub.gets if got == name]


# ── The files ───────────────────────────────────────────────────────────────────────────────────


def test_the_files_land_in_the_cache_where_huggingface_hub_looks_for_them(hub, tmp_path):
    from huggingface_hub import snapshot_download, try_to_load_from_cache

    folder = download_latest(REPO, FILES, tmp_path, Transfer())
    assert {path.name: path.read_bytes() for path in folder.iterdir()} == FILES
    assert try_to_load_from_cache(REPO, "model.onnx", cache_dir=tmp_path) == str(folder / "model.onnx")
    # What onnx-asr calls to load a model by its name.
    assert snapshot_download(REPO, cache_dir=tmp_path, local_files_only=True) == str(folder)
    assert list((folder.parent.parent / "blobs").iterdir()) == []


def test_files_that_are_there_need_no_network(hub, tmp_path):
    _fetch(tmp_path)
    download_latest(REPO, FILES, tmp_path, Transfer())
    hub.online = False
    transfer = Transfer()
    _fetch(tmp_path, transfer)
    download_latest(REPO, FILES, tmp_path, transfer)
    assert transfer.snapshot()["phase"] == ""  # nothing was asked for


def test_an_unpinned_file_is_checked_against_the_servers_own_checksum(hub, tmp_path, monkeypatch):
    part = _part(tmp_path)
    part.parent.mkdir(parents=True)
    part.write_bytes(b"\0" * 1000)  # a partial file that a crash left broken
    with pytest.raises(ChecksumMismatch, match=r"model\.onnx is not the expected file"):
        download_latest(REPO, FILES, tmp_path, Transfer())
    assert not (hub_files.repo_folder(tmp_path, REPO) / "refs" / "main").exists()  # not a copy to be used
    folder = download_latest(REPO, FILES, tmp_path, Transfer())  # Retry
    assert (folder / "model.onnx").read_bytes() == BIG


def test_offline_mode_downloads_nothing(hub, tmp_path, monkeypatch):
    from huggingface_hub.errors import OfflineModeIsEnabled

    monkeypatch.setattr("huggingface_hub.constants.HF_HUB_OFFLINE", True)
    with pytest.raises(OfflineModeIsEnabled):
        _fetch(tmp_path)
    assert hub.heads == 0


def test_every_file_is_checked_before_it_enters_the_snapshot_also_across_a_retry(hub, clock, tmp_path):
    """A file that arrived broken never counts, also when the download stops before the end and Retry goes on."""
    files = {"config.json": b"{}", "vocab.txt": b"words " * 100, "model.onnx": BIG}
    hub.files = dict(files)
    hub.tampered["vocab.txt"] = b"sword " * 100  # same size, other bytes
    with pytest.raises(ChecksumMismatch, match=r"vocab\.txt is not the expected file"):
        download_latest(REPO, files, tmp_path, Transfer())
    snapshot = hub_files.repo_folder(tmp_path, REPO) / "snapshots" / COMMIT
    assert sorted(p.name for p in snapshot.iterdir()) == ["config.json"]  # checked; the broken one is gone

    hub.tampered.clear()
    hub.plans["model.onnx"] = [[(600_000, 1.0), (None, 30.0)], [(None, 30.0)]]
    with pytest.raises(ConnectionError):
        download_latest(REPO, files, tmp_path, Transfer())
    hub.plans.clear()
    folder = download_latest(REPO, files, tmp_path, Transfer())  # Retry
    assert {path.name: path.read_bytes() for path in folder.iterdir()} == files


def test_a_part_left_by_huggingface_hub_is_never_resumed(hub, tmp_path):
    """Its xet download may have written out of order: appending to it would make a broken file."""
    blobs = hub_files.repo_folder(tmp_path, REPO) / "blobs"
    blobs.mkdir(parents=True)
    etag = hashlib.sha256(BIG).hexdigest()
    left = [blobs / f"{etag}.incomplete", blobs / f"{etag}.0a1b2c3d.incomplete"]
    for path in left:
        path.write_bytes(b"\xff" * 300_000)
    assert (download_latest(REPO, FILES, tmp_path, Transfer()) / "model.onnx").read_bytes() == BIG
    assert _starts(hub) == [0] and not any(path.exists() for path in left)


# ── A connection that stalls, trickles or is merely slow ────────────────────────────────────────


def test_a_connection_that_hangs_is_given_up_and_the_download_goes_on_where_it_was(hub, clock, tmp_path):
    hub.plans["model.onnx"] = [[(600_000, 1.0), (None, STALL_S)], [(len(BIG), 1.0)]]
    assert (_fetch(tmp_path) / "model.onnx").read_bytes() == BIG
    assert _starts(hub) == [0, 600_000]


def test_a_connection_that_only_trickles_is_given_up_after_about_30_seconds(hub, clock, tmp_path):
    """The hand test: fast to 99.9 %, then 0.5 kB/s for minutes, and a new connection finished in seconds."""
    hub.plans["model.onnx"] = [[(250_000, 1.0)] * 4 + [(500, 1.0)], [(len(BIG), 1.0)]]
    began = clock.now
    assert (_fetch(tmp_path) / "model.onnx").read_bytes() == BIG
    assert len(_starts(hub)) == 2 and _starts(hub)[1] > 1_000_000  # nothing is fetched twice
    assert 30 <= clock.now - began <= 45


@pytest.mark.parametrize("pace", [(500, 1.0), (50, 1.0), (2_000, 20.0)])
def test_a_slow_steady_line_is_never_given_up(hub, clock, tmp_path, pace):
    hub.files["model.onnx"] = BIG[:30_000]
    hub.plans["model.onnx"] = [[pace]]
    transfer = Transfer()
    assert (_fetch(tmp_path, transfer) / "model.onnx").read_bytes() == BIG[:30_000]
    assert _starts(hub) == [0] and clock.slept == []


def test_a_line_that_became_slow_for_good_is_left_alone_after_two_new_connections(hub, clock, tmp_path):
    hub.plans["model.onnx"] = [[(900_000, 1.0), (500, 1.0)], [(500, 1.0)]]
    assert (_fetch(tmp_path) / "model.onnx").read_bytes() == BIG
    assert len(_starts(hub)) == 1 + hub_files.MAX_RECONNECTS


def test_a_dead_line_ends_in_an_error_and_retry_goes_on(hub, clock, tmp_path):
    hub.plans["model.onnx"] = [[(600_000, 1.0), (None, 30.0)], [(None, 30.0)]]
    with pytest.raises(ConnectionError) as failure:
        _fetch(tmp_path)
    assert md.is_offline(failure.value)
    assert len(_starts(hub)) == 2 + hub_files.MAX_FAILURES
    assert _part(tmp_path).stat().st_size == 600_000

    hub.plans.clear()
    hub.gets.clear()
    assert (_fetch(tmp_path) / "model.onnx").read_bytes() == BIG
    assert _starts(hub) == [600_000]


def test_a_failure_is_forgiven_as_soon_as_bytes_arrive_again(hub, clock, tmp_path):
    hub.plans["model.onnx"] = [[(100_000, 1.0), (None, 30.0)]]  # every connection brings 100 kB, then hangs
    assert (_fetch(tmp_path) / "model.onnx").read_bytes() == BIG
    assert len(_starts(hub)) > hub_files.MAX_FAILURES + 2


def test_a_server_that_ignores_the_range_starts_the_file_again(hub, clock, tmp_path):
    hub.ranges = False
    hub.plans["model.onnx"] = [[(600_000, 1.0), (None, 30.0)], [(len(BIG), 1.0)]]
    transfer = Transfer()
    assert (_fetch(tmp_path, transfer) / "model.onnx").read_bytes() == BIG
    assert transfer.snapshot()["done"] == transfer.snapshot()["total"] == sum(map(len, FILES.values()))


def test_a_server_that_ignores_the_range_is_not_called_offline_while_bytes_arrive(hub, clock, tmp_path):
    """Every new connection starts the file again and ends below the point reached before: still no failure."""
    hub.ranges = False
    hub.plans["model.onnx"] = [[(300_000, 1.0), (None, 30.0)]] * (hub_files.MAX_FAILURES + 3) + [[(len(BIG), 1.0)]]
    assert (_fetch(tmp_path) / "model.onnx").read_bytes() == BIG
    assert _starts(hub) == [0] * (hub_files.MAX_FAILURES + 4)


def test_a_file_that_is_longer_than_announced_is_refused(hub, tmp_path):
    hub.ranges = False
    hub.headers = {
        "x-repo-commit": COMMIT,
        "x-linked-etag": "b" * 64,
        "x-linked-size": "1",
        "location": "https://storage.hf.co/x",
    }
    with pytest.raises(ChecksumMismatch):
        _fetch(tmp_path)
    assert len(hub.gets) == 1


# ── Errors the page shows ───────────────────────────────────────────────────────────────────────


def test_without_a_network_the_error_comes_at_once(hub, clock, tmp_path):
    hub.online = False
    with pytest.raises(ConnectionError) as failure:
        _fetch(tmp_path)
    assert md.is_offline(failure.value) and clock.slept == []


@pytest.mark.parametrize(("status", "tries_again"), [(404, False), (403, False), (503, True), (429, True)])
def test_a_refusal_of_the_server_is_not_called_offline(hub, clock, tmp_path, status, tries_again):
    hub.status = status
    with pytest.raises(httpx.HTTPStatusError) as failure:
        _fetch(tmp_path)
    assert not md.is_offline(failure.value) and md._refusal(failure.value) == status
    assert bool(clock.slept) is tries_again


def test_an_answer_that_is_not_hugging_faces_is_refused(hub, tmp_path):
    from huggingface_hub.errors import FileMetadataError

    for headers in ({}, {"x-repo-commit": "../..", "x-linked-etag": "../x", "x-linked-size": "5"}):
        hub.headers = {**headers, "location": "https://hotel.example/login"}
        with pytest.raises((FileMetadataError, httpx.HTTPStatusError)) as failure:
            _fetch(tmp_path)
        assert not md.is_offline(failure.value) and md._is_temporary(failure.value)
    assert list(tmp_path.rglob(f"*{hub_files.PART_SUFFIX}")) == []


# ── What the page shows ─────────────────────────────────────────────────────────────────────────


def test_the_figures_are_the_bytes_that_arrived(clock):
    transfer = Transfer()
    transfer.begin()
    assert transfer.snapshot() == {"phase": "downloading", "total": None, "done": 0, "speed": None, "stalled": False}
    transfer.expect(total=100_000_000, done=20_000_000)  # a resumed file counts, but is no speed
    assert transfer.snapshot()["speed"] is None
    for _ in range(10):
        clock.now += 1
        transfer.add(2_000_000)
    seen = transfer.snapshot()
    assert (seen["done"], seen["speed"], seen["stalled"]) == (40_000_000, 2_000_000, False)


def test_the_speed_is_smooth_and_gone_in_a_stall(clock):
    transfer = Transfer()
    transfer.begin()
    transfer.expect(10**9, 0)
    speeds = []
    for second in range(20):
        clock.now += 1
        transfer.add(8_000_000 if second % 2 else 12_000_000)
        speeds.append(transfer.snapshot()["speed"])
    assert all(abs(a - b) <= 2_000_000 for a, b in pairwise(speeds[5:]))
    clock.now += 3
    assert 0 < transfer.snapshot()["speed"] < 10_000_000
    clock.now += 3
    assert transfer.snapshot()["speed"] is None and transfer.snapshot()["stalled"] is False
    clock.now += 5
    assert transfer.snapshot()["stalled"] is True
    transfer.add(5_000_000)
    assert transfer.snapshot()["stalled"] is False and transfer.snapshot()["speed"] == 1_000_000


def test_a_stall_is_said_after_ten_seconds_also_before_the_first_byte(clock):
    transfer = Transfer()
    transfer.begin()
    clock.now += 9
    assert transfer.snapshot()["stalled"] is False
    clock.now += 1
    assert transfer.snapshot()["stalled"] is True
    transfer.enter("checking")
    assert (transfer.snapshot()["stalled"], transfer.snapshot()["speed"]) == (False, None)


def test_a_trickle_counts_as_a_stall_on_the_page_and_a_slow_line_does_not(clock):
    fast, slow = Transfer(), Transfer()
    fast.begin()
    slow.begin()
    for _ in range(5):
        clock.now += 1
        fast.add(15_000_000)
        slow.add(500)
    for _ in range(12):
        clock.now += 1
        fast.add(500)
        slow.add(500)
    assert fast.snapshot()["stalled"] is True and fast.snapshot()["speed"] is None
    assert slow.snapshot()["stalled"] is False and slow.snapshot()["speed"] == 500


def test_the_dashboard_gets_the_figures_of_the_transfer(clock, monkeypatch):
    release = threading.Event()
    md.start(V3, release.wait)
    try:
        transfer = md._transfer(V3)
        transfer.begin()
        transfer.expect(652_183_999, 0)
        for _ in range(28):
            clock.now += 1
            transfer.add(14_900_000)
        assert md.figures(V3) == {
            "phase": "downloading",
            "progress": 63,
            "downloaded_mb": 417,
            "total_mb": 652,
            "speed": 14_900_000,
            "stalled": False,
        }
        transfer.enter("checking")
        assert (md.figures(V3)["phase"], md.figures(V3)["progress"]) == ("checking", None)
    finally:
        release.set()


def test_parakeet_v3_downloads_its_own_files_only_while_the_users_download_runs(monkeypatch, tmp_path):
    asked: list[tuple] = []
    monkeypatch.setattr(hub_files, "download_latest", lambda repo, names, cache, transfer: asked.append((repo, names)))
    assert md.fetch_files(V3) is False and asked == []  # a load that nobody clicked for

    done = threading.Event()
    result: list[bool] = []

    def load() -> None:
        result.append(md.fetch_files(V3))
        done.set()

    md.start(V3, load)
    assert done.wait(5) and result == [True]
    assert asked[0][0] == "istupakov/parakeet-tdt-0.6b-v3-onnx" and "encoder-model.int8.onnx" in asked[0][1]
    assert md.fetch_files("whisper-large-v3-turbo") is False


@needs_node
def test_the_page_says_the_figures_the_stall_and_the_check():
    source = (STATIC / "dashboard-settings-models.js").read_text(encoding="utf-8")
    names = ("describeSpeed", "describeModelFigures", "describeModelStall", "describeModelProgress")
    script = "".join(re.search(rf"^function {name}\(.*?^}}\n", source, re.S | re.M).group(0) for name in names)
    base = {"phase": "downloading", "progress": 64, "downloaded_mb": 418, "total_mb": 652, "speed": 14_900_000}
    rows = [
        base,
        {**base, "speed": 312_000},
        {**base, "speed": 512},
        {**base, "speed": None, "stalled": True},
        {"phase": "downloading", "progress": None, "downloaded_mb": 0, "total_mb": None, "stalled": True},
        {**base, "phase": "checking", "progress": None},
    ]
    script += (
        f'console.log(JSON.stringify({json.dumps(rows)}.map((d) => describeModelProgress("Downloading Ultra...", d))))'
    )
    out = subprocess.run(["node", "-e", script], capture_output=True, encoding="utf-8", check=True, timeout=30)
    assert json.loads(out.stdout) == [
        "Downloading Ultra... 64% · 418 of 652 MB · 14.9 MB/s",
        "Downloading Ultra... 64% · 418 of 652 MB · 312 kB/s",
        "Downloading Ultra... 64% · 418 of 652 MB · 0.5 kB/s",
        "Downloading Ultra... 64% · 418 of 652 MB. Still trying, the connection is slow right now.",
        "Downloading Ultra... Still trying, the connection is slow right now.",
        "Checking the files...",
    ]


# ── Over a real socket ──────────────────────────────────────────────────────────────────────────


def test_a_real_connection_that_hangs_is_given_up_and_resumed(monkeypatch, tmp_path):
    """The read timeout itself: the fakes above only pretend to time out."""
    monkeypatch.setattr(hub_files, "STALL_S", 0.5)
    monkeypatch.setattr(hub_files, "_sleep", lambda seconds: None)
    starts: list[int] = []
    released = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            pass

        def do_GET(self) -> None:
            start = int((self.headers.get("Range") or "bytes=0-")[6:-1])
            starts.append(start)
            self.send_response(206 if start else 200)
            self.send_header("Content-Length", str(len(BIG) - start))
            if start:
                self.send_header("Content-Range", f"bytes {start}-{len(BIG) - 1}/{len(BIG)}")
            self.end_headers()
            if start:
                self.wfile.write(BIG[start:])
            else:
                self.wfile.write(BIG[:300_000])
                self.wfile.flush()
                released.wait(10)  # nothing more comes, and the connection stays open

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/model.onnx"
        file = hub_files._RemoteFile("model.onnx", url, COMMIT, "e" * 64, len(BIG))
        with hub_files._client() as client:
            hub_files._fetch(client, file, tmp_path / "part", Transfer())
    finally:
        released.set()
        server.shutdown()
        server.server_close()
    assert (tmp_path / "part").read_bytes() == BIG
    assert starts == [0, 300_000]
