"""Docker Compose orchestration for switching between model containers."""

from __future__ import annotations

import logging
import shutil
import subprocess
import time
from pathlib import Path

import httpx

from .paths import DOCKER_UNAVAILABLE_MSG, is_frozen

logger = logging.getLogger("nexusvox.docker_ctl")

DOCKER_DIR = Path(__file__).resolve().parents[3] / "docker"

_MISSING_DOCKER_MSG = (
    "Docker is not installed or not in PATH. CPU models (Whisper) do not need "
    "Docker — select a CPU-capable model in the dashboard Settings tab."
)


class ImageNotBuilt(RuntimeError):
    """The image of a container is not on this PC, and it was not to be built."""


def _run_compose(args: list[str]) -> subprocess.CompletedProcess[str]:
    if is_frozen():
        # The compose files are not shipped in the installed app.
        raise RuntimeError(DOCKER_UNAVAILABLE_MSG)
    try:
        return subprocess.run(
            ["docker", "compose", *args],
            cwd=DOCKER_DIR,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(_MISSING_DOCKER_MSG) from exc


def unavailable_reason() -> str | None:
    """Why Docker cannot be used right now, as a short phrase, or None when the daemon answers.

    Only "Docker is out of reach" counts: a running Docker whose compose run fails (port in use, image
    error) is a real error and stays one.
    """
    if is_frozen():
        return "Docker is not available in the installed app"
    if shutil.which("docker") is None:
        return "Docker is not installed"
    try:
        result = subprocess.run(["docker", "info"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return "Docker is not running"
    return None if result.returncode == 0 else "Docker is not running"


def stop_profile(profile: str) -> None:
    """Stop containers for a Docker Compose profile."""
    logger.info("Stopping Docker profile: %s", profile)
    result = _run_compose(["--profile", profile, "stop"])
    if result.returncode != 0:
        logger.error("docker compose stop failed: %s", result.stderr)
        raise RuntimeError(f"Failed to stop profile {profile}: {result.stderr}")
    logger.info("Stopped Docker profile: %s", profile)


def start_profile(profile: str, *, build: bool = True) -> None:
    """Start containers for a Docker Compose profile (detached).

    Without `build` an image that is not there raises `ImageNotBuilt` at once, instead of a build of many gigabytes.
    """
    logger.info("Starting Docker profile: %s", profile)
    result = _run_compose(["--profile", profile, "up", "-d", *([] if build else ["--no-build", "--pull", "never"])])
    if result.returncode != 0:
        if not build and "No such image" in result.stderr:
            raise ImageNotBuilt(f"The image of profile {profile} is not built")
        logger.error("docker compose up failed: %s", result.stderr)
        raise RuntimeError(f"Failed to start profile {profile}: {result.stderr}")
    logger.info("Started Docker profile: %s", profile)


def is_running(profile: str) -> bool:
    """Whether a container of a Docker Compose profile is up, whatever its health check says: it holds its port."""
    statuses = [arg for status in ("running", "restarting", "paused") for arg in ("--status", status)]
    result = _run_compose(["--profile", profile, "ps", "-q", *statuses])
    if result.returncode != 0:
        raise RuntimeError(f"Failed to look for profile {profile}: {result.stderr}")
    return bool(result.stdout.strip())


def wait_for_model(url: str, model: str, timeout: float = 120.0, interval: float = 2.0) -> str:
    """Poll the health endpoint of a container that names its model, until it is settled:

    "ready": it runs `model`. "preparing": it is still getting the model ready, which may take many minutes the first
    time (a download and a conversion); reported at once, or when the time is up while it is only loading. "failed":
    anything else, such as another model on the port, an error, or no answer in time.
    """
    logger.info("Waiting for %s to run %s (timeout=%.0fs)", url, model, timeout)
    deadline = time.monotonic() + timeout
    loading = False
    with httpx.Client(timeout=3.0) as client:
        while time.monotonic() < deadline:
            try:
                resp = client.get(url)
                reply = resp.json()
            except (httpx.TransportError, ValueError):  # not listening yet, or no JSON
                reply = None
            if isinstance(reply, dict) and resp.status_code == 200:
                if reply.get("model") == model:
                    logger.info("Health check passed: %s", url)
                    return "ready"
                logger.warning("The server at %s runs %s, not %s", url, reply.get("model") or "another model", model)
                return "failed"
            status = reply.get("status") if isinstance(reply, dict) and reply.get("model") == model else None
            if status == "preparing":
                return "preparing"
            if status == "error":
                logger.warning("%s could not be loaded: %s", model, reply.get("error"))
                return "failed"
            loading = status == "loading"
            time.sleep(interval)
    logger.warning("No finished start after %.0fs: %s", timeout, url)
    return "preparing" if loading else "failed"


def wait_for_healthy(url: str, timeout: float = 120.0, interval: float = 2.0) -> bool:
    """Poll a health endpoint until it returns HTTP 200 or timeout expires."""
    logger.info("Waiting for %s to become healthy (timeout=%.0fs)", url, timeout)
    deadline = time.monotonic() + timeout
    with httpx.Client(timeout=3.0) as client:
        while time.monotonic() < deadline:
            try:
                resp = client.get(url)
                if resp.status_code == 200:
                    logger.info("Health check passed: %s", url)
                    return True
            except httpx.TransportError:
                # Refused, reset, disconnected without a reply, timed out: a container that is still loading its
                # model drops connections like this. Only the deadline ends the wait.
                pass
            time.sleep(interval)
    logger.warning("Health check timed out after %.0fs: %s", timeout, url)
    return False
