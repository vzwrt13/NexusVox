"""What extensions draw into the page, run under Node with the stand-in DOM of tests/fake_dom.js: Settings pages
and sections, the tab badge and the locked preview."""

import json
from urllib.parse import unquote

from dashboard_js import STATIC
from test_dashboard_fixes_js import (  # noqa: F401 - pytestmark skips without Node
    FAKE_DOM,
    _fn,
    _source,
    pytestmark,
    run,
)

UI = (STATIC / "dashboard-extension-ui.js").read_text(encoding="utf-8")


def _section(source: str, start: str, end: str) -> str:
    return source[source.index(start) : source.index(end)]


# The Settings tab as index.html lays it out (three of its pages), the real page and search code, then the file under
# test. `scripts()` lists the extension scripts added to the page so far.
def settings_page(body: str):
    core = _source("dashboard-core.js")
    settings = _source("dashboard-settings.js")
    return run(
        FAKE_DOM
        + """
const window = { NexusVoxExt: {} };
console.error = () => {};
const warned = []; console.warn = (...a) => warned.push(a);
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
const pushPage = () => {};
page([["tab-settings", "section"], ["settings-search", "input"], ["settings-no-match", "p"]]);
const nav = document.createElement("nav"); nav.id = "settings-nav";
const pages = document.createElement("div"); pages.id = "settings-pages";
document.body.append(nav, pages);
for (const [slug, cardId] of [["dictation", "settings-card-dictation"], ["meetings", "meeting-settings-card"],
    ["privacy", "settings-card-privacy"]]) {
  const link = document.createElement("a"); link.className = "settings-link";
  link.dataset.page = slug; link.dataset.card = cardId; link.textContent = slug; nav.append(link);
  const card = document.createElement("div"); card.className = "settings-card"; card.id = cardId; pages.append(card);
}
document.getElementById("settings-card-dictation").classList.add("active");
const scripts = () => document.head.children.map((s) => s.src);
const PAGES = [
  { id: "modes", title: "App modes", script: "/ext/modes/settings.js", badge: "Pro" },
  { id: "summary", title: "Auto summary", script: "/ext/summary/settings.js", section_of: "meetings" },
];
"""
        + _section(core, "const STATUS_STATES", "// A status line with an action")
        + _fn(core, "actionButton")
        + _fn(core, "extensionBadge")
        + _section(settings, "// -- Settings pages and search", '// "Run the first-run setup again"')
        + UI
        + body
    )


def test_a_page_is_listed_before_privacy_with_its_badge_and_a_section_joins_its_core_page():
    result = settings_page("""
    addSettingsPages(PAGES);
    const card = document.getElementById("settings-card-ext-modes");
    const meetings = document.getElementById("meeting-settings-card");
    out({
      nav: nav.children.map((l) => l.dataset.page),
      cards: pages.children.map((c) => c.id),
      href: nav.querySelector('[data-page="ext-modes"]').href,
      badges: [nav, card].map((el) => el.querySelector(".pro-label").textContent),
      section: [meetings.children[0].className, meetings.querySelector(".nexus-section-title").textContent],
      scripts: scripts(),
    });
    """)
    assert result == {
        "nav": ["dictation", "meetings", "ext-modes", "privacy"],
        "cards": [
            "settings-card-dictation",
            "meeting-settings-card",
            "settings-card-ext-modes",
            "settings-card-privacy",
        ],
        "href": "#settings/ext-modes",
        "badges": ["Pro", "Pro"],
        "section": ["settings-sub", "Auto summary"],
        "scripts": [],
    }


def test_an_icon_becomes_an_image_on_the_link_and_the_card_and_never_markup():
    svg = '<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><script>alert(2)</script></svg>'
    result = settings_page(f"""
    addSettingsPages([{{ ...PAGES[0], icon: {json.dumps(svg)} }}, {{ id: "bare", title: "Bare", script: "/b.js" }}]);
    const link = (id) => nav.querySelector(`[data-page="ext-${{id}}"]`);
    const card = document.getElementById("settings-card-ext-modes");
    out({{
      images: [link("modes"), card].map((el) => el.style.getPropertyValue("--ext-icon")),
      marked: [link("modes"), card, link("bare")].map((el) => el.classList.contains("has-icon")),
      bare: link("bare").style.getPropertyValue("--ext-icon"),
      markup: [nav, pages].flatMap((root) => root.all()).filter((e) => e.innerHTML || e.tagName === "SVG").length,
    }});
    """)
    image = result["images"][0]
    assert image.startswith('url("data:image/svg+xml,') and image.endswith('")')
    encoded = image[len('url("data:image/svg+xml,') : -len('")')]
    assert unquote(encoded) == svg and not set(encoded) & set('"<>\\\n')
    assert result["images"][1] == image
    assert result["marked"] == [True, True, False]
    assert result["bare"] == "" and result["markup"] == 0


def test_a_page_loads_its_script_when_first_shown_and_draws_once():
    result = settings_page("""
    addSettingsPages(PAGES);
    let draws = 0;
    nav.querySelector('[data-page="ext-modes"]').click();
    showSettingsPageBySlug("ext-modes");
    const added = scripts();
    const render = (c) => { draws += 1; c.textContent = "Modes"; };
    const ok = window.NexusVoxExt.registerSettingsPage("modes", render);
    window.NexusVoxExt.registerSettingsPage("modes", render);
    showSettingsPageBySlug("ext-modes");
    out({ added, ok, draws, after: scripts().length, unknown: window.NexusVoxExt.registerSettingsPage("nope", render),
      shown: document.getElementById("settings-card-ext-modes").classList.contains("active"),
      text: document.getElementById("settings-card-ext-modes").querySelector(".ext-settings-content").textContent });
    """)
    assert result == {
        "added": ["/ext/modes/settings.js"],
        "ok": True,
        "draws": 1,
        "after": 1,
        "unknown": False,
        "shown": True,
        "text": "Modes",
    }


def test_a_section_loads_with_its_core_page_also_from_the_sidebar_button():
    result = settings_page("""
    addSettingsPages(PAGES);
    openShownSettingsExtensions();
    const onDictation = scripts().length;
    document.getElementById("settings-card-dictation").classList.remove("active");
    document.getElementById("meeting-settings-card").classList.add("active");
    openShownSettingsExtensions();
    out([onDictation, scripts()]);
    """)
    assert result == [0, ["/ext/summary/settings.js"]]


def test_a_page_registered_by_another_entrys_script_needs_no_script_of_its_own():
    result = settings_page("""
    addSettingsPages(PAGES);
    window.NexusVoxExt.registerSettingsPage("summary", (c) => { c.textContent = "On"; });
    const before = document.getElementById("meeting-settings-card").textContent;
    showSettingsPageBySlug("meetings");
    out([before, document.getElementById("meeting-settings-card").textContent, scripts()]);
    """)
    assert result == ["Auto summary", "Auto summaryOn", []]


def test_a_failing_script_or_render_says_so_and_searching_loads_every_page():
    result = settings_page("""
    addSettingsPages(PAGES);
    const search = document.getElementById("settings-search");
    search.value = "app";
    search.dispatch("input");
    const added = scripts();
    window.NexusVoxExt.registerSettingsPage("modes", () => { throw new Error("boom"); });
    document.head.children[1].onerror();
    out([added,
      document.getElementById("settings-card-ext-modes").querySelector(".ext-settings-content").textContent,
      document.getElementById("meeting-settings-card").querySelector(".ext-settings-content").textContent]);
    """)
    assert result == [
        ["/ext/modes/settings.js", "/ext/summary/settings.js"],
        "This page failed to load.",
        "This page failed to load.",
    ]


def test_a_section_of_a_page_that_is_not_there_is_left_out():
    result = settings_page("""
    addSettingsPages([{ id: "x", title: "X", script: "/ext/x/settings.js", section_of: "advanced" }]);
    out([Object.keys(settingsExtensions), nav.children.length, pages.children.length]);
    """)
    assert result == [[], 3, 3]


def test_the_locked_preview_shows_badge_sentence_image_and_the_extensions_button():
    result = settings_page("""
    const box = document.createElement("div"); box.textContent = "old";
    const calls = [];
    let release;
    const block = window.NexusVoxExt.lockedPreview(box, {
      text: "Pro writes in the style of the app you dictate into.", image: "/ext/modes/example.png",
      imageAlt: "App modes with sample data",
      onTry: (button) => { calls.push(button.disabled); return new Promise((resolve) => { release = resolve; }); },
    });
    const [badge, sentence, image, button, status] = block.children;
    (async () => {
      const running = button.onclick();
      const busy = button.disabled;
      release();
      await running;
      const drawn = [box.children.length, badge.textContent, sentence.textContent, image.src, image.alt,
        button.textContent, button.className, status.hidden];
      image.dispatch("error");
      out({ drawn, calls, busy, free: button.disabled, left: block.children.includes(image) });
    })();
    """)
    assert result == {
        "drawn": [
            1,
            "Pro",
            "Pro writes in the style of the app you dictate into.",
            "/ext/modes/example.png",
            "App modes with sample data",
            "Try 7 days",
            "btn btn-tint btn-sm",
            True,
        ],
        "calls": [True],
        "busy": True,
        "free": False,
        "left": False,
    }


def test_the_locked_preview_without_an_image_reports_a_failing_trial_action():
    result = settings_page("""
    const box = document.createElement("div");
    const block = window.NexusVoxExt.lockedPreview(box, {
      text: "Locked.", badge: "", onTry: async () => { throw new Error("offline"); },
    });
    const [sentence, button, status] = block.children; // no badge: the title above carries it
    (async () => {
      await button.onclick();
      out([sentence.textContent, block.querySelectorAll("img").length, status.hidden, status.textContent,
        status.classList.contains("down"), button.disabled]);
    })();
    """)
    assert result == ["Locked.", 0, False, "That did not work. Please try again.", True, False]


def test_an_extension_tab_carries_its_badge_and_settings_pages_are_added():
    core = _source("dashboard-core.js")
    result = run(
        FAKE_DOM
        + """
    const tabs = document.createElement("nav"); tabs.className = "tabs";
    const main = document.createElement("main");
    document.body.append(tabs, main);
    page([["tab-recordings", "section"]]);
    const extensionPanels = {};
    let extensionExports = [], extensionUploadActions = [];
    const bindTab = () => {};
    const added = [];
    const addSettingsPages = (list) => added.push(...list.map((p) => p.id));
    """
        + _fn(core, "extensionBadge")
        + _fn(core, "loadExtensions", True)
        + """
    replies.set("/api/extensions", {
      panels: [{ id: "ask", title: "Ask", script: "/ext/ask/panel.js", badge: "Pro" },
               { id: "plain", title: "Plain", script: "/ext/plain/panel.js" }],
      settings_pages: [{ id: "modes" }],
    });
    const shown = () => tabs.children.map((b) => [b.dataset.tab, b.textContent, b.children.length]);
    loadExtensions().then(() => out([shown(), added]));
    """
    )
    assert result == [[["ext-ask", "AskPro", 1], ["ext-plain", "Plain", 0]], ["modes"]]


def test_an_extension_tab_with_an_icon_draws_it_as_an_image_and_one_without_keeps_the_dot():
    core = _source("dashboard-core.js")
    svg = '<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><script>alert(2)</script></svg>'
    result = run(
        FAKE_DOM
        + """
    const tabs = document.createElement("nav"); tabs.className = "tabs";
    const main = document.createElement("main");
    document.body.append(tabs, main);
    page([["tab-recordings", "section"]]);
    const extensionPanels = {};
    let extensionExports = [], extensionUploadActions = [];
    const bindTab = () => {};
    const addSettingsPages = () => {};
    """
        + _fn(core, "extensionBadge")
        + _fn(UI, "setExtensionIcon")
        + _fn(core, "loadExtensions", True)
        + f"""
    replies.set("/api/extensions", {{
      panels: [{{ id: "ask", title: "Ask", script: "/ext/ask/panel.js", badge: "Pro", icon: {json.dumps(svg)} }},
               {{ id: "plain", title: "Plain", script: "/ext/plain/panel.js" }}],
    }});
    loadExtensions().then(() => out(tabs.children.map((b) => [
      b.dataset.tab, b.classList.contains("has-icon"), b.style.getPropertyValue("--ext-icon"), b.children.length,
      b.innerHTML,
    ])));
    """
    )
    (ask, plain) = result
    assert ask[:2] == ["ext-ask", True] and ask[3] == 1  # the badge stays next to the title
    image = ask[2]
    assert image.startswith('url("data:image/svg+xml,') and image.endswith('")')
    assert unquote(image[len('url("data:image/svg+xml,') : -len('")')]) == svg
    assert "<svg" not in ask[4]  # the markup never enters the page
    assert plain == ["ext-plain", False, "", 0, ""]


def test_an_async_render_that_fails_says_so_and_the_search_looks_again_when_it_is_done():
    result = settings_page("""
    addSettingsPages(PAGES);
    let searches = 0;
    const original = applySettingsSearch;
    applySettingsSearch = () => { searches += 1; original(); };
    const search = document.getElementById("settings-search");
    search.value = "x";
    search.dispatch("input");
    const afterInput = searches;
    window.NexusVoxExt.registerSettingsPage("modes", async () => { await tick(); throw new Error("offline"); });
    window.NexusVoxExt.registerSettingsPage("summary", async (c) => { await tick(); c.textContent = "late"; });
    const during = searches;
    (async () => {
      await tick(); await tick();
      out([afterInput, during, searches,
        document.getElementById("settings-card-ext-modes").querySelector(".ext-settings-content").textContent,
        document.getElementById("meeting-settings-card").querySelector(".ext-settings-content").textContent]);
    })();
    """)
    assert result == [0, 0, 2, "This page failed to load.", "late"]


def test_a_locked_preview_without_a_trial_action_is_valid_and_silent():
    result = settings_page("""
    const box = document.createElement("div");
    const block = window.NexusVoxExt.lockedPreview(box, { text: "Just a note." });
    const wrong = document.createElement("div");
    const withWrong = window.NexusVoxExt.lockedPreview(wrong, { text: "x", onTry: "later" });
    out([block.children.map((c) => c.className), withWrong.children.length, warned.length]);
    """)
    assert result == [["pro-label", "locked-preview-text"], 2, 1]
