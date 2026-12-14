/* NexusVox Dashboard — Settings tab: hotkeys, toggles, device, OS and voice commands, submenu and search */

// ── Settings ─────────────────────────────────────────────────────────
const translateToggle = document.getElementById("translate-toggle");
const hotkeyModeSelect = document.getElementById("hotkey-mode-select");
const micGuardToggle = document.getElementById("mic-guard-toggle");
const storeAudioToggle = document.getElementById("store-audio-toggle");
const reviewTabButton = document.getElementById("review-tab-button");
const storedAudioSummary = document.getElementById("stored-audio-summary");
const storedAudioResult = document.getElementById("stored-audio-result");
const storedAudioActions = document.getElementById("stored-audio-actions");
const storedAudioDelete = document.getElementById("stored-audio-delete");
const logFullTextToggle = document.getElementById("log-full-text-toggle");
const showPipToggle = document.getElementById("show-pip-toggle");
const openLogFolderButton = document.getElementById("open-log-folder");
const logOpenError = document.getElementById("log-open-error");
const logDirLabel = document.getElementById("log-dir");
const feedbackTabButton = document.getElementById("feedback-tab-button");
const feedbackPanel = document.getElementById("tab-feedback");
let feedbackUrl = "";
const learnFromEditsToggle = document.getElementById("learn-from-edits-toggle");
const hotkeyModeHint = document.getElementById("hotkey-mode-hint");
const hotkeyMods = Array.from(document.querySelectorAll("#hotkey-mods input"));
const hotkeyKeySelect = document.getElementById("hotkey-key-select");
const pasteKeySelect = document.getElementById("paste-key-select");
const polishKeySelect = document.getElementById("polish-key-select");
const polishTerminalsToggle = document.getElementById("polish-terminals-toggle");
const llmModelSelect = document.getElementById("llm-model-select");
const meetingOwnLabelInput = document.getElementById("meeting-own-label-input");
let meetingOwnLabelSaved = "";
const feedbackModeSelect = document.getElementById("feedback-mode-select");
const cleanupLevelSelect = document.getElementById("cleanup-level-select");
const llmStatus = document.getElementById("llm-status");
const cleanupLlmHint = document.getElementById("cleanup-llm-hint");
const uploadLlmHint = document.getElementById("upload-llm-hint");

const hotkeyRecordBtn = document.getElementById("hotkey-record-btn");
const hotkeyStatus = document.getElementById("hotkey-status");
const hotkeyAltHint = document.getElementById("hotkey-alt-hint");
const hotkeyResetBtn = document.getElementById("hotkey-reset-btn");
const hotkeyKeycaps = document.getElementById("hotkey-keycaps");
const hotkeyBadge = document.getElementById("hotkey-badge");
const hotkeyDefaultName = document.getElementById("hotkey-default-name");
let hotkeyDefault = { modifiers: ["ctrl", "win"], key: "" };

function describeHotkey(modifiers, key) {
  const parts = modifiers.map((m) => m.charAt(0).toUpperCase() + m.slice(1));
  if (key) parts.push(key.length > 1 ? key.replace("_", " ") : key);
  return parts.join("+");
}

function renderHotkeyHint(mode, modifiers, key) {
  const keys = describeHotkey(modifiers, key);
  hotkeyModeHint.textContent =
    mode === "toggle"
      ? "Press " + keys + " once to start recording, press it again to stop."
      : "Hold " + keys + " to record, release to stop.";
  const toggle = mode === "toggle";
  const marker = (id, hold, tog) => {
    const el = document.getElementById(id);
    if (el) el.textContent = toggle ? tog : hold;
  };
  marker(
    "paste-key-help",
    "While holding the hotkey, press the paste key once (or keep it down). Release to paste the last text again.",
    "Press the hotkey + the paste key to stop and paste the last text again.",
  );
  marker(
    "polish-key-help",
    "Select text first. While holding the hotkey, press the text command key once (or keep it down), e.g. P, and say what to do with the selection. Release to rewrite the selected text.",
    "Select text first, then start and say what to do with it. Press the hotkey + the text command key, e.g. P, to stop and rewrite the selected text. Held when you start also counts.",
  );
}

// Draws a hotkey as keycaps (Ctrl + Win) into `el`: the Settings and Meetings editors and the Home card share it.
function renderKeycapsInto(el, modifiers, key) {
  el.replaceChildren();
  describeHotkey(modifiers, key).split("+").forEach((name, i) => {
    if (i) el.append(Object.assign(document.createElement("span"), { className: "keycaps-plus", textContent: "+" }));
    el.append(Object.assign(document.createElement("kbd"), { textContent: name }));
  });
}

function renderKeycaps(modifiers, key) {
  renderKeycapsInto(hotkeyKeycaps, modifiers, key);
}

function isDefaultHotkey(modifiers, key) {
  return key === hotkeyDefault.key && modifiers.join("+") === hotkeyDefault.modifiers.join("+");
}

// The settings fetched at page start are what the Home card reads until it asks again: a hotkey or mode change
// saved since then goes in too.
function rememberSettings(s) {
  if (s && !s.error) lastSettings = { ...(lastSettings || {}), ...s };
}

function renderHotkey(s) {
  rememberSettings(s);
  if (s.hotkey_default) hotkeyDefault = s.hotkey_default;
  hotkeyDefaultName.textContent = describeHotkey(hotkeyDefault.modifiers, hotkeyDefault.key);
  const key = s.hotkey_key || "";
  if (!hotkeyKeySelect.options.length) {
    hotkeyKeySelect.append(new Option("No key (modifiers only)", ""));
    for (const k of s.hotkey_key_options || []) hotkeyKeySelect.append(new Option(k.replace("_", " "), k));
  }
  for (const cb of hotkeyMods) cb.checked = s.hotkey_modifiers.includes(cb.value);
  hotkeyKeySelect.value = key;
  renderKeycaps(s.hotkey_modifiers, key);
  const isDefault = isDefaultHotkey(s.hotkey_modifiers, key);
  hotkeyBadge.hidden = false;
  hotkeyBadge.textContent = isDefault ? "default" : "custom";
  hotkeyResetBtn.disabled = isDefault;
  renderHotkeyHint(s.hotkey_mode, s.hotkey_modifiers, key);
  renderAltHint(hotkeyAltHint, s.hotkey_modifiers);
}

function showHotkeyStatus(text, cls) {
  hotkeyStatus.hidden = !text;
  setStatus(hotkeyStatus, cls, text);
}

// `report(text, state)` shows the outcome; the first-run setup passes its own line. Resolves with the settings.
async function saveHotkey(report = showHotkeyStatus) {
  const modifiers = hotkeyMods.filter((cb) => cb.checked).map((cb) => cb.value);
  const resp = await postSetting("/api/settings/hotkey", { modifiers, key: hotkeyKeySelect.value });
  const s = await resp.json();
  renderHotkey(s);
  if (s.error) report("\u2715 " + s.error, "down");
  else report("\u25CF Hotkey is now " + describeHotkey(s.hotkey_modifiers, s.hotkey_key), "ok");
  return s;
}

// Maps a browser KeyboardEvent to a key name the server knows: "" for a modifier
// on its own, null for keys we do not bind.
function hotkeyKeyFromEvent(e) {
  const code = e.code || "";
  if (/^Key[A-Z]$/.test(code)) return code.slice(3);
  if (/^Digit[0-9]$/.test(code)) return code.slice(5);
  if (/^F([1-9]|1[0-9]|2[0-4])$/.test(code)) return code;
  const named = { Space: "SPACE", CapsLock: "CAPS_LOCK", ScrollLock: "SCROLL_LOCK", Pause: "PAUSE",
    Insert: "INSERT", Home: "HOME", End: "END", PageUp: "PAGE_UP", PageDown: "PAGE_DOWN" };
  if (code in named) return named[code];
  if (/^(Control|Shift|Alt|Meta)(Left|Right)$/.test(code)) return "";
  return null;
}

// "Record": the next key-down in this page becomes the binding. A modifier-only combo
// is taken when the first modifier is released, because no key completes it. The first-run setup records through
// the same code with its own button and status line; `onSaved(settings)` runs once the new binding is stored.
// The recording that is listening, so leaving the tab, a click elsewhere or the setup's end can cancel it.
let activeHotkeyRecording = null;
function cancelHotkeyRecording() {
  if (activeHotkeyRecording) activeHotkeyRecording();
}

function startHotkeyRecording({ button = hotkeyRecordBtn, report = showHotkeyStatus, onSaved = null } = {}) {
  if (button.classList.contains("recording")) return; // a second click while listening starts nothing new
  cancelHotkeyRecording(); // the other button's recording (Settings or setup) ends first
  const idleLabel = button.textContent;
  button.textContent = "Press keys\u2026";
  button.classList.add("recording");
  let held = { ctrl: false, shift: false, alt: false, win: false };
  const finish = (key) => {
    document.removeEventListener("keydown", onDown, true);
    document.removeEventListener("keyup", onUp, true);
    document.removeEventListener("pointerdown", onPointer, true);
    window.removeEventListener("blur", cancel);
    if (activeHotkeyRecording === cancel) activeHotkeyRecording = null;
    button.textContent = idleLabel;
    button.classList.remove("recording");
    if (key === null) return;
    for (const cb of hotkeyMods) cb.checked = held[cb.value];
    hotkeyKeySelect.value = key;
    saveHotkey(report).then((s) => onSaved && onSaved(s));
  };
  const onDown = (e) => {
    e.preventDefault();
    e.stopPropagation();
    if (e.key === "Escape") return finish(null);
    held = { ctrl: e.ctrlKey, shift: e.shiftKey, alt: e.altKey, win: e.metaKey };
    const key = hotkeyKeyFromEvent(e);
    if (key === null) {
      report("\u2715 That key cannot be bound; use a letter, digit, F-key or Space", "down");
      return;
    }
    if (key !== "") finish(key);
  };
  const onUp = (e) => {
    e.preventDefault();
    if (hotkeyKeyFromEvent(e) === "" && Object.values(held).some(Boolean)) finish("");
  };
  const onPointer = (e) => {
    if (!button.contains(e.target)) finish(null); // a click anywhere else cancels
  };
  const cancel = () => finish(null);
  window.addEventListener("blur", cancel, { once: true }); // Alt-Tab away and back must not leave it listening
  activeHotkeyRecording = cancel;
  document.addEventListener("keydown", onDown, true);
  document.addEventListener("keyup", onUp, true);
  document.addEventListener("pointerdown", onPointer, true);
}

translateToggle.addEventListener("change", async () => {
  await postSetting("/api/settings/translate", { enabled: translateToggle.checked });
  loadTranslatorStatus();
});

const translatorStatus = document.getElementById("translator-status");

// Probed live so the toggle never looks like it works while nothing is listening.
async function loadTranslatorStatus() {
  setStatus(translatorStatus, "", "Checking translator…");
  let s;
  try {
    s = await api("/api/settings/translator-status");
  } catch (err) {
    setStatus(translatorStatus, "down", "○ Could not check the translator (" + err.message + ")");
    return;
  }
  if (s.reachable) {
    setStatus(translatorStatus, "ok", "● Translator reachable at " + s.url);
  } else {
    setStatus(
      translatorStatus,
      "down",
      "○ No translator at " + s.url + (translateToggle.checked ? " — text is typed untranslated" : ""),
    );
  }
}
micGuardToggle.addEventListener("change", () => postSetting("/api/settings/mic-guard", { enabled: micGuardToggle.checked }));
// The Review tab plays stored audio, so it shows while storing is on or some audio is left (the server says which).
function applyReviewTab(show) {
  reviewTabButton.hidden = !show;
  // The tab being open while it goes away would leave an empty page: Home instead.
  if (!show && reviewTabButton.classList.contains("active")) activateTab("home");
}

storeAudioToggle.addEventListener("change", async () => {
  try {
    const r = await postSetting("/api/settings/store-audio", { enabled: storeAudioToggle.checked });
    const s = await r.json();
    if (!r.ok || s.error) throw new Error(s.error || "HTTP " + r.status);
    rememberSettings(s);
    applyReviewTab(s.review_tab);
  } catch (err) {
    console.error("Store audio could not be saved:", err);
    showNotice(storeAudioToggle, "down", "Could not save this setting.");
    storeAudioToggle.checked = !storeAudioToggle.checked;
  }
});

// ── Delete stored dictation audio ────────────────────────────────────
function showStoredAudio(stored) {
  if (stored.unreachable) {
    storedAudioSummary.textContent = "The audio folder cannot be reached (is its drive connected?).";
    storedAudioDelete.disabled = true;
    return;
  }
  const files = stored.files || 0;
  const gone = stored.missing || 0; // dictations that still name a file that is no longer there
  let text = files
    ? `${files} ${files === 1 ? "file" : "files"}, ${formatFileSize(stored.bytes || 0)} stored.`
    : "No dictation audio is stored.";
  if (gone) text += ` ${gone} ${gone === 1 ? "dictation names" : "dictations name"} an audio file that is gone; deleting clears that.`;
  storedAudioSummary.textContent = text;
  storedAudioDelete.disabled = !files && !gone;
}

async function loadStoredAudio() {
  try {
    showStoredAudio(await api("/api/settings/stored-audio"));
  } catch (err) {
    console.error("The stored audio could not be counted:", err);
    storedAudioSummary.textContent = "The stored audio could not be counted.";
    storedAudioDelete.disabled = true;
  }
}

function resetStoredAudioActions() {
  storedAudioActions.replaceChildren(storedAudioDelete);
  loadStoredAudio();
}

// The confirmation sits next to the button, never in a browser dialog.
storedAudioDelete.addEventListener("click", () => {
  storedAudioResult.hidden = true;
  const ask = Object.assign(document.createElement("span"), {
    className: "upload-delete-ask",
    textContent: "Delete this audio? This cannot be undone.",
  });
  const confirm = document.createElement("button");
  confirm.type = "button";
  confirm.className = "btn btn-ghost btn-sm upload-delete-btn";
  confirm.textContent = "Delete";
  const cancel = document.createElement("button");
  cancel.type = "button";
  cancel.className = "btn btn-ghost btn-sm";
  cancel.textContent = "Cancel";
  cancel.addEventListener("click", resetStoredAudioActions);
  confirm.addEventListener("click", async () => {
    confirm.disabled = cancel.disabled = true;
    let text;
    try {
      const r = await postSetting("/api/settings/stored-audio/delete", {});
      const body = await r.json();
      if (body.error && body.deleted === undefined) {
        text = body.error; // a refusal says why (the audio folder is out of reach)
      } else {
        text = body.failed
          ? `${body.failed} ${body.failed === 1 ? "file" : "files"} could not be deleted.`
          : `Deleted ${body.deleted} ${body.deleted === 1 ? "file" : "files"} (${formatFileSize(body.bytes)}).`;
        applyReviewTab(storeAudioToggle.checked || body.files > 0);
      }
    } catch (err) {
      console.error("The stored audio could not be deleted:", err);
      text = "The stored audio could not be deleted.";
    }
    resetStoredAudioActions();
    storedAudioResult.textContent = text;
    storedAudioResult.hidden = false;
  });
  storedAudioActions.replaceChildren(ask, confirm, cancel);
  confirm.focus();
});
logFullTextToggle.addEventListener("change", () => postSetting("/api/settings/log-full-text", { enabled: logFullTextToggle.checked }));
showPipToggle.addEventListener("change", async () => {
  const on = showPipToggle.checked;
  setShowPip(on);
  try {
    const r = await postSetting("/api/settings/show-pip", { enabled: on });
    if (!r.ok) throw new Error("not saved");
  } catch (err) {
    console.error("Could not save the Show Pip setting:", err);
    showPipToggle.checked = !on;
    setShowPip(!on);
  }
});
async function openLogFolder(errorLine) {
  errorLine.hidden = true;
  try {
    const r = await fetch("/api/log-folder/open", { method: "POST" });
    if (!r.ok) throw new Error((await r.json()).error || "The log folder could not be opened.");
  } catch (e) {
    errorLine.textContent = e.message;
    errorLine.hidden = false;
  }
}
openLogFolderButton.addEventListener("click", () => openLogFolder(logOpenError));

// Copy diagnostics: the server builds the text (secrets and dictated text removed); it only goes to the clipboard.
const copyDiagnosticsButton = document.getElementById("copy-diagnostics");
const copyDiagnosticsLabel = copyDiagnosticsButton.textContent;
let copyDiagnosticsTimer = null;
async function fetchDiagnostics() {
  const r = await fetch("/api/diagnostics");
  const body = await r.json();
  if (!r.ok) throw new Error(body.error || "The diagnostics could not be collected.");
  return body.text;
}
async function copyDiagnostics(errorLine) {
  errorLine.hidden = true;
  try {
    const pending = fetchDiagnostics();
    if (window.ClipboardItem && navigator.clipboard.write) {
      // The write starts now, inside the click, so a slow server cannot outlast the browser's user activation.
      await navigator.clipboard.write([new ClipboardItem({ "text/plain": pending.then((t) => new Blob([t], { type: "text/plain" })) })]);
    } else {
      await navigator.clipboard.writeText(await pending);
    }
    copyDiagnosticsButton.textContent = "Copied";
    clearTimeout(copyDiagnosticsTimer);
    copyDiagnosticsTimer = setTimeout(() => { copyDiagnosticsButton.textContent = copyDiagnosticsLabel; }, 2000);
  } catch (e) {
    const known = e instanceof Error && !(e instanceof DOMException);
    errorLine.textContent = known ? e.message : "The browser did not allow copying. Click the button again.";
    errorLine.hidden = false;
  }
}
copyDiagnosticsButton.addEventListener("click", () => copyDiagnostics(logOpenError));

// ── Version check ───────────────────────────────────────────────────
// Asks GitHub only when the button is pressed; the server does the request.
const checkUpdateButton = document.getElementById("check-update");
const updateStatus = document.getElementById("update-status");
const updateLink = document.getElementById("update-link");
async function checkForUpdate() {
  checkUpdateButton.disabled = true;
  updateLink.hidden = true;
  setStatus(updateStatus, undefined, "Checking...");
  updateStatus.hidden = false;
  let reply;
  try {
    const r = await fetch("/api/update-check", { method: "POST" });
    reply = await r.json().catch(() => ({ error: "server", message: "The check failed. Try again later." }));
  } catch (e) {
    reply = { error: "dashboard", message: "The dashboard could not be reached." };
  }
  checkUpdateButton.disabled = false;
  updateInstall.hidden = true;
  if (reply.ok) {
    // An available update is information, not a caveat: neutral. Green only when the comparison was made.
    setStatus(updateStatus, reply.latest && !reply.newer ? "ok" : undefined, reply.message);
    // Only an update gets a link; with the newest version there is nothing to go and read.
    if (reply.newer && reply.url) {
      updateLink.dataset.url = reply.url;
      updateLink.hidden = false;
    }
    // The installed app with a release that carries the installer: one click installs it. From source, only the link.
    if (reply.newer && reply.can_install && reply.installer) {
      updateInstall.textContent = `Install update ${reply.latest} (${updateMegabytes(reply.installer.size)} MB)`;
      updateInstall.hidden = false;
    }
  } else {
    setStatus(updateStatus, "down", reply.message || "The check failed.");
  }
}
checkUpdateButton.addEventListener("click", checkForUpdate);

// ── Install update ──────────────────────────────────────────────────
// Nothing is downloaded before the click. The server downloads, checks the signature, starts the installer and
// quits the app; the page only polls the progress.
const updateInstall = document.getElementById("update-install");
const updateProgress = document.getElementById("update-progress");
const updateCancel = document.getElementById("update-cancel");
let updatePollTimer = null;
let updatePollFailures = 0;
// A status request can fail for a moment (a busy server, a throttled background tab) while the download goes on.
const UPDATE_POLL_MAX_FAILURES = 5;
function updateMegabytes(bytes) {
  return (Math.max(0, Number(bytes) || 0) / (1024 * 1024)).toFixed(1);
}
function renderUpdate(status) {
  const state = status.state;
  const busy = state === "downloading" || state === "verifying" || state === "installing";
  checkUpdateButton.disabled = busy;
  updateInstall.hidden = busy || !(state === "failed" || state === "cancelled");
  updateCancel.hidden = state !== "downloading";
  updateProgress.hidden = !(state === "downloading" || state === "verifying");
  if (state === "downloading") {
    const total = Number(status.total) || 0;
    updateProgress.value = total ? Math.min(1, status.received / total) : 0;
    const text = total
      ? `Downloading ${status.version || "the update"}: ${updateMegabytes(status.received)} of ${updateMegabytes(total)} MB`
      : "Downloading the update...";
    setStatus(updateStatus, undefined, text);
  } else if (state === "verifying") {
    updateProgress.value = 1;
    setStatus(updateStatus, undefined, "Checking the installer's signature...");
  } else if (state === "installing") {
    setStatus(updateStatus, "ok", status.message || "Installing the update. NexusVox closes now and starts again.");
  } else if (state === "failed") {
    setStatus(updateStatus, "down", status.message || "Installing the update failed.");
    updateLink.hidden = !updateLink.dataset.url; // the manual way stays open
  } else if (state === "cancelled") {
    setStatus(updateStatus, undefined, status.message || "Download cancelled.");
  }
  if (state !== "idle") updateStatus.hidden = false;
  return state === "downloading" || state === "verifying";
}
async function pollUpdate() {
  clearTimeout(updatePollTimer);
  let status;
  try {
    const r = await fetch("/api/update/status");
    status = await r.json();
  } catch (e) {
    // The app quits once the installer runs, and the dashboard with it: that is the expected end.
    if (updateStatus.dataset.installing) return;
    updatePollFailures += 1;
    if (updatePollFailures < UPDATE_POLL_MAX_FAILURES) {
      updatePollTimer = setTimeout(pollUpdate, 1000);
      return;
    }
    updatePollFailures = 0;
    updateProgress.hidden = true;
    updateCancel.hidden = true;
    checkUpdateButton.disabled = false;
    setStatus(updateStatus, "down", "The dashboard could not be reached. Check for updates again to see the progress.");
    return;
  }
  updatePollFailures = 0;
  if (status.state === "installing") updateStatus.dataset.installing = "1";
  if (renderUpdate(status)) updatePollTimer = setTimeout(pollUpdate, 500);
}
updateInstall.addEventListener("click", async () => {
  updateInstall.hidden = true;
  updateLink.hidden = true;
  let reply;
  try {
    const r = await fetch("/api/update/install", { method: "POST" });
    reply = await r.json().catch(() => ({ error: "server", message: "The update could not start." }));
  } catch (e) {
    reply = { error: "dashboard", message: "The dashboard could not be reached." };
  }
  if (reply.error) {
    setStatus(updateStatus, "down", reply.message || "The update could not start.");
    updateLink.hidden = !updateLink.dataset.url;
    return;
  }
  renderUpdate(reply);
  pollUpdate();
});
updateCancel.addEventListener("click", async () => {
  updateCancel.disabled = true;
  try {
    await fetch("/api/update/cancel", { method: "POST" });
  } catch (e) {
    // the next poll shows what happened
  }
  updateCancel.disabled = false;
  pollUpdate();
});
// Pip's what's-new entries of this version, again (dashboard-pip-tour.js).
document.getElementById("whats-new-link").addEventListener("click", (e) => openPipWhatsNew(e.currentTarget.dataset.version));
// The default browser opens the page (the server does it); a link inside the dashboard window would load the dashboard.
updateLink.addEventListener("click", async () => {
  const url = updateLink.dataset.url;
  if (!url) return;
  let reply;
  try {
    const r = await fetch("/api/update-check/open", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
    });
    reply = await r.json().catch(() => ({}));
  } catch (e) {
    reply = {};
  }
  if (!reply.ok) setStatus(updateStatus, "down", reply.error || "Could not open the browser.");
});
learnFromEditsToggle.addEventListener("change", async () => {
  await postSetting("/api/settings/learn-from-edits", { enabled: learnFromEditsToggle.checked });
  loadLearnStatus();
});

const learnStatus = document.getElementById("learn-status");
let lastSuggestedCount = null;

// Dictations happen while the dashboard stays open: refresh the status line every few
// seconds, but only while its line is on screen (the Settings tab and the Vocabulary page are open, the page is visible).
setInterval(() => {
  if (!document.hidden && learnStatus.offsetParent !== null) loadLearnStatus();
}, 3000);

// Why the last paste did or did not learn, so "no suggestions" never looks like a silent failure.
async function loadLearnStatus() {
  let s;
  try {
    s = await api("/api/settings/learn-from-edits-status");
  } catch (err) {
    learnStatus.textContent = "";
    return;
  }
  const counts = s.counts || {};
  // A watch that just ended with suggestions: show them without a reload.
  if (lastSuggestedCount !== null && (counts.suggested || 0) > lastSuggestedCount) loadDictionarySuggestions();
  lastSuggestedCount = counts.suggested || 0;
  // Outcomes of a watch that ran to its end; everything else is a paste that was skipped.
  const watchedKeys = new Set(s.watched || []);
  const watched = Object.entries(counts).filter(([k]) => watchedKeys.has(k)).reduce((n, [, c]) => n + c, 0);
  const skipped = Object.entries(counts)
    .filter(([k]) => !watchedKeys.has(k))
    .sort((a, b) => b[1] - a[1]);
  const skippedTotal = skipped.reduce((n, [, c]) => n + c, 0);
  setStatus(learnStatus, s.last && s.last.outcome === "suggested" ? "ok" : "");
  if (!s.last) {
    learnStatus.textContent = learnFromEditsToggle.checked ? "No paste watched since NexusVox started." : "";
    return;
  }
  const time = new Date(s.last.at * 1000).toLocaleTimeString();
  let text = "Last paste (" + time + "): " + s.last.message + ". Since start: " + watched + " watched, " +
    (counts.suggested || 0) + " with suggestions, " + skippedTotal + " skipped";
  if (skippedTotal) text += " (" + skipped.map(([k, c]) => k.replace("_", " ") + " " + c).join(", ") + ")";
  learnStatus.textContent = text + ".";
}
polishTerminalsToggle.addEventListener("change", () => postSetting("/api/settings/polish-terminals", { enabled: polishTerminalsToggle.checked }));
hotkeyModeSelect.addEventListener("change", async () => {
  const resp = await postSetting("/api/settings/hotkey-mode", { mode: hotkeyModeSelect.value });
  const s = await resp.json();
  rememberSettings(s);
  hotkeyModeSelect.value = s.hotkey_mode;
  renderHotkeyHint(s.hotkey_mode, s.hotkey_modifiers, s.hotkey_key);
});
for (const cb of hotkeyMods) cb.addEventListener("change", () => saveHotkey());
hotkeyKeySelect.addEventListener("change", () => saveHotkey());
polishKeySelect.addEventListener("change", async () => {
  const resp = await postSetting("/api/settings/polish-key", { key: polishKeySelect.value });
  const s = await resp.json();
  showNotice(polishKeySelect, "down", s.error);
  rememberSettings(s); // the Commands page draws this key
  polishKeySelect.value = s.polish_key;
  refreshLlmHints();
});
meetingOwnLabelInput.addEventListener("change", async () => {
  try {
    const resp = await postSetting("/api/settings/meeting-own-voice-label", { label: meetingOwnLabelInput.value });
    const s = await resp.json();
    showNotice(meetingOwnLabelInput, "down", s.error);
    meetingOwnLabelInput.value = meetingOwnLabelSaved = s.meeting_own_voice_label;
  } catch (err) {
    showNotice(meetingOwnLabelInput, "down", "The name could not be saved.");
    meetingOwnLabelInput.value = meetingOwnLabelSaved;
  }
});
feedbackModeSelect.addEventListener("change", async () => {
  const resp = await postSetting("/api/settings/feedback-mode", { mode: feedbackModeSelect.value });
  const s = await resp.json();
  showNotice(feedbackModeSelect, "down", s.error);
  feedbackModeSelect.value = s.feedback_mode;
});
cleanupLevelSelect.addEventListener("change", async () => {
  refreshLlmHints(); // the hint follows the chosen level at once
  const resp = await postSetting("/api/settings/cleanup-level", { level: cleanupLevelSelect.value });
  const s = await resp.json();
  showNotice(cleanupLevelSelect, "down", s.error);
  cleanupLevelSelect.value = s.cleanup_level; // the server's answer wins, and so does the hint
  refreshLlmHints();
});
pasteKeySelect.addEventListener("change", async () => {
  const resp = await postSetting("/api/settings/paste-key", { key: pasteKeySelect.value });
  const s = await resp.json();
  showNotice(pasteKeySelect, "down", s.error);
  pasteKeySelect.value = s.paste_key;
});
hotkeyRecordBtn.addEventListener("click", () => startHotkeyRecording());
hotkeyResetBtn.addEventListener("click", () => {
  for (const cb of hotkeyMods) cb.checked = hotkeyDefault.modifiers.includes(cb.value);
  hotkeyKeySelect.value = hotkeyDefault.key;
  saveHotkey();
});

// ── Dictation microphone ─────────────────────────────────────────────
// The Settings select and the first-run setup's select show the same choice, so each change updates both.
const microphoneSelects = [document.getElementById("audio-device-select"), document.getElementById("setup-mic-select")];

function fillMicrophoneSelect(select, data) {
  select.replaceChildren(new Option("System default", ""));
  for (const name of data.inputs || []) select.append(new Option(name, name));
  // A chosen microphone that is unplugged stays visible instead of silently showing the default.
  if (data.device && !(data.inputs || []).includes(data.device)) {
    select.append(new Option(data.device + " (not connected)", data.device));
  }
  select.value = data.device || "";
}

async function loadMicrophones() {
  try {
    const data = await fetch("/api/setup/microphones").then((r) => r.json());
    for (const select of microphoneSelects) fillMicrophoneSelect(select, data);
  } catch (err) {
    console.error("Could not list the microphones:", err);
  }
}

// Saves the choice of `select` and shows it in the other select too. Resolves with false when it was refused.
async function saveMicrophone(select) {
  try {
    const resp = await postSetting("/api/setup/microphone", { device: select.value });
    const s = await resp.json();
    if (s.error) throw new Error(s.error);
    for (const other of microphoneSelects) other.value = s.audio_device;
    return true;
  } catch (err) {
    console.error("The microphone could not be saved:", err);
    loadMicrophones();
    return false;
  }
}

microphoneSelects[0].addEventListener("change", () => saveMicrophone(microphoneSelects[0]));

// Settles when the page start has read `/api/settings` and decided on the Review tab, or failed to (never rejects).
let markSettingsRead = () => {};
const settingsRead = new Promise((resolve) => { markSettingsRead = resolve; });

async function loadSettings() {
  pollUpdate(); // a download started before the page was reloaded keeps running on the server: show it again
  let s;
  try {
    s = await api("/api/settings");
  } catch (err) {
    markSettingsRead();
    throw err;
  }
  lastSettings = s;
  applyReviewTab(s.review_tab);
  markSettingsRead();
  translateToggle.checked = s.translate_enabled;
  hotkeyModeSelect.value = s.hotkey_mode;
  renderHotkey(s);
  if (!pasteKeySelect.options.length) {
    pasteKeySelect.append(new Option("Off", ""));
    for (const k of s.hotkey_key_options || []) pasteKeySelect.append(new Option(k.replace("_", " "), k));
  }
  pasteKeySelect.value = s.paste_key;
  if (!polishKeySelect.options.length) {
    polishKeySelect.append(new Option("Off", ""));
    for (const k of s.hotkey_key_options || []) polishKeySelect.append(new Option(k.replace("_", " "), k));
  }
  polishKeySelect.value = s.polish_key;
  loadLlmModels();
  meetingOwnLabelInput.value = meetingOwnLabelSaved = s.meeting_own_voice_label;
  cleanupLevelSelect.value = s.cleanup_level;
  feedbackModeSelect.value = s.feedback_mode;
  loadLlmStatus();
  micGuardToggle.checked = s.mic_guard_enabled;
  storeAudioToggle.checked = s.store_audio;
  logFullTextToggle.checked = s.log_full_text;
  showPipToggle.checked = s.show_pip;
  setShowPip(s.show_pip);
  logDirLabel.textContent = s.log_dir;
  document.getElementById("app-version").textContent = "v" + String(s.app_version).replace(/^v/, "");
  updatePipWhatsNewLink(String(s.app_version));
  feedbackUrl = s.feedback_url || "";
  feedbackTabButton.hidden = !feedbackUrl;
  feedbackPanel.hidden = !feedbackUrl;
  applyFeedbackAvailability(s);
  learnFromEditsToggle.checked = s.learn_from_edits;
  loadLearnStatus();
  polishTerminalsToggle.checked = s.polish_in_terminals;
  loadTranslatorStatus();
  await Promise.all([loadDeviceSettings(), loadModelSwitcher(), loadOsCommands(), loadVoiceCommands(), loadDictionary(), loadDictionarySuggestions(), loadCommands()]);
}

// ── Device (CPU/GPU) ─────────────────────────────────────────────────
const deviceSelect = document.getElementById("device-select");
const deviceResolved = document.getElementById("device-resolved");

async function loadDeviceSettings() {
  if (!deviceSelect) return;
  try {
    const d = await api("/api/device");
    deviceSelect.value = d.requested;
    renderDeviceHint(d);
  } catch {
    setStatus(deviceResolved, "", "");
  }
}

function renderDeviceHint(d) {
  if (!deviceResolved) return;
  const resolvedLabel = d.resolved === "cuda" ? "GPU (CUDA)" : "CPU";
  const cudaNote = d.cuda_available ? "CUDA available on this system." : "No CUDA device detected.";
  deviceResolved.textContent = `Resolved: ${resolvedLabel} — ${cudaNote}`;
  // "Auto" that ended up on the CPU is a fallback (works, slower): yellow. A GPU asked for explicitly on a
  // machine without CUDA will not work after the restart: red.
  let state = "";
  if (d.requested === "auto" && d.resolved !== "cuda") state = "warn";
  else if (d.requested === "cuda" && !d.cuda_available) state = "down";
  setStatus(deviceResolved, state);
}

if (deviceSelect) {
  deviceSelect.addEventListener("change", async () => {
    try {
      const res = await postSetting("/api/device", { device: deviceSelect.value });
      const data = await res.json();
      if (!data.ok) {
        showNotice(deviceSelect, "down", data.error || "Failed to set device");
        await loadDeviceSettings();
        return;
      }
      renderDeviceHint(data);
      showNotice(deviceSelect, "warn", "Device preference saved. Restart NexusVox for the change to take effect.");
    } catch {
      showNotice(deviceSelect, "down", "The device preference could not be saved.");
      await loadDeviceSettings();
    }
  });
}

// ── Nexus OS Commands ───────────────────────────────────────────────
const osCommandsToggle = document.getElementById("os-commands-toggle");

osCommandsToggle.addEventListener("change", async () => {
  await postSetting("/api/os-commands/enabled", { enabled: osCommandsToggle.checked });
});

async function loadOsCommands() {
  await featuresReady;
  if (!FEATURES.os_commands) return; // experimental: the card is hidden and the endpoint is not registered
  const data = await fetch("/api/os-commands").then((r) => r.json());
  osCommandsToggle.checked = data.enabled;

  // Render supported actions
  const actionsEl = document.getElementById("nexus-actions");
  actionsEl.innerHTML = data.supported_actions.map((a) =>
    `<div class="nexus-action"><code>${escapeHtml(a.syntax)}</code><span class="nexus-action-desc">${escapeHtml(a.description)}</span></div>`
  ).join("");

  // Render registered apps
  const appsEl = document.getElementById("nexus-apps");
  const appEntries = Object.entries(data.apps);
  if (!appEntries.length) {
    appsEl.innerHTML = '<p class="nexus-empty">No apps registered. Add apps in config.toml.</p>';
  } else {
    appsEl.innerHTML = appEntries.map(([name, path]) =>
      `<div class="nexus-app-tag"><span class="nexus-app-name">${escapeHtml(name)}</span><span class="nexus-app-path" title="${escapeHtml(path)}">${escapeHtml(path)}</span></div>`
    ).join("");
  }
}

// ── Voice Commands ──────────────────────────────────────────────────
const vcToggle = document.getElementById("voice-commands-toggle");
const vcNumbersToggle = document.getElementById("voice-numbers-toggle");
const vcBypassSymbolsToggle = document.getElementById("voice-bypass-symbols-toggle");

vcToggle.addEventListener("change", async () => {
  await postSetting("/api/voice-commands/enabled", { enabled: vcToggle.checked });
});

vcNumbersToggle.addEventListener("change", async () => {
  await postSetting("/api/voice-commands/numbers", { enabled: vcNumbersToggle.checked });
});

const vcPressEnterToggle = document.getElementById("voice-press-enter-toggle");

vcPressEnterToggle.addEventListener("change", async () => {
  await postSetting("/api/voice-commands/press-enter", { enabled: vcPressEnterToggle.checked });
});

vcBypassSymbolsToggle.addEventListener("change", async () => {
  await postSetting("/api/voice-commands/bypass-symbols", { enabled: vcBypassSymbolsToggle.checked });
});

const vcBypassStructuralToggle = document.getElementById("voice-bypass-structural-toggle");

vcBypassStructuralToggle.addEventListener("change", async () => {
  await postSetting("/api/voice-commands/bypass-structural", { enabled: vcBypassStructuralToggle.checked });
});

async function loadVoiceCommands() {
  const data = await fetch("/api/voice-commands").then((r) => r.json());
  vcToggle.checked = data.enabled;
  vcNumbersToggle.checked = data.numbers_as_digits;
  vcPressEnterToggle.checked = data.press_enter;
  vcBypassSymbolsToggle.checked = data.bypass_symbols;
  vcBypassStructuralToggle.checked = data.bypass_structural;
  renderSymbolGrid(data.all_symbols, data.symbols);
  renderStructuralGrid(data.all_structural, data.structural);
}

function renderStructuralGrid(allStructural, activeStructural) {
  const activeSet = new Set(activeStructural);
  const grid = document.getElementById("voice-structural-grid");
  grid.innerHTML = allStructural.map((s) => {
    const checked = activeSet.has(s.keyword) ? "checked" : "";
    const alias = s.aliases.length ? ` title="${escapeHtml(s.aliases.join(", "))}"` : "";
    return `<label class="symbol-chip"${alias}>` +
      `<input type="checkbox" class="structural-checkbox" data-keyword="${escapeHtml(s.keyword)}" ${checked}>` +
      `<code>${escapeHtml(s.keyword)}</code>` +
      `<span class="symbol-char">${escapeHtml(s.char)}</span>` +
      `</label>`;
  }).join("");

  grid.querySelectorAll(".structural-checkbox").forEach((cb) => {
    cb.addEventListener("change", saveStructural);
  });
}

async function saveStructural() {
  const structural = [...document.querySelectorAll(".structural-checkbox:checked")]
    .map((cb) => cb.dataset.keyword);
  await postSetting("/api/voice-commands/structural", { structural });
}

function renderSymbolGrid(allSymbols, activeSymbols) {
  const activeSet = new Set(activeSymbols);
  const grid = document.getElementById("voice-symbols-grid");
  grid.innerHTML = allSymbols.map((s) => {
    const checked = activeSet.has(s.keyword) ? "checked" : "";
    const cls = s.safe ? "symbol-chip" : "symbol-chip ambiguous";
    return `<label class="${cls}">` +
      `<input type="checkbox" class="symbol-checkbox" data-keyword="${escapeHtml(s.keyword)}" ${checked}>` +
      `<code>${escapeHtml(s.keyword)}</code>` +
      `<span class="symbol-char">${escapeHtml(s.char)}</span>` +
      `</label>`;
  }).join("");

  grid.querySelectorAll(".symbol-checkbox").forEach((cb) => {
    cb.addEventListener("change", saveSymbols);
  });
}

async function saveSymbols() {
  const symbols = [...document.querySelectorAll(".symbol-checkbox:checked")]
    .map((cb) => cb.dataset.keyword);
  await postSetting("/api/voice-commands/symbols", { symbols });
}

// -- Settings pages and search ------------------------------------------
// Each Settings card is one page. The navigation next to them lists the pages and shows one at a time (the first
// by default); while the search field holds text, every card with a match is listed instead, one under the other.
function settingsCards() {
  return Array.from(document.querySelectorAll("#settings-pages > .settings-card"));
}

function settingsLinks() {
  return Array.from(document.querySelectorAll("#settings-nav .settings-link"));
}

// Code in a later file follows the pages with onSettingsPageOpen(fn): fn(cardId) runs each time a page opens.
const settingsPageListeners = [];
function onSettingsPageOpen(fn) {
  settingsPageListeners.push(fn);
}

// Open the page of a card; a search filter is lifted first, so the page always shows in full.
function showSettingsPage(id) {
  if (document.getElementById("settings-search").value) clearSettingsSearch();
  for (const card of settingsCards()) card.classList.toggle("active", card.id === id);
  for (const link of settingsLinks()) {
    const on = link.dataset.card === id;
    link.classList.toggle("active", on);
    if (on) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  settingsPageListeners.forEach((fn) => fn(id));
  return document.getElementById(id);
}

// The open page is kept in the URL (#settings/models), so a reload, a new tab or a link lands on it.
function settingsPageHash() {
  const link = settingsLinks().find((l) => l.classList.contains("active"));
  return "#settings" + (link ? "/" + link.dataset.page : "");
}

function defaultSettingsSlug() {
  return settingsLinks()[0].dataset.page;
}

// False when there is no such page (an extension's page that is gone).
function showSettingsPageBySlug(slug) {
  const link = settingsLinks().find((l) => l.dataset.page === slug);
  if (link) showSettingsPage(link.dataset.card);
  return Boolean(link);
}

// Open a page from another tab (the Meetings link on the Recordings tab) and bring it into view.
function openSettingsPageFromElsewhere(id) {
  const card = showSettingsPage(id);
  pushPage(settingsPageHash());
  card.scrollIntoView({ behavior: "smooth", block: "start" });
  return card;
}

function bindSettingsLink(link) {
  link.addEventListener("click", (e) => {
    if (e.ctrlKey || e.metaKey || e.shiftKey) return; // the browser opens the href (#settings/<page>) in a new tab
    e.preventDefault();
    showSettingsPage(link.dataset.card);
    pushPage(settingsPageHash());
    // Stacked below the sidebar tabs on a narrow window the page can be far below the fold: show its top.
    document.getElementById("settings-pages").scrollIntoView({ block: "start" });
  });
}
settingsLinks().forEach(bindSettingsLink);

// Text a user can see and read as a label or hint: no option lists, buttons, fields, hidden parts or user data.
function searchableText(node) {
  if (node.nodeType === 3) return node.data;
  if (node.nodeType !== 1 || node.hidden) return "";
  if (["SELECT", "OPTION", "BUTTON", "INPUT", "TEXTAREA", "SCRIPT"].includes(node.tagName)) return "";
  if (node.classList.contains("dict-list")) return "";
  return Array.from(node.childNodes).map(searchableText).join(" ");
}

// A unit is a direct child of a card (setting row, sub-block, hint), apart from the title.
function settingsUnits(card) {
  return Array.from(card.children).filter((u) => !u.hidden && u.tagName !== "H4");
}

function applySettingsSearch() {
  const query = document.getElementById("settings-search").value.trim().toLowerCase();
  const tab = document.getElementById("tab-settings");
  let shown = 0;
  for (const card of settingsCards()) {
    const units = settingsUnits(card);
    card.classList.remove("search-hidden");
    units.forEach((u) => u.classList.remove("search-hidden"));
    if (!query) continue;
    const titleText = (card.querySelector(".nexus-section-title") || {}).textContent || "";
    if (titleText.toLowerCase().includes(query)) {
      shown++;
      continue;
    }
    let any = false;
    for (const u of units) {
      if (searchableText(u).toLowerCase().includes(query)) any = true;
      else u.classList.add("search-hidden");
    }
    if (any) shown++;
    else card.classList.add("search-hidden");
  }
  tab.classList.toggle("searching", !!query);
  for (const link of settingsLinks()) {
    const card = document.getElementById(link.dataset.card);
    link.classList.toggle("search-hidden", card.classList.contains("search-hidden"));
  }
  document.getElementById("settings-no-match").hidden = !query || shown > 0;
}

function clearSettingsSearch() {
  document.getElementById("settings-search").value = "";
  applySettingsSearch();
}

document.getElementById("settings-search").addEventListener("input", applySettingsSearch);
document.getElementById("settings-search").addEventListener("keydown", (e) => {
  if (e.key === "Escape" && e.target.value) {
    e.preventDefault();
    clearSettingsSearch();
  }
});

// "Run the first-run setup again": the setup itself announces itself by enabling this button and listening for the event.
document.getElementById("settings-rerun-setup").addEventListener("click", () => {
  document.dispatchEvent(new CustomEvent("nexusvox:rerun-setup"));
});

// The learn-from-edits line is polled only while its page is on screen, and drawn at once when the page opens.
onSettingsPageOpen((id) => {
  if (id === "settings-card-vocabulary") loadLearnStatus();
});
