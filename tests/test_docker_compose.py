"""The Docker inference servers are reachable from this PC only."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

import pytest

from nexusvox.config import CustomServerConfig, InferenceConfig
from nexusvox.config_sections.inference import MODEL_REGISTRY, loopback_url
from nexusvox.system.docker_ctl import DOCKER_DIR
from nexusvox.transcription.transcriber import create_transcriber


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
    ("url", "sent_to"),
    [
        ("http://localhost:8002/v1/audio/transcriptions", "http://127.0.0.1:8002/v1/audio/transcriptions"),
        ("http://localhost:8003/v1/audio/transcriptions/", "http://127.0.0.1:8003/v1/audio/transcriptions/"),
        ("http://LOCALHOST:8002/v1/audio/transcriptions", "http://127.0.0.1:8002/v1/audio/transcriptions"),
        ("http://localhost:8002", "http://127.0.0.1:8002"),
        ("ws://user@localhost:8003/v1/realtime?a=1", "ws://user@127.0.0.1:8003/v1/realtime?a=1"),
        ("http://localhost:9000/v1/audio/transcriptions", "http://localhost:9000/v1/audio/transcriptions"),
        ("http://gpu-box:8002/v1/audio/transcriptions", "http://gpu-box:8002/v1/audio/transcriptions"),
        ("http://localhost:bad/v1", "http://localhost:bad/v1"),
        ("", ""),
    ],
)
def test_localhost_on_a_container_port_becomes_the_loopback_address(url, sent_to):
    assert loopback_url(url) == sent_to


@pytest.mark.parametrize(
    "config",
    [
        InferenceConfig(server_url="http://localhost:8002/v1/audio/transcriptions/"),
        InferenceConfig(
            model="custom-server",
            custom=CustomServerConfig(url="http://localhost:8002/v1/audio/transcriptions"),
        ),
        InferenceConfig(
            model="custom-server",
            custom=CustomServerConfig(url="ws://localhost:8002/v1/realtime", protocol="realtime"),
        ),
    ],
)
def test_both_server_clients_connect_to_the_loopback_address(config):
    client = create_transcriber(config, device="cuda")
    assert "//127.0.0.1:8002/" in client._server_url
    assert client.device != "remote"
