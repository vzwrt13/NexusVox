/* NexusVox Dashboard — Page start: experimental features, tab wiring, DOMContentLoaded loaders. Loads last. */

// ── Experimental features ────────────────────────────────────────────
// Features that are not part of v1 are hidden in index.html (`data-feature`) and have no endpoint unless
// `[experimental]` in config.toml turns them on; the page shows what the server says is on.
async function loadFeatures() {
  try {
    const r = await fetch("/api/features");
    if (!r.ok) throw new Error("HTTP " + r.status);
    FEATURES = await r.json();
  } catch (err) {
    console.error("Could not load the experimental feature flags; experimental features stay hidden:", err);
    FEATURES = {};
  }
  document.querySelectorAll("[data-feature]").forEach((el) => {
    el.hidden = !FEATURES[el.dataset.feature];
  });
}

// ── Init ─────────────────────────────────────────────────────────────
// The tabs go live here, not in core: by now every file their handlers call has run.
document.querySelectorAll(".tab[data-tab]").forEach(bindTab); // the Help link is a plain link, not a tab
window.addEventListener("hashchange", restoreTabFromHash);
// Back on the first page: see guardHistory. The marker entry steps forward at once, so the page stays put.
window.addEventListener("popstate", (e) => {
  if (e.state && e.state.nv === "start") history.forward();
});
// The first click or key press arms the guard; the Back button of a mouse or Alt+Left must not arm it, they are the
// request to go back (a browser tab opened from another page can still be left that way until the user acts).
document.addEventListener("pointerdown", (e) => { if (e.button === 0) guardHistory(); }, { capture: true });
document.addEventListener("keydown", (e) => { if (!e.altKey) guardHistory(); }, { capture: true });

document.addEventListener("DOMContentLoaded", () => {
  featuresReady = loadFeatures();
  // Before the tab loaders: extensions and the hash live in core, so a tab file that failed cannot take them along.
  // `/api/settings` decides whether the Review tab shows, so a link to it waits for that one reply (a failed read
  // leaves the tab hidden), not for the model, command and vocabulary lists `loadSettings` fetches after it.
  settingsReady = loadSettings();
  Promise.all([featuresReady, loadExtensions(), settingsRead]).then(restoreTabFromHash).finally(markHistoryReady);
  loadMeetingSettings();
  openSetupOnFreshInstall();
});
