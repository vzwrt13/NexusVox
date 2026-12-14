"""Dashboard API: the settings page (hotkey, marker keys, language model, feedback, privacy)."""

from __future__ import annotations

import dataclasses
import os
import secrets
import threading
import time
import urllib.parse
import webbrowser
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .. import __version__
from ..config import (
    CLEANUP_LEVELS,
    FEEDBACK_MODES,
    HOTKEY_KEY_VKS,
    HOTKEY_MODES,
    HOTKEY_MODIFIERS,
    LLM_TASKS,
    OLLAMA_URL,
    HotkeyConfig,
    LlmConfig,
    LlmServer,
    MeetingConfig,
    cuda_available,
    gpu_vram_gb,
    is_builtin_ollama,
    llm_runs_fast,
    meeting_hotkey_clash,
    normalize_hotkey_key,
    save_config,
    validate_hotkey,
)
from ..dictation.edit_watch import WATCHED_KEYS
from ..dictation.translator import is_reachable
from ..llm import LlmError, detect_server, ollama_executable, server_models
from ..llm import active_models as llm_active_models
from ..llm import build_model_list as llm_build_model_list
from ..llm import keep_in_use as llm_keep_in_use
from ..llm import listed_name as llm_listed_name
from ..llm import loaded_model as llm_loaded_model
from ..llm import model_key as llm_model_key
from ..llm import model_pull as llm_pull
from ..llm import model_status as llm_model_status
from ..llm import start_ollama as llm_start_ollama
from ..llm import unload as llm_unload
from ..llm import warm_up as llm_warm_up
from ..storage.failed_takes import FOLDER as FAILED_TAKES_FOLDER
from ..system.diagnostics import build_diagnostics
from ..system.feedback_form import build_feedback_url
from ..system.feedback_send import FeedbackError, app_feedback_url, build_report, render_preview, send_report
from ..system.logsetup import log_dir
from ..system.update_check import check_for_update, is_release_url
from .api_base import DashboardState, logger

MAX_SERVER_NAME_CHARS = 60
# How long a saved server's model list is reused: the Models card asks every 5 s, which is too often for a dead server.
SERVER_LIST_TTL_S = 20.0
# How long "Start Ollama" waits for the server to answer, and how often it asks.
OLLAMA_START_WAIT_S = 15.0
OLLAMA_START_POLL_S = 0.5

# How the Models page names each task of `LLM_TASKS`, and the two roles.
LLM_TASK_LABELS = {
    "dictation_cleanup": "Dictation cleanup",
    "polish": "Commands",
    "file_cleanup": "Cleanup of uploaded files",
}
LLM_ROLES = ("main", "fast")

# `[hotkey]` fields that hold a marker key, and how an error message names each.
_MARKER_KEY_FIELDS = {"paste_key": "paste", "polish_key": "text command"}


def _server_label(url: str) -> str:
    """`host:port` of a server address, the name a server gets when the user gave none."""
    return urllib.parse.urlsplit(url).netloc or url


class SettingsMixin(DashboardState):
    """`GET /api/settings` and the switches that write the shared config."""

    def get_settings(self) -> dict:
        return {
            "translate_enabled": self._config.translator.enabled,
            "translator_url": self._config.translator.url,
            "hotkey_mode": self._config.hotkey.mode,
            "hotkey_modifiers": list(self._config.hotkey.modifiers),
            "hotkey_key": self._config.hotkey.key,
            "paste_key": self._config.hotkey.paste_key,
            "polish_key": self._config.hotkey.polish_key,
            "llm_model": self._config.llm.model,
            "hotkey_default": {"modifiers": list(HotkeyConfig().modifiers), "key": HotkeyConfig().key},
            "hotkey_modifier_options": list(HOTKEY_MODIFIERS),
            "hotkey_key_options": list(HOTKEY_KEY_VKS),
            "mic_guard_enabled": self._config.mic_guard.enabled,
            "feedback_mode": self._config.feedback.mode,
            "feedback_modes": list(FEEDBACK_MODES),
            "store_audio": self._config.database.store_audio,
            # The Review tab needs audio to play: it shows while storing is on or some dictation audio is left.
            "review_tab": self._config.database.store_audio or self._has_dictation_audio(),
            "log_full_text": self._config.log_full_text,
            "show_pip": self._config.show_pip,
            "app_version": __version__,
            "setup_done": self._config.setup_done,
            "audio_device": self._config.audio.device,
            "log_dir": str(log_dir()),
            "learn_from_edits": self._config.learn_from_edits.enabled,
            "polish_in_terminals": self._config.polish.in_terminals,
            "cleanup_level": self._config.cleanup.level,
            "cleanup_levels": list(CLEANUP_LEVELS),
            "llm_slow_hint": not llm_runs_fast(),
            "meeting_modifiers": list(self._config.meeting.modifiers),
            "meeting_key": self._config.meeting.key,
            "meeting_hotkey_default": {"modifiers": list(MeetingConfig().modifiers), "key": MeetingConfig().key},
            "meeting_mic_device": self._config.meeting.mic_device,
            "meeting_output_device": self._config.meeting.output_device,
            "meeting_consent_hint": self._config.meeting.consent_hint,
            "meeting_leave_dictation_out": self._config.meeting.leave_dictation_out,
            "meeting_own_voice_label": self._config.meeting.own_voice_label,
            "meeting_live_transcript": self._config.meeting.live_transcript,
            "meeting_store_audio": self._config.meeting.store_audio,
            "feedback_url": build_feedback_url(
                self._config.support.feedback_form_url, device=self._config.inference.device
            ),
            "feedback_app_send": bool(app_feedback_url(self._config.support.feedback_form_url)),
        }

    def get_translator_status(self) -> dict:
        """Whether the external translator server answers - probed live, so the
        dashboard can say when the translate toggle would have no effect."""
        return {
            "url": self._config.translator.url,
            "reachable": is_reachable(self._config.translator),
        }

    def set_hotkey_mode(self, mode: str) -> dict:
        """The listener reads the shared config on every key event, so this is live."""
        if mode not in HOTKEY_MODES:
            return {"error": f"Unsupported hotkey mode: {mode}", **self.get_settings()}
        self._config.hotkey.mode = mode
        save_config(self._config)
        return self.get_settings()

    def set_hotkey(self, modifiers: list, key: str) -> dict:
        """Change the key binding. Live as well: the listener re-reads it on the next key event."""
        modifiers = [str(m).lower() for m in modifiers]
        key = str(key or "")
        error = validate_hotkey(modifiers, key)
        if error is None and meeting_hotkey_clash(
            self._config.meeting.modifiers,
            self._config.meeting.key,
            HotkeyConfig(modifiers=modifiers, key=normalize_hotkey_key(key) or ""),
        ):
            error = "The meeting hotkey would also start dictation with that; change the meeting hotkey first"
        if error is None and key:
            error = self._marker_clash(normalize_hotkey_key(key) or "")
        if error is not None:
            return {"error": error, **self.get_settings()}
        # Keep the canonical order so the config file and the hint read the same everywhere.
        self._config.hotkey.modifiers = [m for m in HOTKEY_MODIFIERS if m in modifiers]
        self._config.hotkey.key = normalize_hotkey_key(key) or ""
        save_config(self._config)
        return self.get_settings()

    def _marker_clash(self, name: str, field: str = "") -> str | None:
        """Why `name` cannot be taken: the listener would silently ignore or misread it, because the os-control
        command key wins a clash and the binding's own key is never a marker. `field` is the marker being set.
        """
        if name and self._config.os_control.enabled and name == self._config.os_control.command_key:
            return f"{name} is the voice command key"
        for other, label in _MARKER_KEY_FIELDS.items():
            if name and other != field and name == getattr(self._config.hotkey, other):
                return f"{name} is already the {label} key"
        return None

    def _set_marker_key(self, field: str, key: str) -> dict:
        """Set one of `_MARKER_KEY_FIELDS`. Live: the listener reads the config on every key event."""
        name = normalize_hotkey_key(str(key or ""))
        if name is None:
            return {"error": f"Unknown key: {key}", **self.get_settings()}
        hotkey = self._config.hotkey
        if name and name == hotkey.key:
            return {"error": f"{name} already completes the hotkey", **self.get_settings()}
        clash = self._marker_clash(name, field)
        if clash:
            return {"error": clash, **self.get_settings()}
        setattr(hotkey, field, name)
        save_config(self._config)
        return self.get_settings()

    def set_paste_key(self, key: str) -> dict:
        return self._set_marker_key("paste_key", key)

    def set_polish_key(self, key: str) -> dict:
        return self._set_marker_key("polish_key", key)

    @staticmethod
    def _unload_in_background(llm: LlmConfig) -> None:
        """A model is no longer in use: release it (it has nothing to do any more)."""
        threading.Thread(target=llm_unload, args=(dataclasses.replace(llm),), daemon=True, name="llm-unload").start()

    def _change_llm(self, change: Callable[[LlmConfig], None], picked: str | None = None) -> None:
        """Apply *change* to `[llm]` and save it. A model in use before and not after is released, whatever server or
        protocol replaces it; a model in use after keeps its load (a release still queued for it is dropped). With
        cleanup on, a model in use only now is warmed up (cleanup's short timeout would skip dictations while it
        loads), and so is the model the user just *picked* for that role (`"main"` or `"fast"`), even the same one
        again: picking it is how a model that the server dropped (e.g. after a restart) is loaded again. Any other
        model in use on both sides is left alone, e.g. the main model that a switched fast model leaves as it is."""
        llm = self._config.llm
        before = {llm_model_key(m): dataclasses.replace(m) for m in llm_active_models(llm)}
        change(llm)
        after = llm_active_models(llm)
        kept = {llm_model_key(m) for m in after}
        for key, old in before.items():
            if key not in kept:
                self._unload_in_background(old)
        for model in after:
            llm_keep_in_use(model)
        save_config(self._config)
        if self._config.cleanup.level == "off":
            return
        repick = {"main": llm_model_key(llm), "fast": llm_model_key(llm.fast)}.get(picked or "")
        for model in after:
            key = llm_model_key(model)
            if key not in before or key == repick:
                llm_warm_up(model)

    def set_llm_model(self, model: str) -> dict:
        """The model name polish asks the [llm] server for (e.g. "qwen3.5:9b"). Read per request, so live."""
        model = str(model or "").strip()
        if not model:
            return {"error": "A model name is required", **self.get_settings()}
        self._change_llm(lambda llm: setattr(llm, "model", model), picked="main")
        return self.get_settings()

    def set_llm_per_task(self, enabled: bool) -> dict:
        """The Advanced switch "Use different models per task". Off: the main model does everything, as before."""
        self._change_llm(lambda llm: setattr(llm, "per_task", bool(enabled)))
        return self.get_llm_models()

    def set_llm_task_role(self, task: object, role: object) -> dict:
        """Move one of `LLM_TASKS` to the fast or the main model. Read per request, so live."""
        if task not in LLM_TASKS:
            return {"error": f"Unknown task: {task}"}
        if role not in LLM_ROLES:
            return {"error": f"Unknown role: {role}"}

        def change(llm: LlmConfig) -> None:
            fast = set(llm.fast_tasks) - {task} | ({task} if role == "fast" else set())
            llm.fast_tasks = [t for t in LLM_TASKS if t in fast]

        self._change_llm(change)
        return self.get_llm_models()

    def _llm_roles(self) -> dict:
        """The Advanced section's data: whether per-task models are on, the fast model and where each task goes."""
        llm = self._config.llm
        fast = llm.fast
        return {
            "enabled": llm.per_task,
            "main_server": self._llm_server_name(llm.url, llm.protocol),
            "fast": {
                "url": fast.url,
                "protocol": fast.protocol,
                "model": fast.model,
                "server": self._llm_server_name(fast.url, fast.protocol),
            }
            if fast.url and fast.model
            else None,
            "tasks": [
                {"id": task, "label": LLM_TASK_LABELS[task], "role": "fast" if task in llm.fast_tasks else "main"}
                for task in LLM_TASKS
            ],
        }

    def _llm_server_name(self, url: str, protocol: str) -> str:
        """The one rule for what a server is called on the page: "Ollama" for the built-in one, a saved server's
        name, else its `host:port`."""
        if is_builtin_ollama(url, protocol):
            return "Ollama"
        saved = next((s for s in self._config.llm.servers if s.url == url.rstrip("/")), None)
        return saved.name if saved is not None and saved.name else _server_label(url)

    def get_llm_status(self) -> dict:
        """Whether the [llm] server answers and has the configured model - probed live, like the translator."""
        status = llm_model_status(self._config.llm)
        return {
            "url": self._config.llm.url,
            "protocol": self._config.llm.protocol,
            "model": self._config.llm.model,
            "reachable": status["state"] != "down",
            "model_installed": {"ok": True, "missing": False}.get(status["state"]),
        }

    def get_llm_models(self) -> dict:
        """The dropdown's content: recommended models, other installed ones, the saved value, the built-in Ollama
        entry and the saved custom servers."""
        cuda = cuda_available()
        with ThreadPoolExecutor(max_workers=1) as pool:
            others = pool.submit(self._llm_server_lists)  # while the server in use is asked
            models = llm_build_model_list(self._config.llm, cuda, gpu_vram_gb() if cuda else None)
            ollama, servers = others.result()
        known = [*models["recommended"], *models["other"]]
        # The saved "llama3" is listed as "llama3:latest": the dropdown's option, and so `selected`, carries that name.
        selected = llm_listed_name(self._config.llm.model, known) or self._config.llm.model
        for entry in (ollama, *servers):
            if entry["active"]:  # already asked above: not again
                entry.update(reachable=models["reachable"], models=[m for m in known if m["installed"]])
                if not models["reachable"]:
                    entry["error"] = "no answer"
        # running; installed but not running; or not installed (the page then offers to install it)
        ollama["state"] = "running" if ollama["reachable"] else "stopped" if ollama_executable() else "not_installed"
        disk_gb = next((m["size_gb"] for m in known if m["name"] == selected), None)
        return {
            **models,
            "ollama": ollama,
            "servers": servers,
            "url": self._config.llm.url,
            "roles": self._llm_roles(),
            "selected": selected,
            "device": "gpu" if cuda else "cpu",
            "loaded": llm_loaded_model(self._config.llm, selected, disk_gb) if models["reachable"] else None,
            "slow_hint": not llm_runs_fast(),
        }

    def _server_listing(self, server: LlmServer) -> dict:
        """`server_models(server)`, reused for `SERVER_LIST_TTL_S`."""
        key = (server.url, server.protocol, server.api_key)
        held = self._llm_server_cache.get(key)
        if held is not None and time.monotonic() - held[0] < SERVER_LIST_TTL_S:
            return held[1]
        listing = server_models(server)
        self._llm_server_cache[key] = (time.monotonic(), listing)
        return listing

    def _llm_server_lists(self) -> tuple[dict, list[dict]]:
        """The built-in Ollama entry and every saved custom server with its models, asked at the same time so a dead
        one costs one timeout, not one each. `active` marks the one `[llm]` points at; its models are filled in by
        the caller from the main list, so it is not asked twice. Ollama is `installed: False` when it does not answer
        (the page says "not installed yet", not "broken"); only a custom server is in error then."""
        llm = self._config.llm
        active_url = llm.url.rstrip("/")
        ollama_active = is_builtin_ollama(llm.url, llm.protocol)
        builtin = LlmServer(OLLAMA_URL, "ollama", "Ollama")
        todo = [s for s in llm.servers if s.url != active_url]
        asked = ([] if ollama_active else [builtin]) + todo
        with ThreadPoolExecutor(max_workers=min(max(len(asked), 1), 8)) as pool:
            listings = dict(zip((s.url for s in asked), pool.map(self._server_listing, asked), strict=True))
        empty = {"reachable": False, "models": []}
        ollama = {
            "name": "Ollama",
            "url": OLLAMA_URL,
            "protocol": "ollama",
            "active": ollama_active,
            **listings.get(OLLAMA_URL, empty),
        }
        ollama.pop("error", None)  # not a fault: no answer there means it is not installed (yet)
        servers = [
            {
                "name": self._llm_server_name(server.url, server.protocol),
                "url": server.url,
                "protocol": server.protocol,
                "active": server.url == active_url,
                **listings.get(server.url, empty),
            }
            for server in llm.servers
        ]
        return ollama, servers

    def start_ollama(self) -> dict:
        """Start the installed Ollama and wait up to `OLLAMA_START_WAIT_S` for its server to answer, so the page can
        reload the model list. `running: False` with a `hint` when it did not answer in time. Downloads nothing."""
        builtin = LlmServer(OLLAMA_URL, "ollama", "Ollama")
        if server_models(builtin)["reachable"]:
            return {"ok": True, "running": True}
        try:
            llm_start_ollama()
        except LlmError as exc:
            return {"error": str(exc).capitalize()}
        deadline = time.monotonic() + OLLAMA_START_WAIT_S
        while True:
            if server_models(builtin, 1.0)["reachable"]:
                self._llm_server_cache.clear()
                return {"ok": True, "running": True}
            if time.monotonic() >= deadline:
                break
            time.sleep(OLLAMA_START_POLL_S)
        self._llm_server_cache.clear()
        return {
            "ok": True,
            "running": False,
            "hint": "Ollama was started but does not answer yet. Wait a moment and check again, "
            "or open it from the Start menu.",
        }

    def add_llm_server(self, url: object, api_key: object = "", name: object = "") -> dict:
        """Save a custom server: find out which API it speaks (Ollama, or OpenAI-compatible with or without `/v1`)
        and keep it in the config. An error says why it could not be added."""
        key = str(api_key or "").strip()
        try:
            server = detect_server(str(url or ""), key)
        except LlmError as exc:
            return {"error": f"No model server found there: {exc}"}
        if is_builtin_ollama(server.url, server.protocol):
            return {"error": "Ollama on this PC is built in: pick its models in the language model list"}
        if any(server.url == saved.url for saved in self._config.llm.servers):
            return {"error": "That server is already saved"}
        server.name = str(name or "").strip()[:MAX_SERVER_NAME_CHARS] or _server_label(server.url)
        self._config.llm.servers.append(server)
        self._llm_server_cache.clear()
        save_config(self._config)
        return {"ok": True, "server": {"name": server.name, "url": server.url, "protocol": server.protocol}}

    def remove_llm_server(self, url: object) -> dict:
        """Forget a saved server. The server in `[llm]` keeps working, whether it was saved or not."""
        url = str(url or "").strip().rstrip("/")
        kept = [s for s in self._config.llm.servers if s.url != url]
        if len(kept) == len(self._config.llm.servers):
            return {"error": "That server is not saved"}
        self._config.llm.servers = kept
        self._llm_server_cache.clear()
        save_config(self._config)
        return {"ok": True}

    def select_llm_server_model(self, url: object, model: object, role: object = "main") -> dict:
        """Use *model* of the built-in Ollama or a saved server at *url* for *role*: the main model (`[llm]`) or the
        fast one (`[llm.fast]`) takes its url, protocol and API key. The fast model may also come from the server of
        the main model or of the fast model itself, saved or not. Read per request, so live. The server used until now
        is not saved anywhere: Ollama has its own entry."""
        url = str(url or "").strip().rstrip("/")
        model = str(model or "").strip()
        llm = self._config.llm
        if role not in LLM_ROLES:
            return {"error": f"Unknown role: {role}", **self.get_settings()}
        if is_builtin_ollama(url, "ollama"):
            server = LlmServer(OLLAMA_URL, "ollama", "Ollama")
        elif role == "fast" and url and url in (llm.url.rstrip("/"), llm.fast.url.rstrip("/")):
            owner = llm if url == llm.url.rstrip("/") else llm.fast
            server = LlmServer(url, owner.protocol, api_key=owner.api_key)
        else:
            server = next((s for s in llm.servers if s.url == url), None)
        if server is None:
            return {"error": "That server is not saved", **self.get_settings()}
        if not model:
            return {"error": "A model name is required", **self.get_settings()}

        def change(llm: LlmConfig) -> None:
            target = llm.fast if role == "fast" else llm
            target.url, target.protocol, target.api_key, target.model = (
                server.url,
                server.protocol,
                server.api_key,
                model,
            )

        self._change_llm(change, picked=str(role))
        self._llm_server_cache.clear()
        return self.get_settings()

    def start_llm_pull(self, model: str) -> dict:
        """Download a model through Ollama. Only ever called after the user confirmed it in the dashboard."""
        model = str(model or "").strip()
        if not model:
            return {"error": "A model name is required"}
        if self._config.llm.protocol != "ollama":
            return {"error": "Downloading models needs an Ollama server"}
        if not llm_pull.start(self._config.llm, model):
            return {"error": "A download is already running", **llm_pull.state()}
        return llm_pull.state()

    def get_llm_pull(self) -> dict:
        return llm_pull.state()

    def cancel_llm_pull(self) -> dict:
        llm_pull.cancel()
        return llm_pull.state()

    def set_mic_guard_enabled(self, enabled: bool) -> dict:
        """Checked by the app on every hold, so this is live."""
        self._config.mic_guard.enabled = enabled
        save_config(self._config)
        return self.get_settings()

    def set_feedback_mode(self, mode: str) -> dict:
        """Read by the app on every cue, so this is live."""
        if mode not in FEEDBACK_MODES:
            return {"error": f"Unsupported feedback mode: {mode}", **self.get_settings()}
        self._config.feedback.mode = mode
        save_config(self._config)
        if self._on_feedback_mode:
            self._on_feedback_mode(mode)  # builds the overlay window now, not in the middle of a dictation
        return self.get_settings()

    def set_cleanup_level(self, level: str) -> dict:
        """Read by the pipeline on every dictation, so this is live."""
        if level not in CLEANUP_LEVELS:
            return {"error": f"Unsupported cleanup level: {level}", **self.get_settings()}
        self._config.cleanup.level = level
        save_config(self._config)
        if level != "off":  # the first cleaned dictation should not wait for its model, the fast one included
            for model in llm_active_models(self._config.llm):
                llm_warm_up(model)
        return self.get_settings()

    def set_polish_in_terminals(self, enabled: bool) -> dict:
        """Read by the app on every polish, so this is live."""
        self._config.polish.in_terminals = enabled
        save_config(self._config)
        return self.get_settings()

    def set_learn_from_edits(self, enabled: bool) -> dict:
        """Checked by the app after every paste, so this is live."""
        self._config.learn_from_edits.enabled = enabled
        save_config(self._config)
        return self.get_settings()

    def get_learn_status(self) -> dict:
        """How the pastes since start ended for learning from edits (`EditWatcher.status`)."""
        if self._get_learn_status is None:
            return {"counts": {}, "watched": list(WATCHED_KEYS), "last": None}
        return self._get_learn_status()

    def set_log_full_text(self, enabled: bool) -> dict:
        """The file log's filter reads the config on every record, so this is live."""
        self._config.log_full_text = enabled
        save_config(self._config)
        return self.get_settings()

    def set_show_pip(self, enabled: bool) -> dict:
        """The dashboard reads it on page load and on every change, so this is live."""
        previous = self._config.show_pip
        self._config.show_pip = enabled
        try:
            save_config(self._config)
        except Exception:
            self._config.show_pip = previous  # the page rolls its switch back, so the running config must agree
            raise
        return self.get_settings()

    def preview_feedback(self, kind: object, message: object, include_log: bool) -> dict:
        """What a report would send, as text; sends nothing. The reply carries a token for exactly this report."""
        try:
            url, report = self._feedback_report(kind, message, include_log)
        except FeedbackError as exc:
            return exc.as_dict()
        token = secrets.token_hex(8)
        self._feedback_preview = (token, (kind, message, include_log), url, report)
        return {"ok": True, "preview": render_preview(url, report), "token": token, "log_included": "log" in report}

    def send_feedback(self, kind: object, message: object, include_log: bool, token: object = None) -> dict:
        """Posts the report to the Worker. Only the Send click calls this; nothing is sent at any other time.

        With the token of a preview the user saw, that very report goes out, not a new one built from a log that
        has grown since. A token that no longer matches the inputs sends nothing (`stale`)."""
        try:
            if token is None:
                url, report = self._feedback_report(kind, message, include_log)
            else:
                held = self._feedback_preview
                if held is None or held[0] != token or held[1] != (kind, message, include_log):
                    raise FeedbackError("stale", "The report changed since the preview. Check it and click Send again.")
                _, _, url, report = held
            send_report(url, report)
        except FeedbackError as exc:
            return exc.as_dict()
        self._feedback_preview = None
        return {"ok": True, "log_included": "log" in report}

    def _feedback_report(self, kind: object, message: object, include_log: bool) -> tuple[str, dict[str, str]]:
        url = app_feedback_url(self._config.support.feedback_form_url)
        if not url:
            raise FeedbackError("disabled", "Sending from the app is not available here. Use the web form.")
        return url, build_report(kind, message, include_log, device=self._config.inference.device)

    def update_check(self) -> dict:
        """Asks GitHub for the newest release; only the *Check for updates* click calls this."""
        try:
            result = check_for_update()
        except Exception:  # the page shows a plain line instead of Flask's error page
            logger.exception("Update check failed")
            return {"error": "unreadable", "message": "The check failed. Try again later."}
        if "error" not in result:
            # The installer is downloaded only from what this check found, never from a URL the page sends.
            result["can_install"] = self._updates.offer(result)
        return result

    def install_update(self) -> dict:
        """*Install update*: download, verify and run the installer the last check found, then quit."""
        return self._updates.start()

    def cancel_update(self) -> dict:
        return self._updates.cancel()

    def update_status(self) -> dict:
        return self._updates.status()

    def open_release_page(self, url: object) -> dict:
        """Opens a releases page of this project in the default browser; any other URL is refused."""
        if not is_release_url(url):
            return {"error": "That is not a release page of this project."}
        try:
            opened = webbrowser.open(url)
        except Exception as exc:  # the browser launcher can fail in odd ways; the page shows a plain line
            logger.error("Could not open the release page %s: %s", url, exc)
            return {"error": "Could not open the browser."}
        return {"ok": True} if opened else {"error": "Could not open the browser."}

    def open_log_folder(self) -> dict:
        """Opens the log folder in Explorer, creating it first when nothing has been logged yet."""
        folder = log_dir()
        startfile = getattr(os, "startfile", None)  # Windows only; missing on a development machine elsewhere
        if startfile is None:
            return {"error": f"Opening a folder is only supported on Windows; the log folder is {folder}"}
        try:
            folder.mkdir(parents=True, exist_ok=True)
            startfile(folder)
        except OSError as exc:
            logger.error("Could not open the log folder %s: %s", folder, exc)
            return {"error": f"Could not open {folder}: {exc}"}
        return {"ok": True, "path": str(folder)}

    def diagnostics(self) -> dict:
        """The text of *Copy diagnostics*; the page copies it, nothing leaves the PC."""
        try:
            text = build_diagnostics(self._config, model_status=self.get_model_status(), device=self.get_device())
        except Exception:  # the page shows a plain line instead of Flask's error page
            logger.exception("Could not build the diagnostics")
            return {"error": "The diagnostics could not be collected."}
        return {"text": text}

    def set_store_audio(self, enabled: bool) -> dict:
        """Checked by the app on every recording, so this is live."""
        previous = self._config.database.store_audio
        self._config.database.store_audio = enabled
        try:
            save_config(self._config)
        except Exception:
            self._config.database.store_audio = previous  # dictations read the live value: the switch must match it
            raise
        return self.get_settings()

    def _has_dictation_audio(self) -> bool:
        try:
            return self._db is not None and self._db.has_dictation_audio()
        except Exception:  # a database that cannot be read must not take the whole settings page down
            logger.exception("Could not check for stored dictation audio")
            return True  # keep the tab: hiding it would hide audio that may be there

    def _audio_roots(self) -> list[Path]:
        """The folders a dictation's audio file may be deleted from: the database folder and the audio folder.

        The audio folder is its own root because `audio_dir` can be absolute or a junction to another drive, which
        puts the files outside the database folder.
        """
        root = self._db_dir()
        return [root, (root / self._config.database.audio_dir).resolve()]

    def _audio_folder_unreachable(self) -> bool:
        """The audio folder is not there and neither is the folder it sits in: a drive or share that is not
        connected. Its files are then out of reach, not gone, so nothing may be counted as gone or cleared."""
        folder = self._audio_roots()[1]
        try:
            return not folder.is_dir() and not folder.parent.is_dir()
        except OSError:
            return True

    def _dictation_audio(self) -> list[tuple[int, Path, bool]]:
        """``(id, resolved path, may be deleted)`` for every dictation that names an audio file."""
        if self._db is None:
            return []
        roots = self._audio_roots()
        kept_takes = roots[1] / FAILED_TAKES_FOLDER  # the safety net's recordings are not dictation audio
        found = []
        for tid, relative in self._db.dictation_audio_paths():
            path = (roots[0] / relative).resolve()
            allowed = any(path.is_relative_to(root) for root in roots) and not path.is_relative_to(kept_takes)
            found.append((tid, path, allowed))
        return found

    def get_stored_audio(self) -> dict:
        """The dictation audio files that exist (`files`, `bytes`) and the dictations that name a file that is gone
        (`missing`); a deletion clears those names too. `unreachable`: the audio folder is out of reach, so none of
        this is known (and a deletion is refused)."""
        if self._audio_folder_unreachable():
            return {"files": 0, "bytes": 0, "missing": 0, "unreachable": True}
        files = size = missing = 0
        for _, path, allowed in self._dictation_audio():
            try:
                file_size = path.stat().st_size
            except OSError:
                missing += 1
                continue
            if allowed:
                files += 1
                size += file_size
        return {"files": files, "bytes": size, "missing": missing}

    def delete_stored_audio(self) -> dict:
        """Delete the audio of every dictation. Texts, history, meetings, uploads and corrections stay.

        Only files that a dictation row names, inside the database or audio folder, are removed (never the kept
        recordings of a failed take). A row whose file is gone, or was deleted here, stops pointing to it; one whose
        file could not be deleted keeps its path, so nothing points to a missing file and no file is left unnamed.
        """
        if self._db is None:
            return {"ok": False, "error": "DB not available"}
        if self._audio_folder_unreachable() and self._db.has_dictation_audio():
            return {
                "ok": False,
                "error": "The audio folder cannot be reached (is its drive connected?). Nothing was deleted.",
            }
        cleared: list[int] = []
        files = size = failed = 0
        for tid, path, allowed in self._dictation_audio():
            if not allowed:
                if not path.exists():
                    cleared.append(tid)  # nothing to delete: only the name of a file that is gone goes
                    continue
                logger.warning("Left a stored audio path outside the data folders alone (row %d)", tid)
                failed += 1
                continue
            try:
                try:
                    file_size = path.stat().st_size
                except FileNotFoundError:
                    file_size = None
                if file_size is not None:
                    path.unlink()
                    files += 1
                    size += file_size
                cleared.append(tid)
            except OSError:
                logger.exception("Could not delete the stored audio of dictation %d", tid)
                failed += 1
        self._db.clear_audio_paths(cleared)
        return {"ok": failed == 0, "deleted": files, "bytes": size, "failed": failed, **self.get_stored_audio()}

    def set_translate_enabled(self, enabled: bool) -> dict:
        self._config.translator.enabled = enabled
        save_config(self._config)
        return self.get_settings()
