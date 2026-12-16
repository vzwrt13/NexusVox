"""Run by `test_isolation.py` in a pytest of its own, with a fake cache in the place of the developer's real one.

Not collected by the suite (the name has no `test_` prefix). No test here uses a fixture that redirects a folder.
"""

from __future__ import annotations

import isolation
import pytest

from nexusvox.system import paths

WHISPER = "whisper-large-v3-turbo"
REPO = "models--deepdml--faster-whisper-large-v3-turbo-ct2"


def _delete(client):
    return client.post("/api/models/delete", json={"model": WHISPER})


def test_the_delete_route_reaches_the_temporary_cache_only(flask_client):
    assert _delete(flask_client).status_code == 400  # the model of the "real" cache is not seen
    snapshot = paths.hf_hub_cache() / REPO / "snapshots" / "wrev"
    snapshot.mkdir(parents=True)
    (snapshot / "model.bin").write_bytes(b"temporary")
    assert _delete(flask_client).status_code == 200  # the route does delete what it sees
    assert not snapshot.exists()


def test_a_test_that_opts_in_reads_the_real_cache_and_cannot_delete_from_it(flask_client, real_model_cache):
    model = real_model_cache / REPO / "snapshots" / "wrev" / "model.bin"
    assert paths.hf_hub_cache() == real_model_cache
    assert model.read_bytes() == b"real"
    with pytest.raises(isolation.RealDataError):
        _delete(flask_client)
    assert model.read_bytes() == b"real"
