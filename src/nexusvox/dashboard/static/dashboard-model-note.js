/* NexusVox Dashboard — Home: the note that a newer, more accurate speech model (Parakeet Ultra) is available */

// Shown only where that model is an improvement (GET /api/models/note decides), until it is closed or switched to:
// that is kept in the app's config, so it never comes back, in whatever browser. "Switch" lets the app download the
// model while the current one keeps working, and then switch (POST /api/models/move); it goes on when this page is
// closed. A failure leaves everything as it was, and the note offers it again.
const MODEL_NOTE_POLL_MS = 1000;
const MODEL_NOTE_RETRY_MAX_MS = 10000;
let modelNoteTimer = null;
let modelNoteRun = 0; // bumped by every load: only the newest one draws and schedules the next poll
let modelNoteFailures = 0; // polls in a row that could not reach the app
let modelNoteMoving = false; // whether the last answer said the app is on its way to the model
let modelNoteParts = null;
let modelNoteDone = false; // the note says that the move is done; that stays until Home is opened again

// What the note says about answer `d`: `text`, `status` ({state, text} or null), `busy` (the app is at it), the Switch
// button's `action` (null: none) and `close` (whether the ✕ shows). null: there is no note.
function describeModelNote(d, wasMoving = false) {
  if (!d.show) {
    if (!wasMoving || !d.active) return null;
    return { text: "", status: { state: "ok", text: `✓ NexusVox now uses ${d.name}.` }, busy: false, action: null, close: false };
  }
  const need = d.downloaded || !d.size ? "It is on this PC already." : `The download is ${d.size.replace("~", "about ")}.`;
  const text = `${d.name}, a newer and more accurate speech model, is available. ` +
    `It makes fewer mistakes in longer speech. ${need}`;
  const moving = describeModelMove(d);
  if (moving) {
    const keep = d.state !== "downloading" ? ""
      : (moving.endsWith(".") ? "" : ".") + " Your current model keeps working meanwhile.";
    return { text, status: { state: "", text: moving + keep }, busy: true, action: null, close: false };
  }
  if (d.state === "error") {
    return { text, status: { state: "down", text: "✕ " + (d.error || "That did not work.") }, busy: false, action: "Retry", close: true };
  }
  return { text, status: null, busy: false, action: "Switch", close: true };
}

function modelNoteElements() {
  if (modelNoteParts) return modelNoteParts;
  const host = document.getElementById("model-note");
  const add = (tag, className) => {
    const el = document.createElement(tag);
    el.className = className;
    host.append(el);
    return el;
  };
  const parts = {
    host,
    text: add("p", "model-note-text"),
    status: add("p", "status-line"),
    bar: add("progress", "model-download-progress"),
    button: add("button", "btn btn-tint btn-sm"),
    close: add("button", "btn btn-ghost btn-sm model-note-close"),
  };
  parts.status.setAttribute("role", "status");
  parts.bar.max = 100;
  parts.bar.setAttribute("aria-label", "Download progress");
  parts.button.type = "button";
  parts.button.addEventListener("click", switchFromModelNote);
  parts.close.type = "button";
  parts.close.textContent = "✕";
  parts.close.setAttribute("aria-label", "Close");
  parts.close.addEventListener("click", closeModelNote);
  modelNoteParts = parts;
  return parts;
}

function renderModelNote(d, wasMoving) {
  const parts = modelNoteElements();
  const note = describeModelNote(d, wasMoving);
  parts.host.hidden = !note;
  if (!note) return;
  parts.host.dataset.model = d.model;
  parts.text.textContent = note.text;
  parts.text.hidden = !note.text;
  parts.status.hidden = !note.status;
  if (note.status) setStatus(parts.status, note.status.state, note.status.text);
  parts.bar.hidden = !note.busy;
  if (!d.progress) parts.bar.removeAttribute("value"); // a moving bar, never one stuck at 0%
  else parts.bar.value = d.progress;
  parts.button.hidden = !note.action;
  parts.button.disabled = false;
  if (note.action) parts.button.textContent = note.action;
  parts.close.hidden = !note.close;
}

function showModelNoteFailure(text) {
  const parts = modelNoteElements();
  parts.status.hidden = false;
  setStatus(parts.status, "down", "✕ " + text);
  parts.button.disabled = false;
}

async function loadModelNote() {
  const mine = ++modelNoteRun;
  clearTimeout(modelNoteTimer);
  let d;
  try {
    const r = await fetch("/api/models/note");
    if (!r.ok) throw new Error("HTTP " + r.status);
    d = await r.json();
  } catch (err) {
    if (mine !== modelNoteRun) return;
    console.error("Could not load the note about the speech model:", err);
    if (modelNoteMoving) { // the app may still be at it: ask again, slower each time
      modelNoteFailures++;
      const wait = Math.min(MODEL_NOTE_POLL_MS * 2 ** modelNoteFailures, MODEL_NOTE_RETRY_MAX_MS);
      modelNoteTimer = setTimeout(loadModelNote, wait);
    }
    return;
  }
  if (mine !== modelNoteRun) return;
  modelNoteFailures = 0;
  const wasMoving = modelNoteMoving;
  modelNoteMoving = Boolean(describeModelMove(d));
  modelNoteDone = wasMoving && !d.show && Boolean(d.active);
  renderModelNote(d, wasMoving);
  if (modelNoteMoving) modelNoteTimer = setTimeout(loadModelNote, MODEL_NOTE_POLL_MS);
  else if (wasMoving) {
    // The model in use may have changed: the status line above and Settings > Models follow.
    loadHomeStatus(loadModelSwitcher().catch(() => {}));
  }
}

// For a change that did not start here (`refreshSpeechModels`).
function refreshModelNote() {
  if (!modelNoteDone) loadModelNote();
}

async function switchFromModelNote() {
  const parts = modelNoteElements();
  parts.button.disabled = true;
  try {
    await moveToModel(parts.host.dataset.model);
  } catch (err) {
    showModelNoteFailure(err.message);
    return;
  }
  modelNoteMoving = true; // a model that is on this PC already may be in use before the first poll
  loadModelNote();
}

async function closeModelNote() {
  const parts = modelNoteElements();
  try {
    const r = await postSetting("/api/models/note/close", {});
    if (!r.ok) throw new Error("HTTP " + r.status);
  } catch (err) {
    showModelNoteFailure("The note could not be closed: the dashboard could not reach the app.");
    return;
  }
  ++modelNoteRun; // an answer still on its way must not bring it back
  clearTimeout(modelNoteTimer);
  parts.host.hidden = true;
}
