/* NexusVox Dashboard — Home tab: model status, the three starting points, newest recordings, this week, a tip */

// ── Tips ─────────────────────────────────────────────────────────────
// A fixed list; "Next tip" steps through it. The first one shown changes with the local day.
const HOME_TIPS = [
  "Say \"new paragraph\" or \"comma\" while you dictate: spoken punctuation and formatting work in English and German.",
  "Add names and product terms under Settings > Vocabulary so they are spelled the way you write them.",
  "Select text, hold the dictation hotkey and tap the text command key to have it rewritten by voice.",
  "Record a meeting while you dictate: both keep working at the same time.",
  "Drop an audio file anywhere on the Recordings tab to transcribe it.",
  "Review lists dictations that may have been misheard, with the audio next to the text.",
  "If your hotkey clashes with another app, record a new one under Settings > Dictation.",
  "The dashboard works offline: your recordings and transcripts stay on this computer.",
];
let homeTipIndex = Math.floor((Date.now() - new Date().getTimezoneOffset() * 60000) / 86400000) % HOME_TIPS.length;

// The tip about Review stays out while the tab is hidden (nothing stored to review).
function homeTips() {
  const reviewHidden = document.getElementById("review-tab-button").hidden;
  return reviewHidden ? HOME_TIPS.filter((tip) => !tip.startsWith("Review ")) : HOME_TIPS;
}

function showHomeTip() {
  const tips = homeTips();
  document.getElementById("home-tip-text").textContent = tips[homeTipIndex % tips.length];
}

function nextHomeTip() {
  homeTipIndex = (homeTipIndex + 1) % homeTips().length;
  showHomeTip();
}

// ── Status line ──────────────────────────────────────────────────────
// What the dashboard knows: the model, the device and whether anything leaves this computer (only a custom
// server can be somewhere else). Green is not claimed: nothing here probes the Docker container or the custom
// server, so a model that is not switching is shown plainly. Yellow while the model downloads or loads, and while it
// waits for the user to download it ("missing"); red when loading failed.
const HOME_BUSY_PHASES = ["stopping", "starting", "waiting", "downloading", "loading"];
// Asked again too while the model waits for its download: it may be started from the setup or Settings meanwhile.
const HOME_REPOLL_PHASES = [...HOME_BUSY_PHASES, "missing"];

function describeHomeStatus(model, device, status) {
  const phase = (status && status.status) || "idle";
  let state;
  let lead = "Speech model";
  if (phase === "error") {
    state = "down";
    lead = "The speech model did not load";
  } else if (HOME_BUSY_PHASES.includes(phase)) {
    state = "warn";
    lead = "Loading the speech model";
  } else if (phase === "missing") {
    state = "warn";
    lead = "Speech model not downloaded yet: download it under Settings > Models";
  }
  const parts = [lead];
  if (model && model.name) parts.push(model.name);
  if (device) parts.push(device === "gpu" ? "GPU" : "CPU");
  parts.push(model && model.custom ? "uses your own server" : "runs offline");
  return { state, text: parts.join(" · ") };
}

const homeStatusTimers = new Map(); // element -> timer of its next poll
let homeFirstOpen = true;

// While a model downloads or loads the line is asked again, until it settles or its page is left. The first-run
// setup shows the same line (`el`), and says whether it is still on screen (`shown`).
async function loadHomeStatus(
  settingsAlreadyKnown,
  el = document.getElementById("home-status"),
  shown = () => document.getElementById("tab-home").classList.contains("active"),
) {
  clearTimeout(homeStatusTimers.get(el));
  try {
    const [current, device, status] = await Promise.all([
      fetch("/api/models/current").then((r) => r.json()),
      fetch("/api/device").then((r) => r.json()),
      fetch("/api/models/status").then((r) => r.json()).catch(() => null),
    ]);
    // The model list is the Models page's; at page start it is loaded by the time settingsAlreadyKnown resolves.
    await settingsAlreadyKnown;
    const model = modelSpecs[current.model] || { name: current.model };
    const { state, text } = describeHomeStatus(model, device.active, status);
    setStatus(el, state, text);
    if (status && HOME_REPOLL_PHASES.includes(status.status)) {
      homeStatusTimers.set(
        el,
        setTimeout(() => {
          if (shown()) loadHomeStatus(settingsAlreadyKnown, el, shown);
        }, 3000),
      );
    }
  } catch (err) {
    console.error("Could not load the model status:", err);
    setStatus(el, "down", "Could not read the model status");
  }
}

// ── Dictate card ─────────────────────────────────────────────────────
function renderHomeHotkey(s) {
  renderKeycapsInto(document.getElementById("home-hotkey-keycaps"), s.hotkey_modifiers || [], s.hotkey_key || "");
  document.getElementById("home-dictate-text").textContent =
    s.hotkey_mode === "toggle"
      ? "Press your hotkey to start, press it again to stop."
      : "Hold your hotkey, speak, release to type.";
}

// At page start the settings are the ones the Settings page just fetched; later visits ask again, as the hotkey
// may have been changed on the way.
async function loadHomeHotkey(settingsAlreadyKnown, atPageStart) {
  try {
    await settingsAlreadyKnown;
    const s = atPageStart && lastSettings ? lastSettings : await fetch("/api/settings").then((r) => r.json());
    renderHomeHotkey(s);
  } catch (err) {
    console.error("Could not load the hotkey:", err);
  }
}

// ── Recent ───────────────────────────────────────────────────────────
function renderHomeRecent(rows) {
  const list = document.getElementById("home-recent");
  list.replaceChildren();
  document.getElementById("home-recent-empty").hidden = rows.length > 0;
  for (const item of rows) {
    const li = document.createElement("li");
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "home-recent-row";
    btn.dataset.kind = item.kind;
    const title = document.createElement("span");
    title.className = "home-recent-title";
    title.textContent = recordingTitle(item) || "Untitled";
    const meta = document.createElement("span");
    meta.className = "home-recent-meta";
    meta.textContent = [recordingDate(item, true), formatRecordingLength(item.duration_ms)].filter(Boolean).join(" · ");
    btn.append(title, meta);
    // showRecording opens the Recordings tab on that recording; without it (deleted meanwhile) the tab opens plain.
    btn.addEventListener("click", async () => {
      if (!(await showRecording(item.id))) goToTab("recordings");
    });
    li.append(btn);
    list.append(li);
  }
}

async function loadHomeRecent() {
  try {
    renderHomeRecent(await fetch("/api/file-transcriptions?limit=3").then((r) => r.json()));
  } catch (err) {
    console.error("Could not load the newest recordings:", err);
  }
}

// ── This week ────────────────────────────────────────────────────────
function localIsoDate(date) {
  const pad = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

function formatSavedMinutes(minutes) {
  const m = Math.max(0, Math.round(minutes || 0));
  if (m < 60) return m + " min";
  return Math.floor(m / 60) + " h " + (m % 60) + " min";
}

function renderHomeWeek(week) {
  document.getElementById("home-week-words").textContent = (week.words || 0).toLocaleString();
  document.getElementById("home-week-saved").textContent = formatSavedMinutes(week.time_saved_minutes);
}

async function loadHomeWeek() {
  // The report Your week opens (Monday to Sunday of this week), so the numbers beside its link are its numbers.
  try {
    renderHomeWeek(await fetch("/api/week").then((r) => r.json()));
  } catch (err) {
    console.error("Could not load this week's numbers:", err);
  }
}

// ── Pip ──────────────────────────────────────────────────────────────
// Pip has one thing to say per visit: the what's-new popup on the first visit after an update to a version with
// entries (dashboard-pip-tour.js), else the daily bubble (dashboard-pip-greeting.js). Both come from counts and the
// app version. Without the counts he sits quietly. `settingsKnown` resolves when the page start's settings (and so the
// Show Pip setting and the app version) are loaded.
async function loadHomePip(settingsKnown = Promise.resolve()) {
  const host = document.getElementById("home-pip");
  let facts = null;
  try {
    facts = await fetch("/api/pip/facts").then((r) => (r.ok ? r.json() : null));
  } catch (err) {
    console.error("Could not load Pip's numbers:", err);
  }
  await settingsKnown;
  showPipHome(host, facts, lastSettings ? String(lastSettings.app_version || "") : "");
}

// ── Opening Home ─────────────────────────────────────────────────────
function openHomeTab() {
  showHomeTip();
  // The first visit at page start waits for the Settings page's own load instead of repeating its requests.
  const atPageStart = homeFirstOpen;
  const known = atPageStart ? settingsReady.catch(() => {}) : Promise.resolve();
  homeFirstOpen = false;
  loadHomeStatus(known);
  loadHomeHotkey(known, atPageStart);
  loadModelNote();
  loadFailedTakes();
  loadHomeRecent();
  loadHomeWeek();
  loadHomePip(known);
}

// ── Actions ──────────────────────────────────────────────────────────
// `name` may carry a page after the tab ("analytics/week"); the tab reads the page from the URL.
function goToTab(name) {
  pushPage("#" + name);
  return activateTab(name.split("/")[0]);
}

document.getElementById("home-record").addEventListener("click", async () => {
  goToTab("recordings");
  // `meetingRecording` is stale until the tab has asked the app, so ask first: a meeting started by hotkey or
  // from the tray is left alone, and one that was stopped meanwhile can be started.
  await refreshMeetingStatus();
  // The click the Start recording button takes (it also asks for the consent hint).
  if (!meetingRecording) meetingToggleBtn.click();
});

document.getElementById("home-upload").addEventListener("click", () => {
  goToTab("recordings"); // opening the tab already refreshes what the dialog shows
  openUploadDialog();
});

document.querySelectorAll("[data-home-go]").forEach((link) => {
  link.addEventListener("click", (e) => {
    if (e.ctrlKey || e.metaKey || e.shiftKey) return; // the browser opens the href in a new tab
    e.preventDefault();
    goToTab(link.dataset.homeGo);
  });
});

document.getElementById("home-tip-next").addEventListener("click", nextHomeTip);
