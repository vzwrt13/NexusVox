"""Is a newer release out? One GET to the GitHub API, only when the user clicks *Check for updates*.

Nothing is downloaded or installed from here: the answer is a message, a link to the release page and, when the
release carries the Windows installer, where it is and how large (`system/update_install.py` downloads it, but only
on a second click). The request carries no identifier of the user or the PC (no cookie, no account, no machine id);
the User-Agent names the app and its version, which GitHub requires some User-Agent for.
"""

from __future__ import annotations

import logging
import re
import threading

import httpx

from nexusvox import __version__

logger = logging.getLogger(__name__)

REPO = "vzwrt13/NexusVox"
LATEST_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_URL = f"https://github.com/{REPO}/releases"
# The one release asset the app may download: the per-user installer, under its fixed name (packaging/nexusvox.iss).
INSTALLER_NAME = "NexusVox-Setup.exe"
# A byte-identical copy of the installer that only the in-app updater downloads, so GitHub's download counts tell new
# installs (`NexusVox-Setup.exe`) and in-app updates apart without any telemetry. Releases without it, or where it
# differs from the setup, use `NexusVox-Setup.exe`. Only apps from 1.0.4 on download the update copy: updates from
# older apps still count as `NexusVox-Setup.exe` downloads.
UPDATE_ASSET_NAME = "NexusVox-Update.exe"
_ASSET_NAMES = (UPDATE_ASSET_NAME, INSTALLER_NAME)
_DOWNLOAD_PREFIX = f"https://github.com/{REPO}/releases/download/"
_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def is_release_url(url: object) -> bool:
    """True only for the project's own GitHub releases pages; nothing else may be opened from the dashboard."""
    if not isinstance(url, str) or any(c.isspace() or ord(c) < 32 for c in url):
        return False
    if url == RELEASES_URL:
        return True
    return url.startswith(RELEASES_URL) and url[len(RELEASES_URL)] in "/?#" and not url.startswith(RELEASES_URL + "/..")


def is_installer_url(url: object) -> bool:
    """True only for the installer (`NexusVox-Update.exe` or `NexusVox-Setup.exe`) of a release of this project."""
    if not isinstance(url, str) or not url.startswith(_DOWNLOAD_PREFIX):
        return False
    tag, slash, name = url[len(_DOWNLOAD_PREFIX) :].partition("/")
    return bool(slash) and name in _ASSET_NAMES and bool(_TAG_RE.match(tag)) and ".." not in tag


def _candidate(assets: list, name: str) -> dict | None | bool:
    """The usable `{"url", "size", "sha256"}` of the asset called `name`; None when it is absent, False when it is
    there but unusable."""
    for asset in assets:
        if not isinstance(asset, dict) or asset.get("name") != name:
            continue
        url, size, digest = asset.get("browser_download_url"), asset.get("size"), asset.get("digest")
        if not is_installer_url(url) or not url.endswith("/" + name):
            return False
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            return False
        sha256 = digest[len("sha256:") :] if isinstance(digest, str) and _DIGEST_RE.match(digest) else None
        return {"url": url, "size": size, "sha256": sha256}
    return None


def _same_file(a: dict, b: dict) -> bool:
    """True when two assets are the same bytes as far as GitHub tells: the digests when both have one, else the size."""
    if a["sha256"] and b["sha256"]:
        return a["sha256"] == b["sha256"]
    return a["size"] == b["size"]


def _installer(assets: object) -> dict | None:
    """`{"url", "size", "sha256"}` of the release's installer, or None when the release has none this app may use.

    `NexusVox-Update.exe` is preferred, but only when it is the same file as `NexusVox-Setup.exe` (a maintainer who
    re-uploads just one of them, or a draft published with CI's unsigned copy, must not break every update). A release
    without it (older ones) uses `NexusVox-Setup.exe`."""
    if not isinstance(assets, list):
        return None
    update = _candidate(assets, UPDATE_ASSET_NAME)
    setup = _candidate(assets, INSTALLER_NAME)
    if update and (not setup or _same_file(update, setup)):
        return update
    return setup or None


# httpx applies this to each phase (connect, read, ...) and not to the DNS lookup, so `_get` also caps the whole call.
TIMEOUT_S = 5.0
DEADLINE_S = 8.0

_VERSION_RE = re.compile(r"^v?(\d+(?:\.\d+)*)(?:[-.]?(dev|a|alpha|b|beta|c|rc|pre|preview)\.?(\d*))?", re.IGNORECASE)
# Pre-release kinds in order, all before the final release (rank 9).
_PRE_RANK = {"dev": 0, "a": 1, "alpha": 1, "b": 2, "beta": 2, "c": 3, "rc": 3, "pre": 3, "preview": 3}
_FINAL_RANK = 9


def installed_version() -> str:
    """The version of the code that is running: the same constant the feedback report names."""
    return __version__


def parse_version(text: object) -> tuple | None:
    """A sortable key for `v1.2.3` or `1.0.0rc1`; a pre-release sorts before its final. None if unreadable."""
    match = _VERSION_RE.match(text.strip()) if isinstance(text, str) else None
    if not match:
        return None
    parts = [int(part) for part in match.group(1).split(".")]
    while len(parts) > 1 and parts[-1] == 0:  # 1.0 and 1.0.0 are the same release
        parts.pop()
    kind = match.group(2)
    if kind is None:
        return tuple(parts), _FINAL_RANK, 0
    return tuple(parts), _PRE_RANK[kind.lower()], int(match.group(3) or 0)


def _release_page(url: object, tag: str) -> str:
    """The release page from the reply when it is on this repository's GitHub page, else a link built from the tag."""
    if isinstance(url, str) and url.startswith(f"https://github.com/{REPO}/"):
        return url
    return f"{RELEASES_URL}/tag/{tag}" if tag else RELEASES_URL


def _get(headers: dict[str, str]) -> httpx.Response:
    """One GET that gives up after `DEADLINE_S` in total (a slow DNS lookup included). Raises `httpx.HTTPError`."""
    box: dict[str, object] = {}

    def run() -> None:
        try:
            box["response"] = httpx.get(LATEST_URL, headers=headers, timeout=TIMEOUT_S, follow_redirects=True)
        except Exception as exc:  # handed to the caller's thread below
            box["error"] = exc

    worker = threading.Thread(target=run, name="update-check", daemon=True)
    worker.start()
    worker.join(DEADLINE_S)
    if "response" in box:
        return box["response"]  # type: ignore[return-value]
    error = box.get("error")
    if isinstance(error, httpx.HTTPError):
        raise error
    if error is not None:
        raise httpx.TransportError(error.__class__.__name__)
    raise httpx.TimeoutException("update check took too long")


def check_for_update(current: str | None = None) -> dict:
    """`{"ok": True, "current", "latest", "newer", "url", "installer", "message"}`, or `{"error", "message"}` when it
    cannot tell. `installer` is `{"url", "size", "sha256"}` for a newer release that carries the installer, else None;
    `sha256` is None when GitHub sent no digest."""
    current = current or installed_version()
    headers = {"User-Agent": f"NexusVox/{current}", "Accept": "application/vnd.github+json"}
    try:
        response = _get(headers)
    except httpx.HTTPError as exc:
        logger.info("Update check failed: %s", exc.__class__.__name__)
        return {"error": "offline", "message": "Could not reach GitHub. Check your internet connection and try again."}
    if response.status_code == 404:
        # GitHub also answers 404 for a repository it cannot show, so this is "nothing to compare", never "up to date".
        return {
            "ok": True,
            "current": current,
            "latest": None,
            "newer": False,
            "url": RELEASES_URL,
            "installer": None,
            "message": "GitHub shows no published release yet, so there is nothing to compare with.",
        }
    if response.status_code != 200:
        logger.info("Update check refused: HTTP %d", response.status_code)
        return {
            "error": "server",
            "message": f"GitHub could not answer (HTTP {response.status_code}). Try again later.",
        }
    try:
        body = response.json()
    except ValueError:
        body = None
    tag = body.get("tag_name") if isinstance(body, dict) else None
    latest, have = parse_version(tag), parse_version(current)
    if latest is None or have is None:
        return {"error": "unreadable", "message": "GitHub's answer could not be read. Try again later."}
    shown = tag.strip().lstrip("vV")
    newer = latest > have
    return {
        "ok": True,
        "current": current,
        "latest": shown,
        "newer": newer,
        "url": _release_page(body.get("html_url"), tag.strip()),
        "installer": _installer(body.get("assets")) if newer else None,
        "message": f"Version {shown} is available." if newer else "You have the newest version.",
    }
