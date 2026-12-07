/* NexusVox Dashboard — What extensions draw into the page: Settings pages and the locked preview (docs/EXTENSIONS.md) */

// ── Extension Settings pages ─────────────────────────────────────────
// id -> {script, cardId, container, render, requested, drawn}: one per `SettingsPage`, a page of its own or a section
// on a core page (`section_of`). `cardId` is the Settings card it is on.
const settingsExtensions = {};

function addSettingsPages(pages) {
  for (const page of pages) {
    try {
      addSettingsPage(page);
    } catch (err) {
      console.error("Extension Settings page failed:", page.title, err);
    }
  }
}

function addSettingsPage({ id, title, script, badge, section_of: sectionOf, icon }) {
  const heading = document.createElement("h4");
  heading.className = "nexus-section-title";
  heading.append(title);
  if (badge) heading.append(extensionBadge(badge));
  const container = document.createElement("div");
  container.className = "ext-settings-content";
  const cardId = sectionOf
    ? addSettingsSection(sectionOf, heading, container)
    : addSettingsCard(id, title, badge, icon, heading, container);
  if (!cardId) return;
  settingsExtensions[id] = { script, cardId, container, render: null, requested: false, drawn: false };
}

// A section at the end of the core page `slug`; null when the page has no such Settings page.
function addSettingsSection(slug, heading, container) {
  const link = settingsLinks().find((l) => l.dataset.page === slug);
  const card = link && document.getElementById(link.dataset.card);
  if (!card) return null;
  const section = document.createElement("div");
  section.className = "settings-sub";
  section.append(heading, container);
  card.append(section);
  return card.id;
}

// A page of its own, listed before Privacy so that the utility pages stay last.
function addSettingsCard(id, title, badge, icon, heading, container) {
  const card = document.createElement("div");
  card.className = "settings-card settings-ext-card";
  card.id = "settings-card-ext-" + id;
  card.append(heading, container);
  const link = document.createElement("a");
  link.className = "settings-link settings-ext-link";
  link.href = "#settings/ext-" + id;
  link.dataset.page = "ext-" + id;
  link.dataset.card = card.id;
  link.append(title);
  if (badge) link.append(extensionBadge(badge));
  document.getElementById("settings-pages").insertBefore(card, document.getElementById("settings-card-privacy"));
  const privacy = settingsLinks().find((l) => l.dataset.page === "privacy");
  document.getElementById("settings-nav").insertBefore(link, privacy);
  if (icon) [link, card].forEach((el) => setExtensionIcon(el, icon));
  bindSettingsLink(link);
  return card.id;
}

// The extension's SVG only ever becomes an image (style.css draws `--ext-icon` where a core page has its icon):
// a browser runs no script and loads nothing from inside an image, so the markup never enters the page.
function setExtensionIcon(el, svg) {
  el.style.setProperty("--ext-icon", `url("data:image/svg+xml,${encodeURIComponent(svg)}")`);
  el.classList.add("has-icon");
}

// The script of an entry is fetched when its page is first shown (or searched), like an extension tab's.
function requestSettingsExtension(entry) {
  if (entry.requested) return;
  entry.requested = true;
  if (entry.render) {
    drawSettingsExtension(entry); // another entry's script registered this one too
    return;
  }
  const script = document.createElement("script");
  script.src = entry.script;
  script.onerror = () => {
    entry.container.textContent = "This page failed to load.";
  };
  document.head.appendChild(script);
}

// `render` may be async: a rejection shows the failure line like a throw, and the search looks again once the
// content is there (it ran before the content existed).
async function drawSettingsExtension(entry) {
  if (entry.drawn) return;
  entry.drawn = true;
  try {
    await Promise.resolve(entry.render(entry.container));
  } catch (err) {
    console.error("Extension Settings page failed:", entry.script, err);
    entry.container.textContent = "This page failed to load.";
  }
  if (document.getElementById("settings-search").value) applySettingsSearch();
}

function openSettingsExtensions(cardId) {
  Object.values(settingsExtensions).filter((e) => e.cardId === cardId).forEach(requestSettingsExtension);
}

// For the sidebar's Settings button, which shows the tab with the page that was open, without opening a page.
function openShownSettingsExtensions() {
  const card = settingsCards().find((c) => c.classList.contains("active"));
  if (card) openSettingsExtensions(card.id);
}

onSettingsPageOpen(openSettingsExtensions);
document.getElementById("settings-search").addEventListener("input", (e) => {
  if (e.target.value.trim()) Object.values(settingsExtensions).forEach(requestSettingsExtension);
});

// ── Locked preview ───────────────────────────────────────────────────
// What an extension shows in place of a feature it has locked. The core knows nothing about licences: the extension
// decides when to show this and what "Try 7 days" does.
function lockedPreview(container, { text = "", image = "", imageAlt = "", badge = "Pro", onTry } = {}) {
  const block = document.createElement("div");
  block.className = "locked-preview";
  const sentence = document.createElement("p");
  sentence.className = "locked-preview-text";
  sentence.textContent = text;
  if (badge) block.append(extensionBadge(badge)); // "" under a title that carries the badge already
  block.append(sentence);
  if (image) {
    const example = document.createElement("img");
    example.className = "locked-preview-image";
    example.src = image;
    example.alt = imageAlt;
    example.addEventListener("error", () => example.remove()); // no broken-image frame
    block.append(example);
  }
  if (typeof onTry === "function") {
    const status = document.createElement("p");
    status.setAttribute("role", "status");
    status.hidden = true;
    const button = actionButton("Try 7 days", async () => {
      button.disabled = true;
      status.hidden = true;
      try {
        await onTry(button);
      } catch (err) {
        console.error("The locked preview's trial action failed:", err);
        setStatus(status, "down", "That did not work. Please try again.");
        status.hidden = false;
      } finally {
        button.disabled = false;
      }
    });
    block.append(button, status);
  } else if (onTry !== undefined) {
    console.warn("lockedPreview: onTry must be a function; the block has no button.");
  }
  container.replaceChildren(block);
  return block;
}

Object.assign(window.NexusVoxExt, {
  // A Settings page script registers what its page shows: render(container), run when the page is first shown.
  registerSettingsPage(id, render) {
    const entry = settingsExtensions[id];
    if (!entry || typeof render !== "function") return false;
    entry.render = render;
    if (entry.requested) drawSettingsExtension(entry);
    return true;
  },
  lockedPreview,
});
