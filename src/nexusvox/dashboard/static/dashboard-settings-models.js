/* NexusVox Dashboard — Settings tab, Models group: language model, Ollama hints, transcription model */

// ── Ollama install hint (pure helpers, run under Node in tests) ──────
// Free 1.0 bundles no language model runtime: dictation works without one, Cleanup, Polish and upload cleanup
// need Ollama. `ollamaHint` turns /api/settings/llm-status into the hint every area shows; null = nothing to say.
const OLLAMA_DOWNLOAD_URL = "https://ollama.com/download";
// Ollama at its default address is a fixed entry. When nothing answers there the page does not call it broken (red):
// a first-time user has probably never heard of it, so it says what Ollama is and links the install page.
const OLLAMA_SITE_URL = "https://ollama.com";
const OLLAMA_DEFAULT_URL = "http://127.0.0.1:11434";
const OLLAMA_NOT_INSTALLED =
  "Not installed yet. Ollama is a free app that runs AI language models on your own PC. Cleanup and Commands stay off until it is installed and running; everything else works without it.";
// Installed but stopped: a yellow status row (needs action) with a button that starts it (`onStart(button)` does the work).
function renderOllamaNotRunning(el, onStart) {
  const button = actionButton("Start Ollama", () => onStart(button));
  setStatusRow(el, "warn", "Ollama is installed but not running.", button);
  el.hidden = false;
}
function isDefaultOllamaUrl(url) {
  return String(url || "").replace(/\/+$/, "") === OLLAMA_DEFAULT_URL;
}
// Writes the "not installed yet" status row (yellow dot, never red) with the install link as its button into `el`.
function renderOllamaNotInstalled(el) {
  setStatusRow(el, "warn", OLLAMA_NOT_INSTALLED, actionLink("Install Ollama", OLLAMA_SITE_URL));
  el.hidden = false;
}
function isLocalLlmUrl(url) {
  try {
    return ["127.0.0.1", "localhost", "[::1]"].includes(new URL(url).hostname);
  } catch {
    return false;
  }
}
// `here`: the hint sits in the Models card, next to the download button.
function ollamaHint(s, { here = false } = {}) {
  if (!s.reachable) {
    if (s.protocol && s.protocol !== "ollama") {
      return { state: "down", text: `○ No model server at ${s.url} — Cleanup and Commands are off until it answers.`, link: false };
    }
    if (!isLocalLlmUrl(s.url)) {
      return {
        state: "down",
        text: `○ No Ollama server answers at ${s.url}. Check that it is running and that [llm].url in config.toml is right.${here ? " The saved model is kept." : ""}`,
        link: false,
      };
    }
    return {
      state: "down",
      text: `○ Ollama is not running at ${s.url}. Cleanup, Commands and upload cleanup need it; dictation works without.${here ? " The saved model is kept." : ""} Install and start Ollama: `,
      link: true,
    };
  }
  if (s.model_installed === false) {
    return {
      state: "down",
      text: `○ Ollama is running, but model ${s.model} is not installed. ${here ? "Download it with the button below." : "Open Settings > Models to download it."}`,
      link: false,
    };
  }
  return null;
}
function hideHint(el) {
  setStatus(el, undefined, "");
  el.hidden = true;
}
// Writes the hint through setStatus() and appends the download link; clears and hides the element when all is well.
function renderOllamaHint(el, s, visible = true, opts = {}) {
  const hint = visible ? ollamaHint(s, opts) : null;
  if (!hint) {
    hideHint(el);
    return;
  }
  setStatus(el, hint.state, hint.text);
  if (hint.link) {
    const a = document.createElement("a");
    a.href = OLLAMA_DOWNLOAD_URL;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    a.textContent = "ollama.com/download";
    el.append(a);
  }
  el.hidden = false;
}
// The Models card's own line: it also knows whether the model list could be read (`data` = /api/settings/llm-models).
function renderModelsHint(el, s, data) {
  if (!data) return hideHint(el);
  if (data.reachable) return renderOllamaHint(el, s, true, { here: true });
  if (!s.reachable && s.protocol === "ollama" && isDefaultOllamaUrl(s.url)) {
    if (data.ollama && data.ollama.state === "stopped") return renderOllamaNotRunning(el, startOllama);
    return renderOllamaNotInstalled(el);
  }
  if (s.reachable) {
    // The server answers but the model list does not come back: not a missing install.
    const what = data.protocol === "ollama" ? "Ollama" : "The server";
    setStatus(el, "down", `○ ${what} answers at ${s.url}, but its models cannot be listed. The saved model is kept.`);
  } else {
    return renderOllamaHint(el, s, true, { here: true });
  }
  el.hidden = false;
}
// All areas at once from one llm-status reply. `ui` = the elements and whether each feature is wanted, so the red
// hint only appears where the user turned the feature on (dictation alone never looks broken).
function renderLlmHints(s, ui) {
  if (!s) return;
  if (!ui.polishOn) hideHint(ui.polish);
  else if (ollamaHint(s)) renderOllamaHint(ui.polish, s);
  else {
    setStatus(ui.polish, "ok", `● Model ready at ${s.url} (model ${s.model})`);
    ui.polish.hidden = false;
  }
  renderOllamaHint(ui.cleanup, s, ui.cleanupOn);
  renderOllamaHint(ui.upload, s, ui.uploadOn);
  renderModelsHint(ui.models, s, ui.modelsData);
}
// ── end of Ollama install hint ───────────────────────────────────────

let lastLlmStatus = null;
let lastLlmModels = null;
function refreshLlmHints() {
  renderLlmHints(lastLlmStatus, {
    polish: llmStatus,
    cleanup: cleanupLlmHint,
    upload: uploadLlmHint,
    models: llmModelHint,
    polishOn: polishKeySelect.value !== "",
    cleanupOn: cleanupLevelSelect.value !== "off",
    uploadOn: document.getElementById("upload-cleanup-toggle").checked,
    modelsData: lastLlmModels,
  });
}

async function loadLlmStatus() {
  lastLlmStatus = await api("/api/settings/llm-status");
  refreshLlmHints();
}

// The hints have their own poll, independent of the model list: that one is skipped when its payload is unchanged
// or its card is hidden. Runs while a tab with a hint is open and the page is visible.
setInterval(() => {
  if (document.hidden) return;
  const open = ["tab-settings", "tab-recordings"].some((id) => document.getElementById(id).classList.contains("active"));
  if (open) loadLlmStatus().catch(() => {});
}, 5000);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) loadLlmStatus().catch(() => {});
});

// ── Language model dropdown ──────────────────────────────────────────
const llmModelHint = document.getElementById("llm-model-hint");
const llmSlowHint = document.getElementById("llm-slow-hint");
const llmPullBox = document.getElementById("llm-pull-status");
const llmPullText = document.getElementById("llm-pull-text");
const llmPullProgress = document.getElementById("llm-pull-progress");
const llmPullCancel = document.getElementById("llm-pull-cancel");
const llmPullSelected = document.getElementById("llm-pull-selected");
let llmSavedModel = "";
let llmPullTimer = null;
let llmPullHideTimer = null;
const llmPullConfirm = document.getElementById("llm-pull-confirm");
const llmPullDecline = document.getElementById("llm-pull-decline");

// ── LLM card refresh (pure helpers, run under Node in tests) ─────────
const LLM_REFRESH_MS = 5000;

// Where the model runs, from what Ollama reports for a loaded model (`/api/ps`); otherwise from the hardware.
// Figures Ollama under-reports (`plausible: false`) are never shown as real, and never claim "fully in VRAM".
function llmRunsOn(data) {
  const l = data.loaded;
  if (!l) return { text: data.device === "gpu" ? "Not loaded (will use the GPU if it fits)" : "Not loaded (no CUDA GPU, will use the CPU)", warn: false };
  if (!l.plausible) return { text: l.on_gpu ? "GPU" : "Loaded (placement unknown)", warn: false };
  if (l.ram_gb === 0) return { text: "GPU (fully in VRAM)", warn: false };
  if (l.vram_gb === 0) return { text: "CPU (in RAM)", warn: true };
  return { text: `GPU + CPU (${Math.round((100 * l.vram_gb) / (l.vram_gb + l.ram_gb))}% on the GPU)`, warn: true };
}

// Memory the model needs: Ollama's real split when it is loaded and plausible, else an estimate from the size on disk.
function llmMemory(data, m) {
  if (!data.reachable || data.protocol !== "ollama") return "—";
  const l = data.loaded;
  if (l && l.plausible) {
    const parts = [];
    if (l.vram_gb > 0) parts.push(`${l.vram_gb} GB VRAM`);
    if (l.ram_gb > 0) parts.push(`${l.ram_gb} GB RAM`);
    return parts.join(" + ") || "—";
  }
  if (!m || !m.size_gb) return "—";
  return `~${m.size_gb} GB ${data.device === "gpu" ? "VRAM" : "RAM"} (estimate)`;
}

function llmOptionLabel(m) {
  let label = m.name;
  if (m.recommended_here) label += " — recommended for this PC";
  if (m.installed === false && m.size_gb) label += ` — not installed, ${m.size_gb} GB`;
  else if (m.installed === false) label += " — not installed";
  return label;
}

// What the dropdown's options depend on: a change here (and only here) rebuilds the <select>.
function llmOptionsKey(data) {
  return JSON.stringify([data.reachable, data.protocol, data.selected, data.recommended, data.other, data.servers, data.ollama, data.url, data.roles]);
}

// A model of a saved server other than the one in use: its option value carries the server, `@@["url","model"]`.
const LLM_SERVER_PREFIX = "@@";
function llmServerValue(url, model) {
  return LLM_SERVER_PREFIX + JSON.stringify([url, model]);
}
// The reverse: [url, model], or null for the value of a model on the server in use.
function llmServerChoice(value) {
  if (!value.startsWith(LLM_SERVER_PREFIX)) return null;
  try {
    const [url, model] = JSON.parse(value.slice(LLM_SERVER_PREFIX.length));
    return [url, model];
  } catch {
    return null;
  }
}

// The dropdown as plain data: groups of options. `label: null` = options without a group, `down` = a server that does
// not answer (shown red, its entry cannot be picked). Every saved server except the one in use gets a group of its own;
// the one in use is the main list (recommended and installed models).
function llmOptionGroups(data) {
  const groups = [];
  if (!data.reachable) {
    // Server down (or no model list): show the saved value only, nothing else can break.
    groups.push({ label: null, options: [{ value: data.selected, label: data.selected }] });
  } else {
    if (data.recommended.length) {
      groups.push({
        label: "Recommended",
        options: data.recommended.map((m) => ({ value: m.name, label: llmOptionLabel(m), muted: !m.installed })),
      });
    }
    if (data.other.length) {
      groups.push({
        label: data.protocol === "ollama" ? "Other installed models" : "Models on this server",
        options: data.other.map((m) => ({ value: m.name, label: m.installed === false ? `${m.name} — not installed` : m.name })),
      });
    }
  }
  const ollama = data.ollama;
  if (ollama && !ollama.active) {
    // Not red when it does not answer: it is simply not installed yet.
    if (!ollama.reachable) {
      const stopped = ollama.state === "stopped";
      groups.push({
        label: stopped ? "Ollama — installed, not running" : "Ollama — not installed yet",
        options: [
          {
            value: "",
            label: stopped ? "Start Ollama below to use models on this PC" : "Install Ollama (ollama.com) to use models on this PC",
            disabled: true,
          },
        ],
      });
    } else {
      groups.push({
        label: "Ollama",
        options: ollama.models.length
          ? ollama.models.map((m) => ({ value: llmServerValue(ollama.url, m.name), label: m.name }))
          : [{ value: "", label: "No models installed yet", disabled: true }],
      });
    }
  }
  for (const server of data.servers || []) {
    if (server.active) continue;
    if (!server.reachable) {
      groups.push({
        label: `${server.name} — not answering`,
        down: true,
        options: [{ value: "", label: `No answer: ${server.error || "unknown error"}`, disabled: true, down: true }],
      });
    } else {
      groups.push({
        label: server.name,
        options: server.models.length
          ? server.models.map((m) => ({ value: llmServerValue(server.url, m.name), label: m.name }))
          : [{ value: "", label: "No models listed", disabled: true }],
      });
    }
  }
  return groups;
}

// Models per task (Advanced). The value of the saved fast model in its dropdown, "" when none is picked.
function llmFastValue(data) {
  const fast = data.roles && data.roles.fast;
  return fast ? llmServerValue(fast.url.replace(/\/+$/, ""), fast.model) : "";
}

// The fast model's dropdown: the main model's list, with every option naming its server (the fast model may sit on
// another server than the main one). A model that is not installed cannot be picked here; nothing downloads.
function llmFastOptionGroups(data) {
  const mainUrl = String(data.url || "").replace(/\/+$/, "");
  const mainName = data.roles.main_server; // named by the server, the same rule as every other server name
  const groups = llmOptionGroups(data).map((g) => {
    const own = g.options.some((o) => o.value && !llmServerChoice(o.value));
    return {
      ...g,
      label: own ? (g.label ? `${mainName} — ${g.label}` : mainName) : g.label,
      options: g.options.map((o) =>
        o.value && !llmServerChoice(o.value)
          ? { ...o, value: llmServerValue(mainUrl, o.value), disabled: Boolean(o.disabled || o.muted) }
          : o,
      ),
    };
  });
  const fast = data.roles && data.roles.fast;
  const value = llmFastValue(data);
  if (!fast) {
    groups.unshift({ label: null, options: [{ value: "", label: "Choose a fast model", disabled: true }] });
  } else if (!groups.some((g) => g.options.some((o) => o.value === value))) {
    // Its server does not list it now (down, or removed): keep showing the saved choice.
    groups.unshift({ label: fast.server, options: [{ value, label: fast.model }] });
  }
  return groups;
}

// What the main model is used for, for the overview: everything unless per-task models are on.
function llmMainUsedFor(data) {
  const roles = data.roles;
  if (!roles || !roles.enabled || !roles.fast) return "Cleanup, Commands, upload cleanup, extensions";
  const main = roles.tasks.filter((t) => t.role === "main").map((t) => t.label);
  return [...main, "extensions"].join(", ");
}

// Refreshes the card while it is on screen and the page is visible. `fetchData()` returns the models payload,
// `render(data, rebuildOptions)` draws it. Nothing is drawn when the payload did not change, and the options are
// rebuilt only when they changed (an open dropdown stays open); `force` (after a save or a pull) always draws.
function createLlmRefresher({ fetchData, render, isActive, schedule, cancel }) {
  let timer = null;
  let started = false;
  let lastData = null;
  let lastOptions = null;
  async function refresh(force = false) {
    let data;
    try {
      data = await fetchData();
    } catch {
      return false;
    }
    const snapshot = JSON.stringify(data);
    if (!force && snapshot === lastData) return false;
    const options = llmOptionsKey(data);
    render(data, force || options !== lastOptions);
    lastData = snapshot;
    lastOptions = options;
    return true;
  }
  function tick() {
    if (isActive()) refresh();
  }
  return {
    refresh,
    start() {
      started = true;
      if (timer === null) timer = schedule(tick, LLM_REFRESH_MS);
    },
    stop() {
      if (timer !== null) cancel(timer);
      timer = null;
    },
    get started() {
      return started;
    },
    get running() {
      return timer !== null;
    },
    // The page became visible again (or the card was opened): refresh once.
    wake() {
      tick();
    },
  };
}
// ── end of LLM card refresh ──────────────────────────────────────────

function renderLlmOverview(data, m) {
  const installed = !m || m.installed === null ? (data.reachable ? "Not in the server's list" : "Unknown (server not reachable)") : m.installed ? "Yes" : "No";
  const size = m && m.size_gb ? `${m.size_gb} GB` : "Unknown";
  const runs = llmRunsOn(data);
  const rows = [
    ["Model", escapeHtml(data.selected)],
    ["Size on disk", size],
    ["Installed", installed],
    ["Runs on", `<span class="llm-runs-on"></span>`],
    ["Memory", llmMemory(data, m)],
    ["Used for", escapeHtml(llmMainUsedFor(data))],
  ];
  document.getElementById("llm-overview-grid").innerHTML = rows
    .map(([label, value]) => `<div class="overview-row"><span class="overview-label">${label}</span><span class="overview-value">${value}</span></div>`)
    .join("");
  setStatus(document.querySelector("#llm-overview-grid .llm-runs-on"), runs.warn ? "warn" : undefined, runs.text);
}

// Fills a model dropdown with option groups (`llmOptionGroups`).
function fillLlmSelect(select, groups) {
  select.replaceChildren();
  for (const group of groups) {
    const parent = group.label === null ? select : document.createElement("optgroup");
    if (group.label !== null) {
      parent.label = group.label;
      if (group.down) setStatus(parent, "down"); // red through the one helper; the text stays
      parent.disabled = Boolean(group.down);
      select.append(parent);
    }
    for (const o of group.options) {
      const opt = new Option(o.label, o.value);
      if (o.muted) opt.style.color = "var(--text-faint)";
      if (o.down) setStatus(opt, "down");
      opt.disabled = Boolean(o.disabled);
      parent.append(opt);
    }
  }
}

// ── Models per task: the Advanced section ──
const llmModelTitle = document.getElementById("llm-model-title");
const llmPerTaskToggle = document.getElementById("llm-per-task-toggle");
const llmRolesDetails = document.getElementById("llm-roles-details");
const llmFastSelect = document.getElementById("llm-fast-select");
const llmFastStatus = document.getElementById("llm-fast-status");
const llmTaskRoles = document.getElementById("llm-task-roles");
const llmRolesError = document.getElementById("llm-roles-error");

function renderLlmRoles(data, rebuildOptions) {
  const roles = data.roles;
  if (!roles) return;
  llmPerTaskToggle.checked = roles.enabled;
  llmRolesDetails.hidden = !roles.enabled;
  llmModelTitle.textContent = roles.enabled ? "Main model" : "Language model (LLM)";
  if (!roles.enabled) return;
  if (rebuildOptions) {
    fillLlmSelect(llmFastSelect, llmFastOptionGroups(data));
    llmFastSelect.value = llmFastValue(data);
  }
  if (!roles.fast) setStatus(llmFastStatus, "warn", "No fast model picked yet: the main model does its tasks.");
  else setStatus(llmFastStatus, undefined, `Fast model: ${roles.fast.model} on ${roles.fast.server}`);
  if (!rebuildOptions) return; // the task selects change only with the roles: an open one stays open
  llmTaskRoles.replaceChildren();
  for (const task of roles.tasks) {
    const row = document.createElement("div");
    row.className = "overview-row";
    const label = document.createElement("span");
    label.className = "overview-label";
    label.textContent = task.label;
    const select = document.createElement("select");
    select.className = "select-input";
    select.setAttribute("aria-label", `Model for ${task.label}`);
    select.append(new Option("Fast model", "fast"), new Option("Main model", "main"));
    select.value = task.role;
    select.addEventListener("change", () => saveLlmTaskRole(task.id, select.value));
    const value = document.createElement("span");
    value.className = "overview-value";
    value.append(select);
    row.append(label, value);
    llmTaskRoles.append(row);
  }
}

// Posts one change of the Advanced section and redraws the card. A failure is shown on a line of its own, outside
// the details (they may be hidden) and never touched by the redraw, until the next change.
async function saveLlmRoles(url, body) {
  llmRolesError.hidden = true;
  try {
    const resp = await postSetting(url, body);
    const data = await resp.json();
    if (data.error) {
      setStatus(llmRolesError, "down", data.error);
      llmRolesError.hidden = false;
    }
  } catch {
    setStatus(llmRolesError, "down", "The dashboard could not reach the app. Try again.");
    llmRolesError.hidden = false;
  }
  await loadLlmModels();
}

function saveLlmTaskRole(task, role) {
  return saveLlmRoles("/api/settings/llm-task-role", { task, role });
}

llmPerTaskToggle.addEventListener("change", () =>
  saveLlmRoles("/api/settings/llm-per-task", { enabled: llmPerTaskToggle.checked }),
);

llmFastSelect.addEventListener("change", () => {
  const choice = llmServerChoice(llmFastSelect.value);
  if (choice) saveLlmRoles("/api/settings/llm-select", { url: choice[0], model: choice[1], role: "fast" });
});
// ── end of the Advanced section ──

function renderLlmModels(data, rebuildOptions) {
  llmSavedModel = data.selected;
  lastLlmModels = data;
  refreshLlmHints();
  renderLlmServers(data.servers || [], data.ollama || null);
  llmSlowHint.hidden = !data.slow_hint;
  renderLlmRoles(data, rebuildOptions);
  if (rebuildOptions) {
    fillLlmSelect(llmModelSelect, llmOptionGroups(data));
    llmModelSelect.value = data.selected;
  }
  if (!data.reachable) {
    llmPullSelected.hidden = true;
    renderLlmOverview(data, null);
    return;
  }
  const selectedModel = [...data.recommended, ...data.other].find((m) => m.name === data.selected) || null;
  renderLlmOverview(data, selectedModel);
  const selectedMissing = Boolean(selectedModel) && selectedModel.installed === false && data.protocol === "ollama";
  llmPullSelected.hidden = !selectedMissing || llmModelSelect.disabled;
  llmPullSelected.textContent = `Download ${data.selected}`;
  llmPullSelected.dataset.sizeGb = selectedModel && selectedModel.size_gb ? selectedModel.size_gb : "";
  llmModelSelect.dataset.notInstalled = JSON.stringify(
    Object.fromEntries(data.recommended.filter((m) => !m.installed).map((m) => [m.name, m.size_gb])),
  );
}

// ── Custom servers ───────────────────────────────────────────────────
const llmServersList = document.getElementById("llm-servers-list");
const llmServerUrl = document.getElementById("llm-server-url");
const llmServerKey = document.getElementById("llm-server-key");
const llmServerName = document.getElementById("llm-server-name");
const llmServerAdd = document.getElementById("llm-server-add");
const llmServerStatus = document.getElementById("llm-server-status");

// The saved servers with their state; Remove asks twice (no browser dialog): the first click arms it.
function renderLlmServers(servers, ollama) {
  llmServersList.replaceChildren();
  if (ollama) llmServersList.append(ollamaRow(ollama));
  for (const server of servers) {
    const row = document.createElement("div");
    row.className = "overview-row";
    const label = document.createElement("span");
    label.className = "overview-label";
    label.textContent = `${server.name} (${server.protocol === "ollama" ? "Ollama" : "OpenAI-compatible"})`;
    const value = document.createElement("span");
    value.className = "overview-value";
    const state = document.createElement("span");
    const count = server.models.length;
    if (server.reachable) setStatus(state, "ok", `● ${server.url} · ${count} model${count === 1 ? "" : "s"}`);
    else setStatus(state, "down", `○ ${server.url} · not answering: ${server.error || "unknown error"}`);
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "btn btn-ghost btn-sm";
    remove.textContent = "Remove";
    remove.addEventListener("click", () => removeLlmServer(server.url, remove));
    value.append(state, " ", remove);
    row.append(label, value);
    llmServersList.append(row);
  }
  llmServersList.style.display = servers.length || ollama ? "" : "none";
}

// The fixed Ollama row: no Remove, and never red - "not installed yet" explains itself and links the install page.
function ollamaRow(ollama) {
  const row = document.createElement("div");
  row.className = "overview-row";
  const label = document.createElement("span");
  label.className = "overview-label";
  label.textContent = "Ollama (this PC)";
  const value = document.createElement("span");
  value.className = "overview-value";
  const state = document.createElement("span");
  if (ollama.reachable) {
    const count = ollama.models.length;
    setStatus(state, "ok", `● ${ollama.url} · ${count} model${count === 1 ? "" : "s"}`);
  } else if (ollama.state === "stopped") {
    renderOllamaNotRunning(state, startOllama);
  } else {
    renderOllamaNotInstalled(state);
  }
  value.append(state);
  row.append(label, value);
  return row;
}

// Starts the installed Ollama, waits for it on the server side (about 15 s), then reloads the model list.
async function startOllama(button) {
  button.disabled = true;
  button.textContent = "Starting Ollama...";
  try {
    const resp = await postSetting("/api/settings/ollama-start", {});
    const data = await resp.json();
    if (data.error) setStatus(llmServerStatus, "down", data.error);
    else if (!data.running) setStatus(llmServerStatus, "warn", data.hint);
    else setStatus(llmServerStatus, "ok", "Ollama is running.");
  } catch {
    setStatus(llmServerStatus, "down", "The dashboard could not reach the app. Try again.");
  }
  await loadLlmModels();
  loadLlmStatus();
}

let removeArmed = null;
async function removeLlmServer(url, button) {
  if (removeArmed !== button) {
    removeArmed = button;
    button.textContent = "Click again to remove";
    setTimeout(() => {
      if (removeArmed === button) removeArmed = null;
      button.textContent = "Remove";
    }, 4000);
    return;
  }
  removeArmed = null;
  const resp = await fetch("/api/settings/llm-servers", {
    method: "DELETE",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ url }),
  });
  const data = await resp.json();
  if (data.error) setStatus(llmServerStatus, "down", data.error);
  await loadLlmModels();
}

llmServerAdd.addEventListener("click", async () => {
  const url = llmServerUrl.value.trim();
  if (!url) {
    setStatus(llmServerStatus, "down", "Enter the server address with its port, e.g. http://127.0.0.1:8081");
    return;
  }
  llmServerAdd.disabled = true;
  setStatus(llmServerStatus, undefined, "Looking for a model server...");
  try {
    const resp = await postSetting("/api/settings/llm-servers", {
      url,
      api_key: llmServerKey.value,
      name: llmServerName.value,
    });
    const data = await resp.json();
    if (data.error) {
      setStatus(llmServerStatus, "down", data.error);
      return;
    }
    const kind = data.server.protocol === "ollama" ? "Ollama" : "OpenAI-compatible";
    setStatus(llmServerStatus, "ok", `Saved ${data.server.name} (${kind}). Its models are in the list above.`);
    llmServerUrl.value = llmServerKey.value = llmServerName.value = "";
    await loadLlmModels();
  } catch {
    setStatus(llmServerStatus, "down", "The dashboard could not reach the app. Try again.");
  } finally {
    llmServerAdd.disabled = false;
  }
});
// ── end of custom servers ────────────────────────────────────────────

const llmRefresher = createLlmRefresher({
  fetchData: () => api("/api/settings/llm-models"),
  render: renderLlmModels,
  // On screen: the Settings tab is open, the page is visible and the dropdown is laid out (its Models page is open).
  isActive: () =>
    !document.hidden && document.getElementById("tab-settings").classList.contains("active") && llmModelSelect.offsetParent !== null,
  schedule: (fn, ms) => setInterval(fn, ms),
  cancel: (t) => clearInterval(t),
});

// The Models page opens: refresh at once, the list may have changed while it was out of sight.
onSettingsPageOpen((id) => {
  if (id === "settings-card-models") llmRefresher.wake();
});

// Draws the card now, whatever changed (after a save, a pull, or when the tab opens).
async function loadLlmModels() {
  await llmRefresher.refresh(true);
  llmRefresher.start();
}

document.addEventListener("visibilitychange", () => {
  // No polling while the page is hidden; one refresh as soon as it is visible again.
  if (document.hidden) {
    llmRefresher.stop();
  } else if (llmRefresher.started) {
    llmRefresher.start();
    llmRefresher.wake();
  }
});

async function saveLlmModel(name) {
  const resp = await postSetting("/api/settings/llm-model", { model: name });
  const s = await resp.json();
  if (s.error) {
    showLlmPull(s.error, null, false, "down");
    hideLlmPullLater();
  }
  llmSavedModel = s.llm_model;
  await loadLlmModels();
  loadLlmStatus();
}

// The pull box is the card's one status line for a download: its progress, its result, a refusal, and the
// "Download it now?" question (`confirm` shows the two buttons).
function showLlmPull(text, pct, busy, state, confirm = false) {
  llmPullBox.style.display = "flex";
  setStatus(llmPullText, state, text);
  llmPullProgress.hidden = pct === null;
  if (pct !== null) llmPullProgress.value = pct;
  llmPullCancel.hidden = !busy;
  llmPullConfirm.hidden = !confirm;
  llmPullDecline.hidden = !confirm;
}

function hideLlmPullLater() {
  clearTimeout(llmPullHideTimer);
  llmPullHideTimer = setTimeout(() => {
    if (!llmPullTimer) llmPullBox.style.display = "none"; // a pull started meanwhile keeps its box
  }, 5000);
}

function pollLlmPull() {
  clearInterval(llmPullTimer);
  clearTimeout(llmPullHideTimer);
  llmPullTimer = setInterval(async () => {
    let p;
    try {
      p = await api("/api/settings/llm-pull");
    } catch {
      return;
    }
    if (p.status === "pulling") {
      const pct = p.total ? Math.round((p.completed / p.total) * 100) : null;
      showLlmPull(`Downloading ${p.model}: ${p.detail}${pct === null ? "" : ` ${pct}%`}`, pct, true);
      return;
    }
    clearInterval(llmPullTimer);
    llmPullTimer = null;
    llmModelSelect.disabled = false;
    if (p.status === "done") {
      showLlmPull(`${p.model} downloaded.`, null, false, "ok");
      await saveLlmModel(p.model); // selected only now that the pull succeeded
    } else if (p.status === "cancelled") {
      showLlmPull("Download cancelled.", null, false);
      await loadLlmModels();
    } else if (p.status === "error") {
      showLlmPull(`Download failed: ${p.error || "unknown error"}`, null, false, "down");
      await loadLlmModels();
    }
    hideLlmPullLater();
  }, 1000);
}

// Asks in the card, then downloads `name` through Ollama; the model is selected only after the pull succeeded.
let llmPullAsked = null;
function startLlmPull(name, sizeGb) {
  const size = sizeGb ? ` (${sizeGb} GB)` : "";
  llmPullAsked = name;
  clearTimeout(llmPullHideTimer);
  showLlmPull(`${name} is not installed. Download it now${size} through Ollama?`, null, false, "warn", true);
}

async function confirmLlmPull() {
  const name = llmPullAsked;
  llmPullAsked = null;
  if (!name) return;
  let p;
  try {
    const resp = await postSetting("/api/settings/llm-pull", { model: name });
    p = await resp.json();
  } catch {
    showLlmPull("The dashboard could not reach the app. Try again.", null, false, "down");
    return;
  }
  if (p.error && p.status !== "pulling") {
    showLlmPull(p.error, null, false, "down");
    return;
  }
  llmModelSelect.disabled = true;
  llmPullSelected.hidden = true;
  showLlmPull(`Downloading ${name}...`, null, true);
  pollLlmPull();
}

function declineLlmPull() {
  llmPullAsked = null;
  llmPullBox.style.display = "none";
}

// Picking another model drops an open download question and an old result line; a running pull keeps its box.
function dismissLlmPullBox() {
  if (llmPullTimer) return;
  declineLlmPull();
}
llmPullConfirm.addEventListener("click", confirmLlmPull);
llmPullDecline.addEventListener("click", declineLlmPull);

// A model of another saved server: that server and the model become the one in use.
async function selectServerModel(url, model) {
  const resp = await postSetting("/api/settings/llm-select", { url, model });
  const s = await resp.json();
  if (s.error) setStatus(llmServerStatus, "down", s.error);
  await loadLlmModels();
  loadLlmStatus();
}

llmModelSelect.addEventListener("change", async () => {
  const name = llmModelSelect.value;
  dismissLlmPullBox();
  const choice = llmServerChoice(name);
  if (choice) {
    llmModelSelect.value = llmSavedModel; // until the switch is saved
    await selectServerModel(choice[0], choice[1]);
    return;
  }
  const missing = JSON.parse(llmModelSelect.dataset.notInstalled || "{}");
  if (!(name in missing)) {
    await saveLlmModel(name);
    return;
  }
  llmModelSelect.value = llmSavedModel; // the old model stays selected until the pull succeeded
  startLlmPull(name, missing[name]);
});
// The saved model itself can be missing (a fresh Ollama): selecting it again fires no change, so it has a button.
llmPullSelected.addEventListener("click", () => startLlmPull(llmSavedModel, Number(llmPullSelected.dataset.sizeGb) || null));
llmPullCancel.addEventListener("click", () => fetch("/api/settings/llm-pull", { method: "DELETE" }));

// ── Speech model download ───────────────────────────────────────────
// Nothing is downloaded until the user clicks Download. The first-run setup's model step and Settings > Models show
// the same box (GET / POST /api/models/download): the hardware found, where the model runs, its size, and the
// download's progress. A failed download offers Retry and says when the PC seems to be offline.
const MODEL_DOWNLOAD_POLL_MS = 1000;
const MODEL_DOWNLOAD_RETRY_MAX_MS = 10000; // a failed poll during a download is retried, slower each time up to this
const MODEL_HARDWARE_NAMES = { gpu: "NVIDIA GPU", cpu: "CPU only (no NVIDIA GPU found)" };

function describeModelRuntime(d) {
  if (d.runs === "custom") return "Your own server recognises the speech, so there is nothing to download here.";
  if (d.runs === "no_server") {
    return `${d.name} needs a GPU server, and none is answering. To dictate on this PC's processor, ` +
      "set Compute Device to CPU under Settings > Advanced, then restart NexusVox.";
  }
  // Docker is named only on a PC that can use it (a source install with an NVIDIA GPU).
  const server = d.docker_possible ? "its Docker container" : "a GPU server";
  if (d.runs === "docker" && !d.backup) {
    return `${d.name} runs in ${server} on the GPU, which fetches the model itself. Nothing to download here.`;
  }
  if (d.backup) {
    return `${d.name} runs in ${server} on the GPU. While that is not running, NexusVox ` +
      `transcribes on the processor with a copy of the model on this PC: a one-time download of ${d.size} from Hugging Face.`;
  }
  return `${d.name} runs on this PC's processor. It needs a one-time download of ${d.size} from Hugging Face. ` +
    "Nothing is downloaded until you click Download.";
}

function describeModelDownload(d) {
  if (d.state === "missing") {
    return { state: "warn", text: d.backup
      ? `○ Not downloaded yet. Until it is, dictation needs ${d.docker_possible ? "the Docker container" : "the GPU server"}.`
      : "○ Not downloaded yet. Dictation works once it is downloaded." };
  }
  if (d.state === "downloading") {
    return { state: "", text: describeModelProgress(`Downloading ${d.name}...`, d) };
  }
  if (d.state === "ready") return { state: "ok", text: `● ${d.name} is on this PC.` };
  if (d.state === "error") return { state: "down", text: "✕ " + (d.error || "The download failed.") };
  return null; // "none": nothing to download here
}

// How fast bytes (per second) arrive: "14.9 MB/s", "312 kB/s", "0.5 kB/s".
function describeSpeed(bytes) {
  if (bytes >= 1e6) return `${(bytes / 1e6).toFixed(1)} MB/s`;
  return `${(bytes / 1e3).toFixed(bytes >= 1e4 ? 0 : 1)} kB/s`;
}

// What a running download says, after `title`: "Downloading Parakeet Ultra... 64% · 418 of 652 MB · 14.9 MB/s". The
// figures are those of the app (`figures` in transcription/model_download.py); what is not known is left out.
function describeModelFigures(title, d) {
  if (d.phase === "checking") return "Checking the files...";
  if (d.phase === "loading") return "Loading the model...";
  const figures = [];
  if (d.progress) figures.push(`${d.progress}%`);
  if (d.downloaded_mb && d.total_mb) figures.push(`${d.downloaded_mb} of ${d.total_mb} MB`);
  else if (d.downloaded_mb) figures.push(d.progress ? `${d.downloaded_mb} MB` : `${d.downloaded_mb} MB so far`);
  if (d.speed && !d.stalled) figures.push(describeSpeed(d.speed));
  return title + (figures.length ? " " + figures.join(" · ") : "");
}

// What a download says while nothing arrives, "" otherwise.
function describeModelStall(d) {
  return d.stalled ? "Still trying, the connection is slow right now." : "";
}

// Both in one line.
function describeModelProgress(title, d) {
  const line = describeModelFigures(title, d);
  const stall = describeModelStall(d);
  return stall ? `${line}${line.endsWith(".") ? "" : "."} ${stall}` : line;
}

// "Downloading Parakeet v3... 40% · 268 of 670 MB" for a move to another model (`state` downloading or switching), "" for none.
function describeModelMove(m) {
  if (m.state === "switching") return `Switching to ${m.name}...`;
  if (m.state !== "downloading") return "";
  return describeModelProgress(`Downloading ${m.name}...`, m);
}

// The way out when the active model cannot be fetched (`way_out` of a download box or a card, null for none): the
// model to use instead, in one click. `button` is null while it is on its way; `status` is its progress, or why that failed.
function describeModelWayOut(w) {
  if (!w) return null;
  const moving = describeModelMove(w);
  if (moving) return { button: null, status: { state: "", text: moving } };
  return {
    button: `Use ${w.name} instead` + (w.downloaded || !w.size ? "" : ` (${w.size} download)`),
    status: w.state === "error" ? { state: "down", text: `✕ ${w.name}: ${w.error || "That did not work."}` } : null,
  };
}

// The click on it: the app downloads the model if need be and switches to it, also when this page is closed.
async function moveToModel(id) {
  const answer = await postSetting("/api/models/move", { model: id }).then((r) => r.json());
  if (answer.refused) throw new Error(answer.refused);
}

// Builds the box inside `host`; `onChange(d)` runs when the state changes (for example once the download is done).
function mountModelDownload(host, onChange = () => {}) {
  const add = (tag, className) => {
    const el = document.createElement(tag);
    el.className = className;
    host.append(el);
    return el;
  };
  const hardware = add("p", "settings-hint model-download-hardware");
  const runtime = add("p", "settings-hint model-download-text");
  const status = add("p", "status-line");
  status.setAttribute("role", "status");
  const bar = add("progress", "model-download-progress");
  bar.max = 100;
  bar.setAttribute("aria-label", "Download progress");
  const button = add("button", "btn btn-primary btn-sm model-download-button");
  button.type = "button";
  const wayOutStatus = add("p", "status-line");
  wayOutStatus.setAttribute("role", "status");
  const wayOutButton = add("button", "btn btn-ghost btn-sm");
  wayOutButton.type = "button";
  let wayOut = null; // the model the button moves to
  host.hidden = true; // until the first answer
  let timer = null;
  let lastState = null;
  let run = 0; // bumped by every refresh: only the newest one schedules the next poll, so no two chains run
  let failures = 0; // polls in a row that could not reach the app

  function render(d) {
    host.hidden = false;
    hardware.textContent = "Hardware found: " + (MODEL_HARDWARE_NAMES[d.hardware] || d.hardware);
    runtime.textContent = describeModelRuntime(d);
    const line = describeModelDownload(d);
    status.hidden = !line;
    if (line) setStatus(status, line.state, line.text);
    wayOut = d.way_out || null;
    const out = describeModelWayOut(wayOut);
    const moving = Boolean(out) && !out.button;
    const progress = moving ? wayOut.progress : d.progress;
    bar.hidden = d.state !== "downloading" && !moving;
    if (!progress) bar.removeAttribute("value"); // a moving bar, never one stuck at 0%
    else bar.value = progress;
    button.hidden = moving || (d.state !== "missing" && d.state !== "error");
    button.disabled = false;
    wayOutStatus.hidden = !out || !out.status;
    if (out && out.status) setStatus(wayOutStatus, out.status.state, out.status.text);
    wayOutButton.hidden = !out || moving;
    wayOutButton.disabled = false;
    if (out && out.button) wayOutButton.textContent = out.button;
    button.textContent = d.state === "error" ? "Retry" : `Download${d.size ? ` (${d.size})` : ""}`;
  }

  function showFailure(text) {
    host.hidden = false;
    status.hidden = false;
    setStatus(status, "down", "✕ " + text);
    button.disabled = false;
  }

  async function refresh() {
    const mine = ++run;
    clearTimeout(timer);
    let d;
    try {
      d = await fetch("/api/models/download").then((r) => r.json());
    } catch (err) {
      if (mine !== run) return;
      showFailure("The dashboard could not reach the app.");
      // The download goes on in the app: keep asking, so the bar resumes and the box still turns ready.
      if (lastState === "downloading") {
        failures++;
        timer = setTimeout(refresh, Math.min(MODEL_DOWNLOAD_POLL_MS * 2 ** failures, MODEL_DOWNLOAD_RETRY_MAX_MS));
      }
      return;
    }
    if (mine !== run) return; // a newer refresh started meanwhile and schedules the polls
    failures = 0;
    clearTimeout(timer);
    render(d);
    const moving = wayOut !== null && describeModelMove(wayOut) !== "";
    if (d.state === "downloading" || moving) timer = setTimeout(refresh, MODEL_DOWNLOAD_POLL_MS);
    const state = moving ? "downloading" : d.state;
    const changed = lastState !== null && lastState !== state;
    lastState = state;
    if (changed) onChange(d);
  }

  button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      const d = await postSetting("/api/models/download", {}).then((r) => r.json());
      if (d.refused) {
        render(d);
        showFailure(d.refused);
        return;
      }
    } catch (err) {
      showFailure("The dashboard could not reach the app.");
      return;
    }
    refresh();
  });

  wayOutButton.addEventListener("click", async () => {
    if (!wayOut) return;
    wayOutButton.disabled = true;
    try {
      await moveToModel(wayOut.model);
    } catch (err) {
      wayOutStatus.hidden = false;
      setStatus(wayOutStatus, "down", "✕ " + err.message);
      wayOutButton.disabled = false;
      return;
    }
    refresh();
  });

  return { refresh };
}

// One line of a card's (i), into `el`. "NexusVox Pro" in a speaker line links to Pro's own tab when the Pro extension
// has one (`proTab`, the panel id from the row); without it the words stay plain text, never a link to the web.
function fillInfoLine(el, line, proTab) {
  const words = "NexusVox Pro";
  const at = proTab ? line.indexOf(words) : -1;
  if (at < 0) {
    el.textContent = line;
    return;
  }
  const link = document.createElement("a");
  link.href = `#ext-${proTab}`;
  link.className = "info-tip-link";
  link.textContent = words;
  link.addEventListener("click", (e) => {
    e.preventDefault();
    goToTab(`ext-${proTab}`);
  });
  el.replaceChildren(line.slice(0, at), link, line.slice(at + words.length));
}

// How often the cards look again while a Delete is off for a reason that passes (ms).
const MODEL_DELETE_RECHECK_MS = 3000;

// ── Model cards (Settings > Models) ─────────────────────────────────
// Under the "Speech model" list, the cards of the model chosen there (GET /api/models/downloads, one row per model with
// its `kind`): both Parakeet models side by side, the recommended one first, so the user can compare and switch; or
// Whisper's card; or the custom server's. A card has its name, a badge (Parakeet only), its state and one sentence;
// the rest (where it runs, speakers, sizes) is behind its (i). A Parakeet model that is not active can be downloaded
// while the active one keeps dictating (POST /api/models/download with its id) and then be switched to with "Use this
// model". The custom server has nothing to download or delete: its card says where it is and whether it answers.

// "about 640 MB" for the bytes a downloaded model takes on disk.
function describeModelDiskSize(bytes) {
  return bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB` : `${Math.max(1, Math.round(bytes / 1e6))} MB`;
}

// Which rows get a card: those of the kind of the model `chosen` in the list (the model in use, or the one a switch
// goes to), else of the model in use. Both Parakeet models come together; Whisper and the custom server alone.
function shownModelCards(rows, chosen) {
  const kind = (d) => d.kind || "parakeet";
  const pick = rows.find((d) => d.id === chosen) || rows.find((d) => d.active);
  return pick ? rows.filter((d) => kind(d) === kind(pick)) : rows.filter((d) => kind(d) === "parakeet");
}

// The custom server's card: its address and whether it answers (`answers`, asked only while it is the model in use).
function describeCustomServerCard(d) {
  let state = { state: "", text: "" };
  let problem = null;
  if (!d.server_url) {
    state = { state: "down", text: "No address" };
    problem = { state: "down", text: "✕ Add the server's address as url under [inference.custom] in config.toml." };
  } else if (d.answers === true) {
    state = { state: "ok", text: "Answers" };
  } else if (d.answers === false) {
    state = { state: "down", text: "Not answering" };
    problem = { state: "down", text: "✕ The server does not answer. Check that it is running at this address." };
  }
  if (d.active) state = { state: state.state, text: state.text ? `In use · ${state.text}` : "In use" };
  return {
    badge: "",
    summary: d.server_url ? `Your own server at ${d.server_url}` : "No server address set yet.",
    state,
    problem,
    details: [
      "Your own server recognises the speech, so nothing is downloaded to this PC.",
      "Audio leaves this PC when the server runs on another computer.",
    ],
    action: null,
    use: false,
    remove: { show: false, blocked: "", label: "Delete", ask: "" },
    wayOut: null,
  };
}

// What a card says about row `d` of /api/models/downloads. On the card itself: `badge` ("Recommended" or the other
// model's own word; none for Whisper), `summary` (one sentence), `state` ({state, text}: In use, On this PC, Not downloaded, progress),
// `problem` (what the user must act on, one sentence, or null), `action` (a "download" button with its label, or
// null), `wayOut` (the model to use instead when this one cannot be fetched: `describeModelWayOut`), `use` (whether "Use this model" shows: the model is not active, and a switch to it would work now) and
// `remove` (the Delete button: whether it shows, why it is off (`blocked`, "" when it works), what it says and what
// the confirmation asks). Behind the (i): `details` (where it runs, the CPU copy, speakers, the size on disk).
// "Docker" and "container" are written only for a PC that can use Docker (`docker_possible`).
function describeModelCard(d) {
  if (d.kind === "custom") return describeCustomServerCard(d);
  const parakeet = !d.kind || d.kind === "parakeet";
  const docker = Boolean(d.docker_possible);
  const details = [];
  if (d.runs === "docker") {
    details.push(docker ? "Runs in its Docker container on the GPU." : "Runs on a GPU server.");
    if (d.backup) {
      details.push((docker ? "While the container is not running" : "While the server is not answering") +
        ` NexusVox transcribes on the processor with a copy of the model on this PC (optional, ${d.size} from Hugging Face).`);
    }
  } else if (d.runs === "no_server") {
    details.push("Needs a GPU server.");
  } else if (!parakeet) {
    details.push("Runs on this PC's processor (CPU), inside NexusVox.");
  } else if (d.optional_container && docker) {
    details.push("Runs on this PC's processor (CPU), or on the GPU while its own Docker container runs (optional, " +
      "once you have built it).");
  } else {
    details.push("Runs on this PC's processor (CPU).");
  }
  details.push(...(d.speaker_lines || []));
  details.push(d.disk_bytes > 0
    ? `The copy on this PC takes ${describeModelDiskSize(d.disk_bytes)}.`
    : d.size ? `Download size: ${d.size}.` : "");
  let state;
  if (d.state === "downloading") {
    state = { state: "", text: describeModelFigures("Downloading...", d) };
  } else if (d.state === "error") {
    state = { state: "down", text: "Download failed" };
  } else if (d.runs === "no_server") {
    state = { state: "down", text: "Not working" };
  } else if (d.active && (d.state !== "missing" || d.backup)) {
    state = { state: "ok", text: "In use" };
  } else if (d.state === "ready") {
    state = { state: "ok", text: "On this PC" };
  } else if (d.state === "missing" && !d.backup) {
    state = { state: "", text: "Not downloaded" };
  } else {
    state = { state: "", text: "Ready to use" }; // runs on its server, or in a container: the CPU copy is optional
  }
  // The model in use says so whatever its download or server is doing: dictation may work all the while.
  if (d.active && state.text !== "In use") state = { state: state.state, text: `In use · ${state.text}` };
  let problem = null;
  if (d.state === "downloading" && d.stalled) {
    problem = { state: "", text: describeModelStall(d) };
  } else if (d.state === "error") {
    problem = { state: "down", text: "✕ " + (d.error || "The download failed.") };
  } else if (d.runs === "no_server") {
    problem = { state: "down", text: "✕ No GPU server is answering. Set Compute Device to CPU under Settings > " +
      "Advanced, then restart NexusVox." };
  } else if (d.container_error) {
    problem = { state: "down", text: `✕ Its Docker container could not get ready and was stopped: ${d.container_error}.` };
  } else if (d.active && d.state === "missing" && !d.backup) {
    problem = { state: "warn", text: "Download it, then dictation works." }; // only the active model's absence matters
  }
  const wayOut = describeModelWayOut(d.way_out);
  let action = null;
  if (wayOut && !wayOut.button) action = null; // the app is on its way to the other model
  else if (d.state === "missing") action = { kind: "download", label: "Download" };
  else if (d.state === "error") action = { kind: "download", label: "Retry" };
  // A model chosen in the list that had to be downloaded first is switched to here, once it is on this PC.
  const use = !d.active && d.state !== "downloading" &&
    (d.state === "ready" || d.state === "none" || Boolean(d.backup));
  const freed = describeModelDiskSize(d.disk_bytes || 0);
  const remove = {
    // Whatever is on disk can go, also a copy that is not complete (half deleted, a download that broke off).
    show: d.state !== "downloading" && d.state !== "none" && d.disk_bytes > 0,
    blocked: d.delete_blocked || "",
    label: "Delete",
    ask: `Delete ${d.name} from this PC? This frees ${freed}. You can download it again later.` +
      (d.delete_needs_docker ? ` Dictation then needs ${docker ? "the Docker container" : "the GPU server"}.` : "") +
      (d.delete_stops_dictation ? " Dictation then waits until you download it again." : ""),
  };
  return {
    badge: d.badge || "", summary: d.summary || "", state, problem, details: details.filter(Boolean),
    action, use, remove, wayOut,
  };
}

// Builds the cards inside `host`; `onUse(id)` runs on "Use this model", `onChange()` when a download has ended, a model
// was deleted, another model is in use, or a move to the way out (`way_out`) has ended. `show(id)` draws the cards of
// the model chosen in the list (`shownModelCards`).
function mountModelCards(host, { onUse = () => {}, onChange = () => {} } = {}) {
  const cards = new Map(); // model id -> its elements
  let chosen = null; // the model chosen in the list; null: the model in use
  let lastRows = null;
  let timer = null;
  let run = 0; // bumped by every refresh: only the newest one schedules the next poll
  let failures = 0;
  let lastStates = {};
  let lastActive = null; // the id of the model in use
  let moving = false; // whether the app is on its way to the model a card offered instead of its own

  const add = (parent, tag, className) => {
    const el = document.createElement(tag);
    el.className = className;
    parent.append(el);
    return el;
  };

  function cardFor(id) {
    if (cards.has(id)) return cards.get(id);
    const root = add(host, "div", "model-card");
    const head = add(root, "div", "model-card-head");
    const body = add(root, "div", "model-card-body");
    const tip = add(body, "span", "info-tip");
    const parts = {
      root,
      name: add(head, "span", "model-card-name"),
      badge: add(head, "span", "badge model-card-badge"),
      state: add(head, "span", "model-card-state"),
      summary: add(body, "p", "model-card-summary"),
      tip: null,
      tipText: null,
      problem: add(root, "p", "status-line"),
      bar: add(root, "progress", "model-download-progress"),
      actions: add(root, "div", "model-card-actions"),
      button: null,
      wayOutButton: null,
      wayOutStatus: add(root, "p", "status-line"),
      useButton: null,
      removeButton: null,
      removeNote: add(root, "p", "settings-hint"),
      confirm: add(root, "div", "model-card-actions"),
      result: add(root, "p", "status-line"),
    };
    body.insertBefore(parts.summary, tip); // the sentence first, its (i) after it
    // The (i): a button that takes focus, so the text opens by keyboard as well as by hover. Escape closes it.
    parts.tip = add(tip, "button", "info-tip-btn");
    parts.tip.type = "button";
    parts.tip.textContent = "i";
    parts.tipText = add(tip, "span", "info-tip-text");
    parts.tipText.id = `model-tip-${id}`;
    parts.tipText.setAttribute("role", "tooltip");
    parts.tip.setAttribute("aria-describedby", parts.tipText.id);
    // Escape closes it while the pointer is on it or the button has focus; it opens again only once neither is left.
    let hovering = false;
    let focused = false;
    const closeOnEscape = (e) => {
      if (e.key === "Escape") tip.classList.add("closed");
    };
    const reopenWhenLeft = () => {
      if (!hovering && !focused) tip.classList.remove("closed");
    };
    tip.addEventListener("mouseenter", () => {
      hovering = true;
      document.addEventListener("keydown", closeOnEscape);
    });
    tip.addEventListener("mouseleave", () => {
      hovering = false;
      document.removeEventListener("keydown", closeOnEscape);
      reopenWhenLeft();
    });
    parts.tip.addEventListener("keydown", closeOnEscape);
    parts.tip.addEventListener("focus", () => { focused = true; });
    parts.tip.addEventListener("blur", () => {
      focused = false;
      reopenWhenLeft();
    });
    root.dataset.model = id;
    parts.problem.setAttribute("role", "status");
    parts.bar.max = 100;
    parts.bar.setAttribute("aria-label", "Download progress");
    parts.button = add(parts.actions, "button", "btn btn-primary btn-sm");
    parts.button.type = "button";
    parts.button.addEventListener("click", () => act(id, parts));
    parts.wayOutStatus.hidden = true;
    parts.wayOutStatus.setAttribute("role", "status");
    parts.wayOutButton = add(parts.actions, "button", "btn btn-ghost btn-sm");
    parts.wayOutButton.type = "button";
    parts.wayOutButton.addEventListener("click", () => leave(parts));
    parts.useButton = add(parts.actions, "button", "btn btn-ghost btn-sm");
    parts.useButton.type = "button";
    parts.useButton.textContent = "Use this model";
    parts.useButton.addEventListener("click", () => {
      parts.result.hidden = true;
      onUse(id);
    });
    parts.removeButton = add(parts.actions, "button", "btn btn-ghost btn-sm");
    parts.removeButton.type = "button";
    parts.removeButton.addEventListener("click", () => askRemove(id, parts));
    parts.removeNote.hidden = true;
    parts.confirm.hidden = true;
    parts.result.hidden = true;
    parts.result.setAttribute("role", "status");
    cards.set(id, parts);
    return parts;
  }

  function render(all) {
    host.hidden = false;
    lastRows = all;
    const rows = shownModelCards(all, chosen);
    for (const id of [...cards.keys()]) {
      if (!rows.some((d) => d.id === id)) { cards.get(id).root.remove(); cards.delete(id); }
    }
    for (const d of rows) {
      const parts = cardFor(d.id);
      const card = describeModelCard(d);
      parts.root.classList.toggle("active", Boolean(d.active));
      parts.name.textContent = d.name;
      parts.badge.textContent = card.badge;
      parts.badge.hidden = !card.badge;
      parts.badge.classList.toggle("recommended", Boolean(d.recommended));
      setStatus(parts.state, card.state.state, card.state.text);
      parts.summary.textContent = card.summary;
      parts.summary.hidden = !card.summary;
      parts.tipText.replaceChildren(...card.details.map((line) => {
        const el = document.createElement("span");
        el.className = "info-tip-line";
        fillInfoLine(el, line, d.pro_tab);
        return el;
      }));
      parts.tip.setAttribute("aria-label", `More about ${d.name}`);
      parts.problem.hidden = !card.problem;
      if (card.problem) setStatus(parts.problem, card.problem.state, card.problem.text);
      parts.bar.hidden = d.state !== "downloading";
      if (!d.progress) parts.bar.removeAttribute("value"); // a moving bar, never one stuck at 0%
      else parts.bar.value = d.progress;
      parts.button.hidden = !card.action;
      parts.button.disabled = false;
      if (card.action) parts.button.textContent = card.action.label;
      parts.wayOut = d.way_out || null;
      parts.wayOutButton.hidden = !card.wayOut || !card.wayOut.button;
      parts.wayOutButton.disabled = false;
      if (card.wayOut && card.wayOut.button) parts.wayOutButton.textContent = card.wayOut.button;
      parts.wayOutStatus.hidden = !card.wayOut || !card.wayOut.status;
      if (card.wayOut && card.wayOut.status) {
        setStatus(parts.wayOutStatus, card.wayOut.status.state, card.wayOut.status.text);
      }
      parts.useButton.hidden = !card.use;
      parts.card = card;
      const asking = !parts.confirm.hidden;
      if (asking && (!card.remove.show || card.remove.blocked)) closeRemoveAsk(parts);
      parts.removeButton.hidden = !card.remove.show || !parts.confirm.hidden;
      parts.removeButton.disabled = Boolean(card.remove.blocked);
      parts.removeButton.textContent = card.remove.label;
      parts.removeButton.title = card.remove.blocked;
      // Why it cannot be deleted: said on the card, not only as a tooltip.
      parts.removeNote.textContent = card.remove.blocked;
      parts.removeNote.hidden = !card.remove.show || !card.remove.blocked;
    }
    // The note about Docker containers is for a PC that can use Docker only.
    const caution = document.getElementById("model-caution");
    if (caution) caution.hidden = !rows.some((d) => d.docker_possible);
  }

  function showFailure(parts, text) {
    parts.problem.hidden = false;
    setStatus(parts.problem, "down", "✕ " + text);
    parts.button.disabled = false;
  }

  function closeRemoveAsk(parts) {
    parts.confirm.replaceChildren();
    parts.confirm.hidden = true;
    parts.removeButton.hidden = !parts.card || !parts.card.remove.show;
  }

  function showRemoveResult(parts, state, text) {
    parts.result.hidden = false;
    setStatus(parts.result, state, text);
  }

  // The confirmation sits in the card, never in a browser dialog; it names the model and what it frees.
  function askRemove(id, parts) {
    parts.result.hidden = true;
    const ask = Object.assign(document.createElement("span"), {
      className: "upload-delete-ask",
      textContent: parts.card.remove.ask,
    });
    const yes = document.createElement("button");
    yes.className = "btn btn-ghost btn-sm upload-delete-btn";
    yes.type = "button";
    yes.textContent = "Delete";
    const no = document.createElement("button");
    no.className = "btn btn-ghost btn-sm";
    no.type = "button";
    no.textContent = "Cancel";
    no.addEventListener("click", () => closeRemoveAsk(parts));
    yes.addEventListener("click", () => remove(id, parts, yes, no));
    parts.confirm.replaceChildren(ask, yes, no);
    parts.confirm.hidden = false;
    parts.removeButton.hidden = true;
    yes.focus();
  }

  async function remove(id, parts, yes, no) {
    yes.disabled = no.disabled = true;
    let outcome;
    try {
      const r = await postSetting("/api/models/delete", { model: id });
      outcome = await r.json();
    } catch (err) {
      closeRemoveAsk(parts);
      showRemoveResult(parts, "down", "✕ The dashboard could not reach the app.");
      return;
    }
    closeRemoveAsk(parts);
    if (outcome.ok) {
      showRemoveResult(parts, "ok", `✓ Deleted. ${describeModelDiskSize(outcome.freed || 0)} freed.`);
    } else {
      showRemoveResult(parts, "down", "✕ " + (outcome.refused || outcome.error || "The model could not be deleted."));
    }
    refresh(); // the card shows what is really on disk now: Download again, or what is left
    loadModelSwitcher(); // the list's "downloaded" mark follows
  }

  // A new action ends what the last one said: "Deleted" does not stay under the bar of a new download.
  async function act(id, parts) {
    parts.result.hidden = true;
    parts.button.disabled = true;
    try {
      const d = await postSetting("/api/models/download", { model: id }).then((r) => r.json());
      if (d.refused) {
        showFailure(parts, d.refused);
        return;
      }
    } catch (err) {
      showFailure(parts, "The dashboard could not reach the app.");
      return;
    }
    refresh();
  }

  async function leave(parts) {
    if (!parts.wayOut) return;
    parts.result.hidden = true;
    parts.wayOutButton.disabled = true;
    try {
      await moveToModel(parts.wayOut.model);
    } catch (err) {
      parts.wayOutStatus.hidden = false;
      setStatus(parts.wayOutStatus, "down", "✕ " + err.message);
      parts.wayOutButton.disabled = false;
      return;
    }
    refresh();
  }

  async function refresh() {
    const mine = ++run;
    clearTimeout(timer);
    let rows;
    try {
      rows = await fetch("/api/models/downloads").then((r) => r.json());
    } catch (err) {
      if (mine !== run) return;
      // A download goes on in the app: keep asking, so the bar resumes and the card still turns ready.
      if (moving || Object.values(lastStates).includes("downloading")) {
        failures++;
        timer = setTimeout(refresh, Math.min(MODEL_DOWNLOAD_POLL_MS * 2 ** failures, MODEL_DOWNLOAD_RETRY_MAX_MS));
      }
      return;
    }
    if (mine !== run || !Array.isArray(rows)) return;
    failures = 0;
    render(rows);
    const wasMoving = moving;
    moving = rows.some((d) => d.way_out && describeModelMove(d.way_out));
    if (moving || rows.some((d) => d.state === "downloading")) timer = setTimeout(refresh, MODEL_DOWNLOAD_POLL_MS);
    // A Delete that is off for a passing reason (a job uses the model, a switch runs) is read again, so it comes back.
    else if (rows.some((d) => d.delete_busy)) timer = setTimeout(refresh, MODEL_DELETE_RECHECK_MS);
    const before = lastStates;
    lastStates = Object.fromEntries(rows.map((d) => [d.id, d.state]));
    const wasActive = lastActive;
    lastActive = (rows.find((d) => d.active) || { id: "" }).id;
    const settled = rows.some((d) => before[d.id] && before[d.id] !== d.state && d.state !== "downloading");
    const switched = wasActive !== null && wasActive !== lastActive;
    if (settled || switched || (wasMoving && !moving)) onChange();
  }

  function show(id) {
    chosen = id || null;
    if (lastRows) render(lastRows);
  }

  // The last row of model `id`, null before the first answer.
  function row(id) {
    return (lastRows || []).find((d) => d.id === id) || null;
  }

  return { refresh, show, row };
}

// ── Model Switcher ──────────────────────────────────────────────────
// One list, "Speech model", with every model (the recommended one first). Choosing one that can run now switches to
// it. One that must be downloaded first (`switchesOnChoice`) is not switched to: the cards below show it with its
// Download button, the model in use keeps dictating, and "Use this model" on its card switches once it is on this PC.
const modelSelect = document.getElementById("model-select");
const modelChoiceNote = document.getElementById("model-choice-note");
let modelChosen = ""; // a model chosen in the list that is not in use: it waits for its download

// Whether choosing a model in the list switches to it now: `row` is its card's row (null before the cards have
// loaded: then `spec`, its entry of /api/models, decides). Not while its copy on this PC is missing, broken or still
// downloading and it has nothing else to run on: dictation would stop until a download of up to 1.6 GB is done.
function switchesOnChoice(row, spec) {
  if (row) return row.state === "ready" || row.state === "none" || Boolean(row.backup);
  return !(spec && spec.downloaded === false);
}

// An option of the list: the model's name, and that it is not downloaded with the size of its download.
function modelOptionLabel(m) {
  if (m.downloaded !== false) return m.name;
  return `${m.name} · not downloaded${m.size ? ` (${m.size})` : ""}`;
}

// The line under the list while it shows a model that is not in use (`chosen`) and `inUse` still dictates.
function describeModelChoice(chosen, inUse) {
  if (!chosen || !inUse || chosen.id === inUse.id) return "";
  return `${chosen.name} is not in use yet; ${inUse.name} keeps dictating. Download ${chosen.name} below, then ` +
    'click "Use this model".';
}

// Settings > Models: the cards under the list. "Use this model" is the list's own switch.
const modelCards = mountModelCards(document.getElementById("model-cards"), {
  onUse: (id) => {
    if (modelSelect.disabled) return; // a switch is running
    switchModel(id);
  },
  onChange: () => refreshSpeechModels(),
});

// Redraws whatever shows the speech models: the list and the cards of Settings > Models, and Home's status line and
// note. It runs when a download ends or the model in use changes, wherever on the page that was
// started (a card, the list, the first-run setup), when Settings > Models opens, and when the page is looked at again.
function refreshSpeechModels() {
  if (modelSelect.disabled) {
    // A switch is running: its poll redraws the list when it is done.
    modelCards.refresh();
  } else {
    loadModelSwitcher().catch((err) => console.error("Could not load the speech models:", err));
  }
  if (document.getElementById("tab-home").classList.contains("active")) {
    loadHomeStatus(Promise.resolve());
    refreshModelNote();
  }
}

function modelsPageIsOpen() {
  return document.getElementById("settings-card-models").classList.contains("active");
}

onSettingsPageOpen((id) => {
  if (id === "settings-card-models") refreshSpeechModels();
});

document.addEventListener("visibilitychange", () => {
  const shown = (id) => document.getElementById(id).classList.contains("active");
  if (!document.hidden && (shown("tab-home") || (shown("tab-settings") && modelsPageIsOpen()))) refreshSpeechModels();
});

async function loadModelSwitcher() {
  const [models, current] = await Promise.all([
    fetch("/api/models").then((r) => r.json()),
    fetch("/api/models/current").then((r) => r.json()),
  ]);
  modelSpecs = Object.fromEntries(models.map((m) => [m.id, m]));
  modelSelect.replaceChildren(...models.map((m) => Object.assign(document.createElement("option"), {
    value: m.id,
    textContent: modelOptionLabel(m),
  })));
  modelSelect.dataset.prev = current.model; // what a refused or failed switch goes back to
  modelSelect.dataset.target = "";
  if (modelChosen === current.model || !modelSpecs[modelChosen]) modelChosen = "";
  // A model chosen to be downloaded first stays shown, so its card says when it can be used.
  showModelInSelect(modelChosen || current.model);
  modelCards.refresh();
  // An in-process model (Parakeet on CPU) may still be downloading or loading from the start.
  const status = await fetch("/api/models/status").then((r) => r.json()).catch(() => null);
  if (modelStatusPoll === null && status && (status.status === "downloading" || status.status === "loading")) {
    showModelStatus(status.note ? `${status.note}. ${STATUS_MESSAGES[status.status]}` : STATUS_MESSAGES[status.status]);
    pollModelStatus(current.model);
  }
}

// The list shows `modelId` (the model in use, the one a switch goes to, or one chosen to be downloaded first), the cards
// below it show that model's kind, and the overview describes it. The note says when it is not the model in use.
function showModelInSelect(modelId) {
  modelSelect.value = modelId;
  modelCards.show(modelId);
  renderModelOverview(modelId);
  const note = modelId === modelChosen
    ? describeModelChoice(modelSpecs[modelId], modelSpecs[modelSelect.dataset.prev])
    : "";
  modelChoiceNote.hidden = !note;
  if (note) setStatus(modelChoiceNote, "warn", note);
}

function renderModelOverview(modelId) {
  const m = modelSpecs[modelId];
  if (!m) return;
  const protocolLabel = m.protocol === "realtime_ws" ? "WebSocket (Realtime)" : "HTTP (OpenAI-compatible)";
  let runtimeLabel;
  if (m.custom) {
    runtimeLabel = "External server (no Docker)";
  } else if (m.inprocess_supported) {
    runtimeLabel = "CPU in-process · GPU via Docker";
  } else {
    runtimeLabel = "GPU (Docker)";
  }
  const rows = [
    ["Description", escapeHtml(m.description)],
    ["Architecture", escapeHtml(m.architecture)],
    ["Parameters", escapeHtml(m.parameters)],
    ["Protocol", protocolLabel],
    ["Runtime", runtimeLabel],
    ["Streaming", m.streaming ? "Yes" : "No"],
    ["Languages", escapeHtml(m.languages)],
    ["VRAM (approx.)", escapeHtml(m.vram_gb)],
    m.custom
      ? ["Server", escapeHtml(m.server_url || "Not set: add [inference.custom] url to config.toml")]
      : ["HuggingFace", `<span class="overview-hf-link" title="${escapeHtml(m.hf_name)}">${escapeHtml(m.hf_name)}</span>`],
  ];
  document.getElementById("model-overview-grid").innerHTML = rows.map(([label, value]) =>
    `<div class="overview-row"><span class="overview-label">${label}</span><span class="overview-value">${value}</span></div>`
  ).join("");
}

modelSelect.addEventListener("change", () => {
  const id = modelSelect.value;
  if (!id) return;
  if (id !== modelSelect.dataset.prev && switchesOnChoice(modelCards.row(id), modelSpecs[id])) {
    switchModel(id);
    return;
  }
  // The model in use again, or one that must be downloaded first: show it, switch nothing.
  modelChosen = id === modelSelect.dataset.prev ? "" : id;
  showModelInSelect(id);
});

// The one way to switch: the list and "Use this model" on a Parakeet card both end here.
async function switchModel(id) {
  modelChosen = "";
  const prev = modelSelect.dataset.prev || id;
  modelSelect.dataset.target = id; // what the switch is going to; the poll below makes it the model to go back to
  showModelInSelect(id);
  modelSelect.disabled = true;
  showModelStatus("Initiating switch...");

  try {
    const res = await postSetting("/api/models/switch", { model: id });
    const data = await res.json();
    if (!data.ok) {
      modelSelect.dataset.target = "";
      showModelInSelect(prev);
      modelSelect.disabled = false;
      if (data.error) {
        showModelStatus("Error: " + data.error);
        hideModelStatusLater(5000);
      } else {
        hideModelStatus();
      }
      return;
    }
    pollModelStatus(prev);
  } catch {
    modelSelect.dataset.target = "";
    showModelInSelect(prev);
    modelSelect.disabled = false;
    showModelStatus("Error: the dashboard could not reach the app.");
    hideModelStatusLater(5000);
  }
}

let modelHideTimer = null;
function showModelStatus(text) {
  clearTimeout(modelHideTimer); // an older hide timer must not cut a newer message short
  const el = document.getElementById("model-switch-status");
  document.getElementById("model-status-text").textContent = text;
  el.style.display = "flex";
}

function hideModelStatusLater(ms) {
  clearTimeout(modelHideTimer);
  modelHideTimer = setTimeout(hideModelStatus, ms);
}

function hideModelStatus() {
  document.getElementById("model-switch-status").style.display = "none";
}

const STATUS_MESSAGES = {
  stopping: "Disconnecting current model...",
  starting: "Starting new container...",
  waiting: "Waiting for model to load...",
  downloading: "Downloading the model...",
  loading: "Loading the model...",
  ready: "Model ready!",
  error: "Switch failed.",
};

let modelStatusPoll = null; // one poll at a time: a newer one takes over

function pollModelStatus(prevModel) {
  clearInterval(modelStatusPoll);
  const stop = () => {
    clearInterval(interval);
    if (modelStatusPoll === interval) modelStatusPoll = null;
  };
  const interval = setInterval(async () => {
    try {
      const data = await fetch("/api/models/status").then((r) => r.json());
      const base = STATUS_MESSAGES[data.status] || data.status;
      const msg = data.note ? (data.status === "ready" ? data.note : `${data.note}. ${base}`) : base;
      showModelStatus(msg);

      if (data.status === "ready") {
        stop();
        modelSelect.dataset.prev = modelSelect.dataset.target || modelSelect.dataset.prev;
        modelSelect.dataset.target = "";
        modelSelect.disabled = false;
        refreshSpeechModels(); // the switch may have downloaded the model, too
        hideModelStatusLater(data.note ? 5000 : 2000);
      } else if (data.status === "error") {
        stop();
        modelSelect.dataset.target = "";
        showModelInSelect(prevModel);
        modelSelect.disabled = false;
        showModelStatus("Error: " + (data.error || "Unknown"));
        hideModelStatusLater(5000);
        // The config may name the new model already (its load failed): the page shows what the app really has.
        refreshSpeechModels();
      } else if (data.status === "idle" || data.status === "missing") {
        // Switch already completed or was no-op; "missing": the new model waits for its Download button
        stop();
        modelSelect.dataset.prev = modelSelect.dataset.target || modelSelect.dataset.prev;
        modelSelect.dataset.target = "";
        modelSelect.disabled = false;
        showModelInSelect(modelSelect.dataset.prev); // the switch is done: the list and the cards show the new model
        hideModelStatus();
        refreshSpeechModels();
      }
    } catch {
      // Network error during poll, keep trying
    }
  }, 2000);
  modelStatusPoll = interval;
}
