/* NexusVox Dashboard — Settings tab, Commands page: voice commands that rewrite the selected text */

let commandCache = [];

// The hotkey and the polish key as keycaps in "How it works"; both come from the loaded settings.
function renderCommandKeys() {
  const s = lastSettings;
  if (!s) return;
  renderKeycapsInto(document.getElementById("commands-hotkey-keycaps"), s.hotkey_modifiers || [], s.hotkey_key || "");
  const polish = document.getElementById("commands-polish-keycaps");
  polish.replaceChildren();
  const key = s.polish_key || "";
  if (key) polish.append(Object.assign(document.createElement("kbd"), { textContent: key.replace("_", " ") }));
  else {
    // No key yet: say so in step 2 instead of leaving a gap, and link to where it is picked.
    polish.append(Object.assign(document.createElement("a"), {
      href: "#settings/text-polish",
      textContent: "a text command key (pick one first)",
    }));
  }
  const hint = document.getElementById("commands-keys-hint");
  hint.textContent = key ? "" : "The text command key is off, so commands cannot be started yet. Pick one under Text & Commands.";
  hint.hidden = Boolean(key);
}

async function loadCommands(revealName = null) {
  const { commands, starters } = await fetch("/api/commands").then((r) => r.json());
  commandCache = commands;
  const box = document.getElementById("commands-starters");
  document.getElementById("commands-builtin").hidden = !(starters && starters.length);
  box.replaceChildren(...(starters || []).map((name) => Object.assign(document.createElement("span"), {
    className: "commands-chip",
    textContent: name,
  })));
  renderCommands();
  renderCommandKeys();
  const saved = revealName && commands.find((c) => vocabFold(c.name) === vocabFold(revealName));
  const row = saved && document.querySelector(`#commands-list [data-id="${saved.id}"]`);
  if (row) row.scrollIntoView({ block: "nearest" });
}

function renderCommands() {
  const list = document.getElementById("commands-list");
  list.innerHTML = commandCache.length ? commandCache.map((c) => `
    <div class="commands-row" data-id="${c.id}">
      <input type="text" class="dict-input cmd-name" value="${escapeHtml(c.name)}" aria-label="When I say" maxlength="200">
      <textarea class="dict-input cmd-instruction" rows="2" aria-label="Do this with the text">${escapeHtml(c.instruction)}</textarea>
      <label class="settings-hint commands-default" title="Used when you tap the text command key without saying anything"><input type="checkbox" class="cmd-default"${c.is_default ? " checked" : ""}> Default</label>
      <button type="button" class="dict-delete cmd-delete" title="Remove" aria-label="Remove this command">&#10005;</button>
    </div>`).join("") : '<p class="nexus-empty">No commands yet.</p>';
}

// Save one row from its inputs. A refused save shows the error under the row and puts the saved values back.
async function saveCommandRow(row) {
  const id = Number(row.dataset.id);
  const before = commandCache.find((c) => c.id === id);
  const body = {
    id,
    name: row.querySelector(".cmd-name").value,
    instruction: row.querySelector(".cmd-instruction").value,
    is_default: row.querySelector(".cmd-default").checked,
  };
  let res;
  try {
    res = await postSetting("/api/commands", body).then((r) => r.json());
  } catch {
    res = { ok: false, error: "The command could not be saved." };
  }
  showNotice(row, "down", res.ok ? "" : res.error || "The command was refused.");
  if (!res.ok) {
    if (before) {
      row.querySelector(".cmd-name").value = before.name;
      row.querySelector(".cmd-instruction").value = before.instruction;
      row.querySelector(".cmd-default").checked = before.is_default;
    }
    return;
  }
  row.querySelector(".cmd-name").value = res.command.name; // tidied: spaces and slashes
  // Another command can no longer be the default: reload so every checkbox shows it.
  if (body.is_default !== Boolean(before && before.is_default)) loadCommands();
  else commandCache = commandCache.map((c) => (c.id === id ? res.command : c));
}

document.getElementById("commands-list").addEventListener("change", (e) => {
  const row = e.target.closest(".commands-row");
  if (row) saveCommandRow(row);
});

document.getElementById("commands-list").addEventListener("click", async (e) => {
  const button = e.target.closest(".cmd-delete");
  if (!button) return;
  const row = button.closest(".commands-row");
  await fetch(`/api/commands/${row.dataset.id}`, { method: "DELETE" });
  loadCommands();
});

document.getElementById("command-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const form = e.currentTarget;
  const name = document.getElementById("command-name").value;
  let res;
  try {
    res = await postSetting("/api/commands", {
      id: null,
      name,
      instruction: document.getElementById("command-instruction").value,
      is_default: document.getElementById("command-default").checked,
    }).then((r) => r.json());
  } catch {
    res = { ok: false, error: "The command could not be saved." };
  }
  showNotice(form, "down", res.ok ? "" : res.error || "The command was refused.");
  if (res.ok) {
    form.reset();
    loadCommands(res.command.name);
  }
});

// The keys can change on another page: draw them again whenever this page opens.
onSettingsPageOpen((id) => {
  if (id === "settings-card-commands") renderCommandKeys();
});
