"""A chat-completion call to a local language model server the user runs.

NexusVox does not ship or load a language model. It sends one request to the
server configured under `[llm]`: Ollama's own API (default, `protocol = "ollama"`,
which can switch a reasoning model's thinking off and keep the model loaded for
`keep_alive`) or any OpenAI-compatible `/chat/completions` endpoint
(`protocol = "openai"`: LM Studio, llama.cpp server, vLLM, a cloud API).
Callers decide what to do on failure; `LlmError` covers every way it can fail.

With `[llm].per_task` on there are two models, a fast one and the main one: `config_for` says which one does a
task, `active_models` which ones are in use (warmed up, kept loaded and released together).
"""

from __future__ import annotations

import dataclasses
import http.client
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from .config import LLM_E4B_MIN_VRAM_GB, LLM_TASKS, LlmConfig, LlmFastModel, LlmServer

logger = logging.getLogger(__name__)

_PROBE_TIMEOUT_S = 1.5
# How long a background caller (an upload's cleanup) waits for live requests (dictation, polish) to finish.
BACKGROUND_WAIT_S = 30.0

# Requests in flight that someone is waiting on. A model server answers one request at a time, so a
# background caller starts its next request only while this is zero: a live request then waits behind
# at most the background request already running, not behind a whole queue of them.
_live_lock = threading.Condition()
_live_requests = 0
_local = threading.local()

_FENCE_RE = re.compile(r"^```[\w-]*\n(.*)\n```$", re.DOTALL)
# A reasoning model behind protocol = "openai" has no `think: false` and may put its thinking first. Only a block that
# the reply opens itself is cut: a `</think>` in the middle of the text is the user's own (HTML, prompt notes).
_THINK_RE = re.compile(r"^<think>.*?</think>", re.DOTALL)
# Servers that answered the request for no thinking (`chat_template_kwargs`) with a client error: not asked again.
_NO_THINKING_REJECTED: set[str] = set()
# Models (`model_key`: address and name, since a gateway serves many) that refused `max_tokens` and want
# `max_completion_tokens` instead (newer OpenAI models): asked that way once a retry has worked.
_MAX_COMPLETION_TOKENS: set[tuple[str, str]] = set()
# What an error says when a server does not take a field at all, as against a value it dislikes ("max_tokens is too
# large", "exceeds the context length").
_UNSUPPORTED_RE = re.compile(
    r"unsupported|not supported|unknown|unrecognized|not permitted|not allowed|unexpected", re.I
)


@dataclasses.dataclass(frozen=True)
class LlmOptions:
    """Per-call options for `complete`: what a caller may ask of the model beyond the prompt.

    *max_tokens* caps the reply (Ollama `num_predict`, OpenAI-protocol `max_tokens`); *num_ctx* sets the context
    size (Ollama only: an OpenAI-protocol server fixes it when it loads the model, so it is not sent). None leaves
    the server's own default; an `LlmOptions()` with nothing set sends the same request as no options at all.

    Mind `num_ctx`: Ollama reloads a loaded model when a request asks for another context size than the one it is
    loaded with, and the core's own requests (warm-up, cleanup, polish) send none. A model that alternates between
    two sizes is reloaded on every switch, which on a slow PC outlasts the hook and cleanup timeouts.
    """

    max_tokens: int | None = None
    num_ctx: int | None = None

    def __post_init__(self) -> None:
        for name in ("max_tokens", "num_ctx"):
            value = getattr(self, name)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 1):
                raise ValueError(f"{name} must be a positive whole number or None, not {value!r}")


@dataclasses.dataclass(frozen=True)
class LlmReply:
    """The model's answer and whether the server cut it off at the reply cap (`LlmOptions.max_tokens`)."""

    text: str
    truncated: bool = False


class LlmError(Exception):
    """The model server could not be reached or gave no usable answer."""

    def __init__(self, message: str, *, timed_out: bool = False) -> None:
        super().__init__(message)
        self.timed_out = timed_out


def _fast_config(config: LlmConfig) -> LlmConfig | None:
    """The fast model as a config of its own, or None when it is not in use (`per_task` off, or none picked)."""
    fast = config.fast
    if not config.per_task or not fast.url or not fast.model:
        return None
    return dataclasses.replace(
        config,
        url=fast.url,
        protocol=fast.protocol,
        model=fast.model,
        api_key=fast.api_key,
        per_task=False,
        fast_tasks=[],
    )


def config_for(config: LlmConfig, task: str) -> LlmConfig:
    """The config of the model that does *task* (one of `LLM_TASKS`): the fast model when per-task models are on,
    one is picked and *task* is one of `fast_tasks`; the main model (`config` itself) otherwise."""
    fast = _fast_config(config)
    return fast if fast is not None and task in config.fast_tasks else config


def active_models(config: LlmConfig) -> list[LlmConfig]:
    """The models in use, main model first: the main model always (extensions use it too), the fast model when it
    has a task and is not the main model itself. Warm-up, renewal and release apply to these and no other."""
    models = [config]
    fast = _fast_config(config)
    if fast is not None and any(task in config.fast_tasks for task in LLM_TASKS):
        if model_key(fast) != model_key(config):
            models.append(fast)
    return models


def _request(config: LlmConfig, system: str, user: str) -> tuple[str, dict]:
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    base = config.url.rstrip("/")
    if config.protocol == "openai":
        body: dict = {"model": config.model, "messages": messages, "temperature": 0.2}
        if base not in _NO_THINKING_REJECTED:
            # llama.cpp's server reads this to keep a reasoning model from thinking first; others ignore it.
            body["chat_template_kwargs"] = {"enable_thinking": False}
        return f"{base}/chat/completions", body
    return f"{base}/api/chat", {
        "model": config.model,
        "messages": messages,
        "stream": False,
        "think": False,
        "keep_alive": _keep_alive_value(config.keep_alive),
        "options": {"temperature": 0.2},
    }


def _with_options(config: LlmConfig, body: dict, options: LlmOptions | None, completion_tokens: bool = False) -> dict:
    """*body* (from `_request`) with the per-call *options* added. Applied here and not inside `_request`, whose
    three arguments stay as they are: the Pro extension wraps it. No options, or none set: *body* unchanged."""
    if options is None:
        return body
    if config.protocol == "openai":
        if options.max_tokens is not None:
            body["max_completion_tokens" if completion_tokens else "max_tokens"] = options.max_tokens
        return body
    wanted = {"num_predict": options.max_tokens, "num_ctx": options.num_ctx}
    body["options"] = {**body["options"], **{key: value for key, value in wanted.items() if value is not None}}
    return body


def _keep_alive_value(keep_alive: str) -> str | int | float:
    """Ollama reads a bare number as seconds (`-1`: never unload, `0`: unload now) but rejects the string "-1"
    (a duration needs a unit), so a numeric setting goes out as a number and "10m" stays a string. A TOML float
    such as `-1.0` reaches here as "-1.0"."""
    try:
        number = float(keep_alive.strip())
    except ValueError:
        return keep_alive
    return int(number) if number.is_integer() else number


def _headers(config: LlmConfig) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if config.api_key:
        headers["Authorization"] = f"Bearer {config.api_key}"
    return headers


_DURATION_RE = re.compile(r"(\d+(?:\.\d+)?)(h|m|s)")
_UNIT_S = {"h": 3600.0, "m": 60.0, "s": 1.0}


def _keep_alive_seconds(keep_alive: str) -> float | None:
    """The keep_alive as seconds; None for "never" (negative), "unload now" (0) or what cannot be read."""
    value = _keep_alive_value(keep_alive)
    if isinstance(value, int | float):
        return float(value) if value > 0 else None
    text = value.strip()
    parts = _DURATION_RE.findall(text)
    if not parts or "".join(f"{n}{u}" for n, u in parts) != text:
        return None
    return sum(float(n) * _UNIT_S[u] for n, u in parts) or None


@contextmanager
def background() -> Iterator[None]:
    """Requests made by this thread inside the block yield to live requests (dictation, polish)."""
    previous = getattr(_local, "background", False)
    _local.background = True
    try:
        yield
    finally:
        _local.background = previous  # a nested block must not switch the outer one off


def complete(config: LlmConfig, system: str, user: str, options: LlmOptions | None = None) -> str:
    """The model's reply to one system + user message pair. Raises `LlmError`.

    *options* are per-call settings (reply cap, context size); None sends the request the server defaults decide.
    A caller that must know whether the reply was cut off at the cap uses `complete_reply`.
    Inside `background()` the request first waits (up to `BACKGROUND_WAIT_S`) until no live request runs.
    """
    return complete_reply(config, system, user, options).text


def complete_reply(config: LlmConfig, system: str, user: str, options: LlmOptions | None = None) -> LlmReply:
    """Like `complete`, but returns an `LlmReply`: the text and `truncated`, True when the server stopped the reply
    at its length limit (the cap in *options*, or its own). A truncated text is a usable beginning, not the whole
    answer: a caller that needs all of it falls back to its input. Raises `LlmError`."""
    global _live_requests
    if getattr(_local, "background", False):
        with _live_lock:
            _live_lock.wait_for(lambda: _live_requests == 0, timeout=BACKGROUND_WAIT_S)
        return _send(config, system, user, options)
    with _live_lock:
        _live_requests += 1
    try:
        return _send(config, system, user, options)
    finally:
        with _live_lock:
            _live_requests -= 1
            _live_lock.notify_all()


_GRACE_S = 1.0


def _post(request: urllib.request.Request, timeout_s: float) -> dict:
    """The JSON reply to *request*, or `TimeoutError` once *timeout_s* seconds have passed in all.

    The socket timeout only limits each single wait for bytes. The body is therefore read in pieces and the deadline
    is checked between them, so a server that trickles its answer is dropped (the connection closes, the server stops
    generating) and cannot hold the caller on. The request runs in its own thread and the caller gives up a moment
    after the deadline in any case, for a connect that never returns."""
    deadline = time.monotonic() + timeout_s
    outcome: dict = {}

    def run() -> None:
        try:
            with urllib.request.urlopen(request, timeout=timeout_s) as response:
                chunks = []
                while chunk := response.read(65536):
                    chunks.append(chunk)
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"no complete answer within {timeout_s:g} s")
                outcome["reply"] = json.loads(b"".join(chunks))
        except BaseException as exc:  # noqa: BLE001 - handed to the caller, who raises it there
            outcome["error"] = exc

    worker = threading.Thread(target=run, daemon=True, name="llm-request")
    worker.start()
    worker.join(timeout_s + _GRACE_S)
    if worker.is_alive():
        raise TimeoutError(f"no answer within {timeout_s:g} s")
    if "error" in outcome:
        raise outcome["error"]
    return outcome["reply"]


def _rejected_field(exc: urllib.error.HTTPError, body: dict) -> str | None:
    """Which optional field of *body* an HTTP error says the server does not accept, or None.

    Only a 400/422 that names the field counts (the reply cap: 400 only, and only when the error says the field is
    not supported at all): a too long prompt, a cap that is too large or a wrong model name answers 400 as well and
    says nothing of the sort. The error body is read once, here."""
    if exc.code not in (400, 422):
        return None
    try:
        detail = exc.read(4096).decode("utf-8", "replace")
    except (OSError, http.client.HTTPException):
        return None
    if "chat_template_kwargs" in body and "chat_template_kwargs" in detail:
        return "chat_template_kwargs"
    if exc.code == 400 and _UNSUPPORTED_RE.search(detail):
        for field in ("max_tokens", "max_completion_tokens"):
            if field in body and field in detail:
                return field
    return None


def _log_request(config: LlmConfig, started: float, outcome: str) -> None:
    """One INFO line per request to the model server: where, which model, how long and how it ended. Never the text,
    and never the API key or a password in the address."""
    try:
        parts = urllib.parse.urlsplit(config.url)
        where = (
            f"{parts.scheme}://{parts.hostname or ''}{f':{parts.port}' if parts.port else ''}{parts.path.rstrip('/')}"
        )
    except ValueError:  # a malformed port or address: the request failed on it, this line must not
        where = "(malformed address)"
    logger.info(
        "LLM request: %s (%s), model %s, %d ms, %s",
        where,
        config.protocol,
        config.model,
        round((time.monotonic() - started) * 1000),
        outcome,
    )


def _send(config: LlmConfig, system: str, user: str, options: LlmOptions | None = None) -> LlmReply:
    started = time.monotonic()
    if config.protocol != "ollama" or _keep_alive_value(config.keep_alive) == 0:
        return _exchange(config, system, user, started, options)
    # A keep-loaded request: counted in `_in_flight` from before its probe until it ended, so a release that lands
    # meanwhile is queued and sent once the last such request of the model is done (it would pin the model again).
    key = model_key(config)
    with _reload_lock:
        _in_flight[key] = _in_flight.get(key, 0) + 1
    try:
        _note_pinned(config)
        return _exchange(config, system, user, started, options)
    finally:
        with _reload_lock:
            left = _in_flight.pop(key) - 1
            if left:
                _in_flight[key] = left
            release = not left and key in _release_after_load
            if release:
                _release_after_load.discard(key)
        if release:
            unload(config)


def _exchange(config: LlmConfig, system: str, user: str, started: float, options: LlmOptions | None = None) -> LlmReply:
    headers = _headers(config)
    deadline = time.monotonic() + config.timeout_s  # one deadline for the request and its retries together
    try:
        retries = 0
        key = model_key(config)
        completion_tokens = key in _MAX_COMPLETION_TOKENS
        while True:
            url, body = _request(config, system, user)  # three arguments: the Pro extension wraps this
            body = _with_options(config, body, options, completion_tokens)
            timeout_s = deadline - time.monotonic() if retries else config.timeout_s
            try:
                reply = _post(urllib.request.Request(url, json.dumps(body).encode("utf-8"), headers), timeout_s)
                break
            except urllib.error.HTTPError as exc:
                rejected = _rejected_field(exc, body) if config.protocol == "openai" else None
                if rejected is None or retries >= 2:
                    raise
                # A strict server refuses a field it does not know: ask again without it (or, for the reply cap,
                # under the other name), and remember.
                exc.close()
                if rejected == "chat_template_kwargs":
                    _NO_THINKING_REJECTED.add(config.url.rstrip("/"))
                else:  # the reply cap goes out under the other name; the choice is kept only once a request works
                    completion_tokens = rejected == "max_tokens"
                    _MAX_COMPLETION_TOKENS.discard(key)
                retries += 1
                if deadline - time.monotonic() <= 0:
                    raise TimeoutError(f"no answer within {config.timeout_s:g} s") from exc
        if options is not None and options.max_tokens is not None and completion_tokens:
            _MAX_COMPLETION_TOKENS.add(key)
        if config.protocol == "openai":
            choice = reply["choices"][0]
            text, cut = choice["message"]["content"], choice.get("finish_reason") == "length"
        else:
            text, cut = reply["message"]["content"], reply.get("done_reason") == "length"
    except (
        urllib.error.URLError,
        http.client.HTTPException,
        TimeoutError,
        OSError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        AttributeError,
    ) as exc:
        timed_out = isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)
        _log_request(config, started, "timeout" if timed_out else f"error: {_short_reason(exc)}")
        raise LlmError(f"{type(exc).__name__}: {exc}"[:200], timed_out=timed_out) from exc
    stripped = False
    if config.protocol == "openai" and isinstance(text, str):
        answer = _THINK_RE.sub("", text.strip())  # thinking that came anyway is not part of the answer
        stripped, text = answer != text.strip(), answer
        if cut and text.lstrip().startswith("<think>"):
            # The cap stopped the reply inside its thinking: that is no answer, and `complete` drops the flag.
            _log_request(config, started, "error: the reply ended inside the model's thinking")
            raise LlmError("the reply ended inside the model's thinking")
    if not isinstance(text, str) or not text.strip():
        _log_request(config, started, "error: the model returned no text")
        raise LlmError("the model returned no text")
    outcome = "ok, thinking stripped" if stripped else "ok"
    _log_request(config, started, f"{outcome}, cut off at the reply limit" if cut else outcome)
    return LlmReply(text.strip(), cut)


def clean_reply(reply: str) -> str:
    """Strip a leading thinking block and a code fence the model wrapped around its answer."""
    reply = _THINK_RE.sub("", reply.strip()).strip()
    m = _FENCE_RE.match(reply)
    return m.group(1).strip() if m else reply


# How long a load or recovery warm-up may take: loading a model into memory can need a minute or more.
RELOAD_DEADLINE_S = 180.0


def warm_up(config: LlmConfig) -> None:
    """Load the model in the background, so the first real request does not wait 10-50 s for
    it - auto cleanup gives up after a few seconds. Never raises; a failure is only logged.

    Ollama gets `reload_in_background`: the long deadline (Ollama aborts a load whose client gave up), one load
    per server and model, and `reload_running()` is true meanwhile, so a dictation does not queue a second load.
    Other protocols load nothing that a short request cannot, so they keep a plain warm-up request."""
    if config.protocol == "ollama":
        reload_in_background(config, reason="warm-up")
        return

    def run() -> None:
        try:
            complete(config, "Reply with OK.", "OK")
            logger.info("Language model %s is loaded", config.model)
        except LlmError as exc:
            logger.info("Language model warm-up at %s failed (%s)", config.url, exc)

    threading.Thread(target=run, daemon=True, name="llm-warm-up").start()


_RELOAD_POLL_S = 0.25
_reload_lock = threading.Lock()
_reloading: set[tuple[str, str]] = set()  # (url, model) with a reload in flight
# Keep-loaded requests in flight per (url, model): a load, a warm-up or a live request. Each pins its model when it
# ends, so a release while one runs is queued in `_release_after_load` and sent again once the last has ended.
_in_flight: dict[tuple[str, str], int] = {}
# Models released while a keep-loaded request of theirs was still in flight. A model that comes back into use
# before then (`keep_in_use`, a new warm-up) is taken out again, so its release is not sent after all.
_release_after_load: set[tuple[str, str]] = set()
# Every (url, model) this app sent a keep-loaded request to (keep_alive other than 0), noted before the first
# one goes out so that a load still in flight is covered too. The value says who loaded it: True when it was not
# loaded yet (the app's own), False when it already was (the user's session, e.g. `ollama run`).
_pinned: dict[tuple[str, str], bool] = {}
_UNLOAD_TIMEOUT_S = 3.0
# What Ollama itself uses; a model the user had loaded goes back to expiring like that, instead of being unloaded.
_OLLAMA_DEFAULT_KEEP_ALIVE = "5m"


def _note_pinned(config: LlmConfig) -> None:
    key = model_key(config)
    with _reload_lock:
        if key in _pinned:
            return
    ours = loaded_model(config, config.model) is None  # one short probe, the first time only
    with _reload_lock:
        _pinned.setdefault(key, ours)


def model_key(config: LlmConfig | LlmFastModel) -> tuple[str, str]:
    """What tells two models apart: server address and model name. The one rule for "the same model" (pinning,
    reloads, `active_models`, the dashboard's switch)."""
    return config.url.rstrip("/"), config.model


def keep_in_use(config: LlmConfig) -> None:
    """The model is in use (again): a release queued for after its load (`unload` while a request was in flight) is
    dropped, so switching away and back while it loads does not unload the model in use."""
    with _reload_lock:
        _release_after_load.discard(model_key(config))


def reload_running(config: LlmConfig) -> bool:
    """Whether a reload of this server's model is in flight (a request now would only queue behind it)."""
    with _reload_lock:
        return model_key(config) in _reloading


def wait_for_reload(config: LlmConfig, timeout_s: float = RELOAD_DEADLINE_S) -> bool:
    """Block until no reload of this server's model is in flight; False when *timeout_s* ran out first."""
    deadline = time.monotonic() + timeout_s
    while reload_running(config):
        if time.monotonic() >= deadline:
            return False
        time.sleep(_RELOAD_POLL_S)
    return True


def reload_in_background(config: LlmConfig, deadline_s: float = RELOAD_DEADLINE_S, reason: str = "timeout") -> bool:
    """Load the model after a request timed out (or at start), with a long deadline; True if a load was started.

    Ollama aborts a half-loaded model when the client closes the connection, so short requests
    (auto cleanup gives up after a few seconds) can never load it. This keeps one connection open
    until the model answers. Only Ollama does this, so other protocols start nothing. At most one
    reload runs per server and model; a second call starts none. The deadline is never shorter than
    the configured `timeout_s`. Never raises; the outcome is only logged.
    """
    key = model_key(config)
    if config.protocol != "ollama":
        return False
    with _reload_lock:
        _release_after_load.discard(key)  # asked to load it: it is in use, whatever was queued for it
        if key in _reloading:
            return False
        _reloading.add(key)
    request_config = dataclasses.replace(config, timeout_s=max(config.timeout_s, deadline_s))

    def run() -> None:
        try:
            with background():  # nobody waits for this answer: live requests go first
                complete(request_config, "Reply with OK.", "OK")
            logger.info("Language model %s loaded (%s)", config.model, reason)
        except LlmError as exc:
            logger.info("Language model reload at %s failed (%s)", config.url, exc)
        finally:
            with _reload_lock:
                _reloading.discard(key)

    threading.Thread(target=run, daemon=True, name="llm-reload").start()
    return True


def unload(config: LlmConfig) -> bool:
    """Give back the memory of a model this app pinned with a never-expire request (`_pinned`); True if the request
    went out. A model the app loaded itself is unloaded (`keep_alive: 0`); one the user already had loaded goes back
    to Ollama's own expiry. Only the Ollama protocol is asked. Blocking, at most `_UNLOAD_TIMEOUT_S`; never raises,
    the outcome is only logged. The model stays noted until the server took the request, so a later call can retry.
    A keep-loaded request of the model still in flight (`_in_flight`, its probe included) would pin it again when it
    ends, so the release is queued and sent once more then, unless the model came back into use (`keep_in_use`)."""
    key = model_key(config)
    with _reload_lock:
        ours = _pinned.get(key)
        if config.protocol == "ollama" and _in_flight.get(key):
            _release_after_load.add(key)
    if config.protocol != "ollama" or ours is None:
        return False
    body = {"model": config.model, "keep_alive": 0 if ours else _OLLAMA_DEFAULT_KEEP_ALIVE}
    request = urllib.request.Request(
        f"{key[0]}/api/chat", json.dumps(body).encode("utf-8"), _headers(config), method="POST"
    )
    try:
        _post(request, _UNLOAD_TIMEOUT_S)
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as exc:
        logger.info("Language model %s could not be released (%s)", config.model, exc)
        return False
    with _reload_lock:
        if key not in _release_after_load:  # else still noted, for the release once the load has ended
            _pinned.pop(key, None)
    logger.info("Language model %s %s", config.model, "unloaded" if ours else "back to the server's own expiry")
    return True


def _api_key_for(config: LlmConfig, url: str) -> str:
    """The API key the config holds for the server at *url*: of the main model, the fast model (in use or not), or
    a saved server."""
    for owner in (config, config.fast, *config.servers):
        if owner.url and owner.url.rstrip("/") == url:
            return owner.api_key
    return ""


def unload_all(config: LlmConfig) -> None:
    """`unload` for every model this app pinned, whatever servers and models `[llm]` points at now (quit)."""
    with _reload_lock:
        keys = list(_pinned)
    for url, model in keys:
        unload(
            dataclasses.replace(
                config, url=url, model=model, protocol="ollama", api_key=_api_key_for(config, url), per_task=False
            )
        )


# The expiry is renewed after this share of the keep_alive has passed (60m: every 50 minutes).
_RENEW_SHARE = 5 / 6
_MIN_RENEW_INTERVAL_S = 30.0
_renew_stop = threading.Event()
_renew_thread: threading.Thread | None = None


def _renew_interval(config: LlmConfig) -> float | None:
    seconds = _keep_alive_seconds(config.keep_alive)
    return None if seconds is None else max(seconds * _RENEW_SHARE, _MIN_RENEW_INTERVAL_S)


def renew_once(config: LlmConfig) -> int:
    """Restart the keep_alive clock of every model in use (`active_models`) that this app pinned and Ollama still
    holds, with a load-only request (`/api/generate`, no prompt). A model that is not loaded is skipped, never loaded:
    the reload after the next timeout covers that. A model no longer in use is never renewed, so it expires. Skipped
    for a keep_alive that is never or now. Never raises; returns how many were renewed."""
    value = _keep_alive_value(config.keep_alive)
    if _keep_alive_seconds(config.keep_alive) is None:
        return 0
    with _reload_lock:
        pinned = set(_pinned)
    renewed = 0
    for target in active_models(config):
        url, model = model_key(target)
        if target.protocol != "ollama" or (url, model) not in pinned:
            continue
        if loaded_model(target, model) is None:
            logger.info("Language model %s not loaded, renewal skipped", model)
            continue
        request = urllib.request.Request(
            f"{url}/api/generate",
            json.dumps({"model": model, "keep_alive": value}).encode("utf-8"),
            _headers(target),
            method="POST",
        )
        try:
            _post(request, _UNLOAD_TIMEOUT_S * 2)
            renewed += 1
            logger.info("Language model %s kept loaded for %s", model, config.keep_alive)
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as exc:
            logger.debug("Language model %s could not be kept loaded (%s)", model, exc)
    return renewed


def start_renewal(get_config) -> None:
    """Renew the models' expiry in the background while the app runs. *get_config* returns the live `LlmConfig`,
    read at every round, so a changed keep_alive applies without a restart. Idempotent."""
    global _renew_thread
    if _renew_thread is not None and _renew_thread.is_alive():
        return
    _renew_stop.clear()

    def run() -> None:
        while True:
            config = get_config()
            if _renew_stop.wait(_renew_interval(config) or 600.0):  # never/now: look again in ten minutes
                return
            config = get_config()
            if _renew_interval(config) is not None:
                renew_once(config)

    _renew_thread = threading.Thread(target=run, daemon=True, name="llm-renew")
    _renew_thread.start()


def stop_renewal() -> None:
    """Stop the renewal timer (quit); waits briefly for a round in progress."""
    _renew_stop.set()
    thread = _renew_thread
    if thread is not None and thread.is_alive():
        thread.join(2.0)


def reload_unless_loaded(config: LlmConfig) -> bool:
    """`reload_in_background`, but only when Ollama does not hold the model right now (`/api/ps`; a server that
    cannot say counts as not loaded). A request that timed out on a loaded model was only too slow: a reload
    would add a second long request and switch auto cleanup off while it runs. Blocking (one short probe)."""
    if config.protocol == "ollama" and loaded_model(config, config.model) is not None:
        return False
    return reload_in_background(config)


def is_reachable(config: LlmConfig) -> bool:
    """Whether anything answers at the server address (any HTTP status counts), probed briefly."""
    try:
        urllib.request.urlopen(config.url, timeout=_PROBE_TIMEOUT_S).close()
    except urllib.error.HTTPError as exc:
        exc.close()
        return True
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError):
        return False
    return True


# ── Model catalogue and Ollama's model list ───────────────────────────────────────────────────────
# The models the dashboard offers first, with their download size in GB (docs/llm-cpu-test.md).
RECOMMENDED_MODELS: tuple[tuple[str, float], ...] = (
    ("gemma4:e2b", 4.6),
    ("gemma4:e4b", 6.6),
    ("gemma4:12b-it-qat", 7.2),
)
_LIST_TIMEOUT_S = 3.0


def recommended_model(cuda: bool, vram_gb: float | None) -> str:
    """The recommended model for this PC (docs/llm-cpu-test.md): 12 GB VRAM and up -> e4b, else e2b."""
    if cuda and vram_gb is not None and vram_gb >= LLM_E4B_MIN_VRAM_GB - 0.5:
        return "gemma4:e4b"
    return "gemma4:e2b"


def installed_models(config: LlmConfig) -> list[dict] | None:
    """Ollama's installed models as `{"name", "size_gb"}`, or None when they cannot be listed
    (server down, or a protocol without Ollama's `/api/tags`)."""
    if config.protocol != "ollama":
        return None
    listing = server_models(LlmServer(config.url, "ollama", api_key=config.api_key))
    return listing["models"] if listing["reachable"] else None


# ── Custom servers: detection and model lists ─────────────────────────────────────────────────────
def _short_reason(exc: BaseException) -> str:
    """Why a server did not answer, in a few words for the dropdown."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}, check the API key" if exc.code in (401, 403) else f"HTTP {exc.code}"
    reason = getattr(exc, "reason", None)
    inner = reason if isinstance(reason, BaseException) else exc
    if isinstance(inner, TimeoutError):
        return "timed out"
    if isinstance(inner, ConnectionRefusedError):
        return "connection refused"
    if isinstance(inner, (ValueError, KeyError, TypeError)):
        return "not a model server"
    if isinstance(reason, str):
        return reason[:60]
    return type(inner).__name__


def _get_json(url: str, api_key: str, timeout_s: float) -> object:
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout_s) as response:
        return json.load(response)


def server_models(server: LlmServer, timeout_s: float = _LIST_TIMEOUT_S) -> dict:
    """What one server offers: `{"reachable": True, "models": [{"name", "size_gb"}]}`, or
    `{"reachable": False, "models": [], "error": "<short reason>"}`. Never raises.

    Ollama lists its installed models at `/api/tags`, an OpenAI-compatible server at `/models` (`url` up to `/v1`)."""
    base = server.url.rstrip("/")
    try:
        if server.protocol == "ollama":
            payload = _get_json(f"{base}/api/tags", server.api_key, timeout_s)
            models = [
                {"name": str(m["name"]), "size_gb": round(float(m.get("size", 0)) / 1e9, 1)}
                for m in payload["models"]
                if isinstance(m, dict) and m.get("name")
            ]
        else:
            payload = _get_json(f"{base}/models", server.api_key, timeout_s)
            models = [
                {"name": str(m["id"]), "size_gb": 0.0} for m in payload["data"] if isinstance(m, dict) and m.get("id")
            ]
    except (
        urllib.error.URLError,
        http.client.HTTPException,
        TimeoutError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
    ) as exc:
        return {"reachable": False, "models": [], "error": _short_reason(exc)}
    return {"reachable": True, "models": models}


def detect_server(url: str, api_key: str = "", timeout_s: float = _LIST_TIMEOUT_S) -> LlmServer:
    """Find out which API the server at *url* speaks and return it as an `LlmServer` (without a name).

    *url* is what the user typed: `http://host:port`, with or without `/v1`. Ollama's `/api/tags` is asked first
    (for an address without `/v1`), then the OpenAI-compatible `/v1/models`, then `/models`. The `url` of the result
    is what `_request` needs: the Ollama base, or the address up to `/v1`. Raises `LlmError` with a short reason."""
    url = str(url or "").strip()
    if url and "://" not in url:
        url = f"http://{url}"
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise LlmError("enter an address like http://127.0.0.1:8081")
    root = urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))
    if root.endswith("/v1"):
        base = root[: -len("/v1")]
        # Ollama answers /v1/models too, but it is asked at its own API first: it can then switch thinking off
        # and keep the model loaded, which the OpenAI-compatible API cannot.
        candidates = [("ollama", base), ("openai", root)]
    else:
        candidates = [("ollama", root), ("openai", f"{root}/v1"), ("openai", root)]
    probes = [LlmServer(address, protocol, api_key=api_key) for protocol, address in candidates]
    with ThreadPoolExecutor(max_workers=len(probes)) as pool:  # a dead address costs one timeout, not one per candidate
        results = list(pool.map(lambda probe: server_models(probe, timeout_s), probes))
    for probe, result in zip(probes, results, strict=True):
        if result["reachable"]:
            return probe
    reasons = [result["error"] for result in results]
    # Nothing answered at all: say why. Something answered, but with no model list: say that.
    down = [r for r in reasons if r in ("connection refused", "timed out")]
    if len(down) == len(reasons):
        raise LlmError(down[0])
    auth = [r for r in reasons if "API key" in r]
    raise LlmError(auth[0] if auth else "not an Ollama or OpenAI-compatible server")


# Ollama reports some models (gemma4:e2b: 0.22 GB for 4.6 GB on disk) far too small in /api/ps. A reported size
# below this share of the size on disk is not believed.
PLAUSIBLE_SIZE_RATIO = 0.5


def _same_model(wanted: str, reported: object) -> bool:
    """Ollama reports an untagged name as `name:latest`."""
    if not isinstance(reported, str):
        return False
    return wanted == reported or (":" not in wanted and f"{wanted}:latest" == reported)


def loaded_model(config: LlmConfig, name: str, disk_gb: float | None = None) -> dict | None:
    """Where Ollama holds `name` right now (`/api/ps`), or None when it is not loaded or the server cannot say.

    Plausible figures: `{"plausible": True, "vram_gb", "ram_gb"}` (`size_vram` is the VRAM part, the rest is RAM).
    When `size` is under `PLAUSIBLE_SIZE_RATIO` of the size on disk the figures are dropped:
    `{"plausible": False, "on_gpu": bool}` - the caller shows an estimate and at most "GPU"."""
    if config.protocol != "ollama":
        return None
    try:
        running = _get_json(f"{config.url.rstrip('/')}/api/ps", config.api_key, _LIST_TIMEOUT_S)["models"]
        for m in running:
            if isinstance(m, dict) and any(_same_model(name, n) for n in (m.get("name"), m.get("model"))):
                total, vram = float(m.get("size", 0)), float(m.get("size_vram", 0))
                if disk_gb and total / 1e9 < disk_gb * PLAUSIBLE_SIZE_RATIO:
                    return {"plausible": False, "on_gpu": vram > 0}
                return {
                    "plausible": True,
                    "vram_gb": round(vram / 1e9, 1),
                    "ram_gb": round(max(total - vram, 0) / 1e9, 1),
                }
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError, KeyError, TypeError):
        return None
    return None


def listed_name(name: str, installed: list[dict]) -> str | None:
    """The entry of *installed* that is the model *name*: the name itself, or `name:latest` for an untagged one."""
    names = {m["name"] for m in installed}
    if name in names:
        return name
    return f"{name}:latest" if ":" not in name and f"{name}:latest" in names else None


def model_is_installed(name: str, installed: list[dict]) -> bool:
    """Ollama treats `gemma4:e4b` and `gemma4:e4b:latest`-style tags as the same only for `:latest`."""
    return listed_name(name, installed) is not None


def build_model_list(config: LlmConfig, cuda: bool, vram_gb: float | None) -> dict:
    """What the dropdown shows for the server in use: `recommended` (Ollama only: with installed flag, size, and the
    hardware mark), `other` (the models outside the recommended list; always includes the saved value) and `reachable`.
    An OpenAI-compatible server lists its own models; they count as installed, and a saved name the server does not
    list stays `installed: None` because such servers often accept any name."""
    if config.protocol == "ollama":
        installed = installed_models(config)
    else:
        listing = server_models(LlmServer(config.url, config.protocol, api_key=config.api_key))
        installed = listing["models"] if listing["reachable"] else None
    reachable = installed is not None
    best = recommended_model(cuda, vram_gb)
    have = installed or []
    recommended = [
        {
            "name": name,
            "size_gb": size,
            "installed": model_is_installed(name, have),
            "recommended_here": name == best,
        }
        for name, size in (RECOMMENDED_MODELS if config.protocol == "ollama" else ())
    ]
    known = {m["name"] for m in recommended}
    other = [{"name": m["name"], "size_gb": m["size_gb"], "installed": True} for m in have if m["name"] not in known]
    if not model_is_installed(config.model, recommended + other):
        # A saved model that is not in the lists: keep showing it, installed only if the server said so.
        missing = False if reachable and config.protocol == "ollama" else None
        other.insert(0, {"name": config.model, "size_gb": 0.0, "installed": missing})
    return {"reachable": reachable, "recommended": recommended, "other": other, "protocol": config.protocol}


def model_status(config: LlmConfig) -> dict:
    """The status line's data: `state` is `down` (no server), `missing` (server up, model not installed),
    `ok`, or `unknown` (a server without a model list - only reachability is known)."""
    if not is_reachable(config):
        return {"state": "down"}
    installed = installed_models(config)
    if installed is None:
        return {"state": "unknown"}
    return {"state": "ok" if model_is_installed(config.model, installed) else "missing"}


# ── Installing and starting Ollama ────────────────────────────────────────────────────────────────
def ollama_executable() -> Path | None:
    """`ollama.exe` of an installed Ollama: the default install folder (`%LOCALAPPDATA%\\Programs\\Ollama`), else
    whatever is on PATH. None when Ollama is not installed. Looks at the disk only; asks no server."""
    local = os.environ.get("LOCALAPPDATA")
    if local:
        default = Path(local) / "Programs" / "Ollama" / "ollama.exe"
        if default.is_file():
            return default
    found = shutil.which("ollama")
    return Path(found) if found else None


def start_ollama() -> None:
    """Start the installed Ollama the way the Start menu does (its tray app, which runs the server), or
    `ollama serve` when there is no app next to `ollama.exe`. Returns at once; the caller waits for the server.
    Never downloads or pulls anything. Raises `LlmError` when Ollama is not installed or cannot be started."""
    exe = ollama_executable()
    if exe is None:
        raise LlmError("Ollama is not installed")
    tray_app = exe.with_name("ollama app.exe")
    command = [str(tray_app)] if tray_app.is_file() else [str(exe), "serve"]
    flags = sum(
        getattr(subprocess, name, 0) for name in ("DETACHED_PROCESS", "CREATE_NEW_PROCESS_GROUP", "CREATE_NO_WINDOW")
    )
    try:
        subprocess.Popen(  # noqa: S603 - a fixed program found on this PC, no user input in the command
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            close_fds=True,
        )
    except OSError as exc:
        raise LlmError(f"could not start Ollama: {exc}"[:200]) from exc
    logger.info("Started Ollama (%s)", command[0])


# ── Pulling a model ───────────────────────────────────────────────────────────────────────────────
_PULL_CONNECT_TIMEOUT_S = 30.0
# Ollama says nothing while it verifies a downloaded layer's digest, which takes a minute or more for a big model.
# A pull is only given up after this much silence; a cancel closes the connection at once.
_PULL_SILENCE_S = 900.0


def _response_socket(response: object) -> object | None:
    """The socket under an open `urlopen` response, or None when it is not a plain one (a wrapper, a test double)."""
    try:
        return response.fp.raw._sock  # type: ignore[attr-defined]
    except AttributeError:
        return None


def _allow_silence(response: object, seconds: float) -> None:
    """Widen the read timeout of an open response (the connect timeout is short, a silent phase is not)."""
    sock = _response_socket(response)
    try:
        sock.settimeout(seconds)  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        logger.warning("Cannot widen the read timeout of the model download; a long silent phase may end it")


class ModelPull:
    """One `/api/pull` download at a time, run in a thread. `state()` is polled by the dashboard.

    status: idle -> pulling -> done | error | cancelled."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._model = ""
        self._status = "idle"
        self._detail = ""
        self._completed = 0
        self._total = 0
        self._error = ""
        self._cancel = threading.Event()
        self._response = None
        self._socket = None

    def state(self) -> dict:
        with self._lock:
            return {
                "status": self._status,
                "model": self._model,
                "detail": self._detail,
                "completed": self._completed,
                "total": self._total,
                "error": self._error,
            }

    def start(self, config: LlmConfig, model: str) -> bool:
        """False when a pull is already running."""
        with self._lock:
            if self._status == "pulling":
                return False
            self._model, self._status, self._detail, self._error = model, "pulling", "starting", ""
            self._completed = self._total = 0
            self._cancel = threading.Event()
        threading.Thread(target=self._run, args=(config, model, self._cancel), daemon=True, name="llm-pull").start()
        return True

    def cancel(self) -> None:
        with self._lock:
            if self._status != "pulling":
                return
            self._cancel.set()
            response, sock = self._response, self._socket
        if sock is not None:
            try:
                # `close()` alone leaves a read that already waits for bytes waiting (the file object keeps the
                # socket open): shut the connection down so the silent digest phase ends at once too.
                sock.shutdown(socket.SHUT_RDWR)  # type: ignore[attr-defined]
            except (AttributeError, OSError):
                pass
        if response is not None:
            try:
                response.close()
            except Exception:  # noqa: BLE001 - closing only unblocks the reader
                pass

    def _finish(self, status: str, error: str = "") -> None:
        with self._lock:
            self._status, self._error, self._response, self._socket = status, error, None, None

    def _run(self, config: LlmConfig, model: str, cancel: threading.Event) -> None:
        url = f"{config.url.rstrip('/')}/api/pull"
        request = urllib.request.Request(
            url, json.dumps({"model": model, "stream": True}).encode("utf-8"), _headers(config)
        )
        try:
            with urllib.request.urlopen(request, timeout=_PULL_CONNECT_TIMEOUT_S) as response:
                _allow_silence(response, _PULL_SILENCE_S)
                with self._lock:
                    self._response, self._socket = response, _response_socket(response)
                for line in response:
                    if cancel.is_set():
                        break
                    if not line.strip():
                        continue
                    event = json.loads(line)
                    if event.get("error"):
                        self._finish("error", str(event["error"])[:200])
                        return
                    with self._lock:
                        self._detail = str(event.get("status", ""))
                        if event.get("total"):
                            self._completed = int(event.get("completed", 0))
                            self._total = int(event["total"])
                if cancel.is_set():
                    self._finish("cancelled")
                    return
                if self._detail == "success":
                    self._finish("done")
                else:
                    self._finish("error", "the download ended early")
        except Exception as exc:  # noqa: BLE001 - whatever goes wrong, the pull must end, or no later one starts
            if cancel.is_set():
                self._finish("cancelled")
            else:
                logger.warning("Pulling %s failed: %s", model, exc)
                self._finish("error", f"{type(exc).__name__}: {exc}"[:200])


model_pull = ModelPull()
