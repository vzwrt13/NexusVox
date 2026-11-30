"""The Docker inference servers are reachable from this PC only."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

import pytest

from nexusvox.config import load_config
from nexusvox.config_sections.inference import MODEL_REGISTRY
from nexusvox.system.docker_ctl import DOCKER_DIR


def _published_ports() -> list[str]:
    compose = (DOCKER_DIR / "docker-compose.yml").read_text(encoding="utf-8")
    blocks = re.findall(r"^ +ports:.*\n((?: +(?:-|#).*\n)+)", compose, re.MULTILINE)
    assert len(blocks) == len(re.findall(r"^ +ports:", compose, re.MULTILINE))  # no inline list slips past
    return [port for block in blocks for port in re.findall(r"^ +- +[\"']?([^\"'\s]+)", block, re.MULTILINE)]


def test_every_published_port_binds_to_loopback():
    ports = _published_ports()
    assert ports
    assert all(port.startswith("127.0.0.1:") for port in ports), ports


def test_registry_urls_reach_a_published_port_by_address():
    published = {int(port.split(":")[1]) for port in _published_ports()}
    for info in MODEL_REGISTRY.values():
        if not info["docker_profile"]:
            continue
        for key in ("default_url", "health_url"):
            url = urlsplit(str(info[key]))
            assert url.hostname == "127.0.0.1", url
            assert url.port in published, url


@pytest.mark.parametrize(
    ("saved", "loaded"),
    [
        ("http://localhost:8002/v1/audio/transcriptions", "http://127.0.0.1:8002/v1/audio/transcriptions"),
        ("http://localhost:8003/v1/audio/transcriptions", "http://127.0.0.1:8003/v1/audio/transcriptions"),
        ("http://localhost:9000/v1/audio/transcriptions", "http://localhost:9000/v1/audio/transcriptions"),
        ("http://gpu-server:8002/v1/audio/transcriptions", "http://gpu-server:8002/v1/audio/transcriptions"),
    ],
)
def test_a_saved_localhost_default_is_loaded_as_the_loopback_address(tmp_path, saved, loaded):
    path = tmp_path / "config.toml"
    path.write_text(f'[inference]\nserver_url = "{saved}"\n', encoding="utf-8")
    assert load_config(path).inference.server_url == loaded
