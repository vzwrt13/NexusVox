"""The Settings > Commands page: its markup, its icon, and the script that draws and saves the rows (under Node)."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

_STATIC = Path(__file__).resolve().parents[1] / "src" / "nexusvox" / "dashboard" / "static"
HTML = (_STATIC / "index.html").read_text(encoding="utf-8")
CSS = (_STATIC / "style.css").read_text(encoding="utf-8")
SCRIPT = (_STATIC / "dashboard-settings-commands.js").read_text(encoding="utf-8")

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")


def _card(card_id: str) -> str:
    start = HTML.index(f'id="{card_id}"')
    return HTML[start : HTML.index('<div class="settings-card"', start + 10)]


def test_commands_is_a_settings_page_between_vocabulary_and_text_polish():
    links = re.findall(r'<a class="settings-link[^"]*" href="#settings/([a-z-]+)"', HTML)
    assert links[:4] == ["dictation", "vocabulary", "commands", "text-polish"]
    assert 'data-page="commands" data-card="settings-card-commands">Commands</a>' in HTML


def test_the_page_has_the_three_sections_and_the_two_column_labels():
    card = _card("settings-card-commands")
    for heading in ("How It Works", "Built-in Commands", "Your Commands"):
        assert f"<h3>{heading}</h3>" in card
    assert 'aria-label="When I say"' in card and 'aria-label="Do this with the text"' in card
    assert 'id="commands-hotkey-keycaps"' in card and 'id="commands-polish-keycaps"' in card
    assert 'href="#settings/dictation"' in card and 'href="#settings/text-polish"' in card  # change the keys


def test_the_vocabulary_page_no_longer_shows_presets_and_points_to_commands():
    card = _card("settings-card-vocabulary")
    assert "preset" not in card.lower()
    assert 'href="#settings/commands"' in card


def test_the_page_has_its_own_icon_in_the_core_duotone_colours():
    svg = (_STATIC / "icons" / "duotone-commands.svg").read_text(encoding="utf-8")
    assert "#6c5ce7" in svg and "#00d2a0" in svg
    assert 'url("icons/duotone-commands.svg")' in CSS
    assert CSS.count("duotone-commands.svg") == 2  # the navigation link and the page title


FAKE = """
const nodes = {};
function node(id) {
  return nodes[id] || (nodes[id] = {id, value: '', innerHTML: '', textContent: '', children: [],
    replaceChildren(...c) { this.children = c; }, append(...c) { this.children.push(...c); },
    addEventListener() {}, querySelector() { return null; }});
}
const document = {getElementById: node, querySelector: () => null, createElement: () => ({})};
const escapeHtml = (s) => String(s).replace(/"/g, '&quot;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const lastSettings = {hotkey_modifiers: ['ctrl', 'win'], hotkey_key: '', polish_key: 'P'};
const caps = [];
function renderKeycapsInto(el, modifiers, key) { caps.push([el.id, modifiers.join('+'), key]); }
function onSettingsPageOpen() {}
function showNotice() {}
function vocabFold(s) { return String(s); }
const Object = globalThis.Object;
"""


def _run(body: str):
    source = SCRIPT.split('document.getElementById("commands-list").addEventListener')[0]
    out = subprocess.run(
        ["node", "-e", f"{FAKE}\n{source}\n{body}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    ).stdout
    return json.loads(out)


@needs_node
def test_a_row_is_drawn_per_command_with_the_default_ticked_and_text_escaped():
    out = _run(
        "commandCache = [{id: 3, name: 'make <shorter> / mach kürzer', instruction: 'Be \"brief\"', is_default: true},"
        " {id: 4, name: 'zwei', instruction: 'x', is_default: false}];"
        "renderCommands(); console.log(JSON.stringify(node('commands-list').innerHTML));"
    )
    assert out.count('class="commands-row"') == 2 and 'data-id="3"' in out and 'data-id="4"' in out
    assert "make &lt;shorter&gt; / mach kürzer" in out and "Be &quot;brief&quot;" in out
    assert out.count(" checked>") == 1  # only the default


@needs_node
def test_no_commands_shows_the_empty_text():
    out = _run("commandCache = []; renderCommands(); console.log(JSON.stringify(node('commands-list').innerHTML));")
    assert "No commands yet." in out


@needs_node
def test_the_keycaps_follow_the_loaded_settings_and_a_missing_polish_key_is_explained():
    out = _run(
        "renderCommandKeys(); const first = [caps.slice(), node('commands-keys-hint').textContent];"
        "lastSettings.polish_key = ''; renderCommandKeys();"
        "console.log(JSON.stringify([first, node('commands-keys-hint').textContent]));"
    )
    assert out[0][0] == [["commands-hotkey-keycaps", "ctrl+win", ""]] and out[0][1] == ""
    assert "text command key is off" in out[1]


@needs_node
def test_without_a_polish_key_step_two_links_to_picking_one_and_the_hint_is_red():
    out = _run(
        "lastSettings.polish_key = ''; renderCommandKeys();"
        "console.log(JSON.stringify([node('commands-polish-keycaps').children[0], node('commands-keys-hint').hidden]));"
    )
    assert out[0]["href"] == "#settings/text-polish" and "pick one first" in out[0]["textContent"]
    assert out[1] is False
    card = _card("settings-card-commands")
    assert 'id="commands-keys-hint" class="settings-hint status-line down"' in card
    assert "Each change is saved when you leave the field." in card and "as you type" not in card


@needs_node
def test_the_built_in_block_is_hidden_when_no_starter_is_left():
    fetch = "global.fetch = async () => ({json: async () => ({commands: [], starters: %s})});"
    for starters, hidden in (("[]", True), ("['make shorter / mach kürzer']", False)):
        out = _run(
            fetch % starters
            + " loadCommands().then(() => console.log(JSON.stringify(node('commands-builtin').hidden)));"
        )
        assert out is hidden


def test_rows_save_through_the_shared_helper_on_change_and_delete_with_the_row_id():
    assert 'postSetting("/api/commands"' in SCRIPT and 'fetch("/api/commands", {' not in SCRIPT
    assert 'addEventListener("change"' in SCRIPT  # autosave
    assert "`/api/commands/${row.dataset.id}`" in SCRIPT and 'method: "DELETE"' in SCRIPT
    assert "confirm(" not in SCRIPT and "alert(" not in SCRIPT


def test_changing_the_polish_key_updates_the_settings_the_commands_page_reads():
    settings = (_STATIC / "dashboard-settings.js").read_text(encoding="utf-8")
    handler = settings[settings.index("polishKeySelect.addEventListener") : settings.index("meetingOwnLabelInput.add")]
    assert "rememberSettings(s)" in handler
