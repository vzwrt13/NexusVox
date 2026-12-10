/* NexusVox Dashboard — Home: dictations that could not be transcribed, to transcribe again or discard */

const failedTakesErrors = new Map(); // id -> why the last try gave no text
const failedTakesDone = []; // { id, text } of the ones that gave their text since the page was opened, newest first
let failedTakesLast = []; // the recordings the server listed last
let failedTakesShown = ""; // what the card shows now: the same list again is not drawn again
let failedTakesTimer = null;

function failedTakeButton(label, onClick) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "btn btn-ghost btn-sm";
  button.textContent = label;
  button.addEventListener("click", onClick);
  return button;
}

function failedTakeRow(take) {
  const row = document.createElement("li");
  row.className = "failed-take";
  const meta = document.createElement("span");
  meta.className = "failed-take-meta";
  const when = new Date(take.created_at_ms).toLocaleString(undefined, {
    month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
  });
  meta.textContent = [when, formatRecordingLength(take.duration_ms), take.stored ? "" : "kept until NexusVox ends"]
    .filter(Boolean).join(" · ");
  const actions = document.createElement("div");
  actions.className = "failed-take-actions";
  if (!take.retrying) {
    const retry = actionButton("Transcribe again", () => retryFailedTake(take.id, actions));
    const discard = failedTakeButton("Discard", () => askDiscardFailedTake(take.id, actions));
    actions.append(retry, discard);
  }
  row.append(meta, actions);
  const error = failedTakesErrors.get(take.id);
  if (take.retrying || error) {
    const status = document.createElement("p");
    setStatus(status, take.retrying ? "warn" : "down", take.retrying ? "Transcribing..." : error);
    row.append(status);
  }
  return row;
}

function failedTakeDoneRow(done) {
  const row = document.createElement("li");
  row.className = "failed-take";
  const status = document.createElement("p");
  setStatus(status, "ok", "Transcribed. The paste key of your dictation hotkey pastes it, too.");
  const text = document.createElement("p");
  text.className = "failed-take-text";
  text.textContent = done.text;
  const copy = failedTakeButton("Copy", async () => {
    try {
      await navigator.clipboard.writeText(done.text);
      copy.textContent = "Copied";
    } catch (err) {
      setStatus(status, "down", "Could not copy the text");
    }
  });
  const close = failedTakeButton("\u2715", () => closeFailedTakeDone(done));
  close.classList.add("failed-take-close");
  close.setAttribute("aria-label", "Close");
  close.title = "Close";
  const actions = document.createElement("div");
  actions.className = "failed-take-actions";
  actions.append(copy, close);
  row.append(status, text, actions);
  return row;
}

// Closing removes the text from the card only; the dictation stays in the history.
// The entry itself is closed, not its id: a recording that could not be removed can be transcribed twice.
// It redraws from the last list without asking the server, so it works when the server cannot answer.
function closeFailedTakeDone(done) {
  const at = failedTakesDone.indexOf(done);
  if (at >= 0) failedTakesDone.splice(at, 1);
  renderFailedTakes(failedTakesLast);
}

function renderFailedTakes(takes) {
  failedTakesLast = takes;
  const shown = JSON.stringify([takes, [...failedTakesErrors], failedTakesDone]);
  if (shown === failedTakesShown) return;
  failedTakesShown = shown;
  document.getElementById("failed-takes").hidden = takes.length + failedTakesDone.length === 0;
  document.getElementById("failed-takes-list").replaceChildren(
    ...failedTakesDone.map(failedTakeDoneRow), ...takes.map(failedTakeRow));
}

async function loadFailedTakes() {
  clearTimeout(failedTakesTimer);
  try {
    const takes = await fetch("/api/failed-takes").then((r) => r.json());
    renderFailedTakes(takes);
    // One that is being transcribed, perhaps since before this page was opened: ask again until it is done.
    if (takes.some((take) => take.retrying)) failedTakesTimer = setTimeout(loadFailedTakes, 3000);
  } catch (err) {
    console.error("Could not load the dictations without text:", err);
  }
}

async function retryFailedTake(id, actions) {
  failedTakesErrors.delete(id);
  const status = document.createElement("p");
  setStatus(status, "warn", "Transcribing...");
  actions.replaceChildren(status);
  try {
    const result = await fetch(`/api/failed-takes/${encodeURIComponent(id)}/retry`, { method: "POST" }).then((r) => r.json());
    if (result.ok) failedTakesDone.unshift({ id, text: result.text });
    else failedTakesErrors.set(id, result.error || "The transcription failed again");
  } catch (err) {
    failedTakesErrors.set(id, "The transcription failed again");
  }
  failedTakesShown = "";
  await loadFailedTakes();
}

// The question sits in the row, never in a browser dialog.
function askDiscardFailedTake(id, actions) {
  const ask = document.createElement("span");
  ask.className = "upload-delete-ask";
  ask.textContent = "Discard this recording? What you said is lost.";
  const yes = failedTakeButton("Discard", () => discardFailedTake(id));
  yes.classList.add("upload-delete-btn");
  const no = failedTakeButton("Cancel", () => { failedTakesShown = ""; loadFailedTakes(); });
  actions.replaceChildren(ask, yes, no);
}

async function discardFailedTake(id) {
  failedTakesErrors.delete(id);
  try {
    const result = await fetch(`/api/failed-takes/${encodeURIComponent(id)}`, { method: "DELETE" }).then((r) => r.json());
    if (!result.ok) failedTakesErrors.set(id, result.error || "Could not discard the recording");
  } catch (err) {
    failedTakesErrors.set(id, "Could not discard the recording");
  }
  failedTakesShown = "";
  await loadFailedTakes();
}

// A dictation that fails while Home is open shows as soon as the user comes back to the window.
window.addEventListener("focus", () => {
  if (document.getElementById("tab-home").classList.contains("active")) loadFailedTakes();
});
