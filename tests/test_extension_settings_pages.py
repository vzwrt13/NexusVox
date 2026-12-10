"""Extension Settings pages and the tab badge: registration, what `/api/extensions` lists, and serving."""

import re

import pytest
from dashboard_js import STATIC
from flask import Blueprint, jsonify

from nexusvox.config import Config
from nexusvox.dashboard import _create_app
from nexusvox.dashboard.api import DashboardAPI
from nexusvox.extensions import (
    API_VERSION,
    CORE_SETTINGS_PAGES,
    MAX_ICON_CHARS,
    DashboardPanel,
    Extension,
    ExtensionRegistry,
    SettingsPage,
)


class PagesExtension(Extension):
    api_version = API_VERSION

    def __init__(self, name="pages", panels=(), pages=()):
        self.name = name
        self._panels = list(panels)
        self._pages = list(pages)

    def dashboard_panels(self):
        return self._panels

    def settings_pages(self):
        return self._pages


@pytest.fixture
def static(tmp_path):
    folder = tmp_path / "static"
    folder.mkdir()
    (folder / "settings.js").write_text("// page", encoding="utf-8")
    return folder


def registry_with(**kwargs) -> ExtensionRegistry:
    reg = ExtensionRegistry()
    assert reg.add(PagesExtension(**kwargs))
    return reg


def test_settings_pages_and_the_tab_badge_are_listed(static):
    reg = registry_with(
        panels=[DashboardPanel("ask", "Ask", static, badge="Pro"), DashboardPanel("plain", "Plain", static)],
        pages=[
            SettingsPage("app-modes", "App modes", static, badge="Pro"),
            SettingsPage("auto-summary", "Auto summary", static, script="summary.js", section_of="meetings"),
        ],
    )

    described = reg.describe()

    assert described["settings_pages"] == [
        {"id": "app-modes", "title": "App modes", "script": "/ext/app-modes/settings.js", "badge": "Pro"},
        {
            "id": "auto-summary",
            "title": "Auto summary",
            "script": "/ext/auto-summary/summary.js",
            "section_of": "meetings",
        },
    ]
    assert described["panels"][0]["badge"] == "Pro"
    assert "badge" not in described["panels"][1]


def test_an_icon_is_passed_through_the_extensions_route_and_an_empty_one_is_left_out(
    db, session_factory, static, no_config_save
):
    icon = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/></svg>'
    reg = registry_with(pages=[SettingsPage("modes", "Modes", static, icon=icon), SettingsPage("bare", "Bare", static)])
    api = DashboardAPI(session_factory, Config(), db=db, extensions=reg)

    with _create_app(api).test_client() as client:
        modes, bare = client.get("/api/extensions").get_json()["settings_pages"]

    assert modes["icon"] == icon
    assert "icon" not in bare


SVG_NS = 'xmlns="http://www.w3.org/2000/svg"'
CIRCLE = f'<svg {SVG_NS} viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/></svg>'


@pytest.mark.parametrize(
    "icon",
    [
        f"\n    {CIRCLE}\n",
        f'\n<?xml version="1.0" encoding="UTF-8"?>\n<!-- exported by a design tool -->\n{CIRCLE}',
        "<svg viewBox='0 0 24 24' xmlns='http://www.w3.org/2000/svg'/>",
    ],
)
def test_an_icon_as_design_tools_and_triple_quotes_write_it_is_kept(static, caplog, icon):
    reg = registry_with(pages=[SettingsPage("modes", "Modes", static, icon=icon)])

    assert reg.describe()["settings_pages"][0]["icon"] == icon.strip()
    assert "default dot" not in caplog.text


@pytest.mark.parametrize(
    "icon, reason",
    [
        (None, "is not a string"),
        ("not svg", "is not well-formed XML"),
        (f"<svg {SVG_NS}><path></svg>", "is not well-formed XML"),
        ("<img src=x onerror=alert(1)>", "is not well-formed XML"),
        (f"<svg {SVG_NS}>\udcff</svg>", "is not well-formed XML"),
        ('<svg viewBox="0 0 24 24"><!-- http://www.w3.org/2000/svg --></svg>', "is not an <svg> element"),
        (f"<svgx {SVG_NS}/>", "is not an <svg> element"),
        ('<svg xmlns:svg="http://www.w3.org/2000/svg"/>', "is not an <svg> element"),
        (f"<svg {SVG_NS}>{' ' * MAX_ICON_CHARS}</svg>", "is longer than"),
    ],
)
def test_an_icon_that_cannot_be_drawn_is_left_out_and_the_page_stays(static, caplog, icon, reason):
    reg = registry_with(pages=[SettingsPage("modes", "Modes", static, icon=icon)])

    (page,) = reg.describe()["settings_pages"]

    assert page["id"] == "modes" and "icon" not in page
    assert reason in caplog.text


@pytest.mark.parametrize("icon", [None, "not svg", CIRCLE])
def test_the_icon_of_a_section_is_ignored(static, caplog, icon):
    reg = registry_with(pages=[SettingsPage("auto", "Auto", static, section_of="privacy", icon=icon)])

    (page,) = reg.describe()["settings_pages"]

    assert page["id"] == "auto" and "icon" not in page
    assert "icon" not in caplog.text


def test_without_extensions_or_without_the_hook_no_page_is_listed():
    assert ExtensionRegistry().describe()["settings_pages"] == []
    old = ExtensionRegistry()
    assert old.add(type("Old", (Extension,), {"name": "old", "api_version": API_VERSION}))
    assert old.describe()["settings_pages"] == []


@pytest.mark.parametrize(
    "broken, reason",
    [
        ({"id": "Bad Id"}, "malformed Settings page"),
        ({"title": ""}, "it has no title"),
        ({"static_dir": "relative/folder"}, "is not absolute"),
        ({"badge": None}, "badge is not a string"),
        ({"script": ""}, "script must be a file name"),
        ({"section_of": "meeting"}, "is not a core Settings page"),
    ],
)
def test_a_malformed_page_is_dropped_and_the_others_stay(static, caplog, broken, reason):
    page = SettingsPage(**{"id": "broken", "title": "Broken", "static_dir": static, **broken})

    reg = registry_with(pages=[page, SettingsPage("good", "Good", static)])

    assert [p.id for p in reg.settings_pages()] == ["good"]
    assert reason in caplog.text


def test_a_panel_with_a_badge_that_is_no_string_is_dropped(static, caplog):
    reg = registry_with(panels=[DashboardPanel("ask", "Ask", static, badge=None)])

    assert reg.panels() == []
    assert "badge is not a string" in caplog.text


def test_tabs_and_settings_pages_share_one_set_of_ids(static, caplog):
    reg = registry_with(
        panels=[DashboardPanel("same", "Tab", static)],
        pages=[SettingsPage("same", "Own clash", static), SettingsPage("page", "Page", static)],
    )
    assert reg.add(
        PagesExtension(
            "later", panels=[DashboardPanel("page", "Taken", static)], pages=[SettingsPage("same", "Taken", static)]
        )
    )

    assert [p.title for p in reg.panels()] == ["Tab"]
    assert [p.title for p in reg.settings_pages()] == ["Page"]
    assert caplog.text.count("is already taken") == 3


def test_a_raising_settings_pages_hook_skips_the_extension(caplog):
    class Raising(Extension):
        name = "raising"
        api_version = API_VERSION

        def settings_pages(self):
            raise RuntimeError("boom")

    reg = ExtensionRegistry()

    assert not reg.add(Raising())
    assert reg.settings_pages() == []
    assert "failed while registering" in caplog.text


def test_a_settings_page_serves_its_static_files_and_its_blueprint(db, session_factory, static, no_config_save):
    blueprint = Blueprint("modes_page", __name__)

    @blueprint.route("/hello")
    def hello():
        return jsonify({"hello": "page"})

    reg = registry_with(pages=[SettingsPage("app-modes", "App modes", static, blueprint=blueprint)])
    app = _create_app(DashboardAPI(session_factory, Config(), db=db, extensions=reg))

    with app.test_client() as client:
        assert client.get("/ext/app-modes/settings.js").data == b"// page"
        assert client.get("/api/ext/app-modes/hello").get_json() == {"hello": "page"}
        assert client.get("/ext/app-modes/../../conftest.py").status_code == 404
        assert client.get("/ext/unknown/settings.js").status_code == 404
        assert client.get("/api/extensions").get_json()["settings_pages"][0]["id"] == "app-modes"


def test_the_core_page_names_match_the_settings_navigation():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert tuple(re.findall(r'class="settings-link[^"]*" href="#settings/[\w-]+" data-page="([\w-]+)"', html)) == (
        CORE_SETTINGS_PAGES
    )


# ---- DashboardPanel.icon and DashboardPanel.last ----------------------------------------------------------------


def test_a_panel_icon_is_listed_trimmed_and_an_empty_one_is_left_out(static, caplog):
    reg = registry_with(
        panels=[DashboardPanel("ask", "Ask", static, icon=f"\n{CIRCLE}\n"), DashboardPanel("bare", "B", static)]
    )

    ask, bare = reg.describe()["panels"]

    assert ask["icon"] == CIRCLE
    assert "icon" not in bare and "last" not in bare
    assert not caplog.records


@pytest.mark.parametrize(
    "icon, reason",
    [
        (None, "is not a string"),
        ("not svg", "is not well-formed XML"),
        ("<svg>" + "x" * MAX_ICON_CHARS + "</svg>", "is longer than"),
        ('<svg viewBox="0 0 24 24"/>', "is not an <svg> element"),
    ],
)
def test_a_panel_icon_that_cannot_be_drawn_is_left_out_and_the_tab_stays(static, caplog, icon, reason):
    reg = registry_with(panels=[DashboardPanel("ask", "Ask", static, icon=icon)])

    (panel,) = reg.describe()["panels"]

    assert panel["id"] == "ask" and "icon" not in panel
    assert "keeps the default dot" in caplog.text and reason in caplog.text


def test_a_panel_that_asks_to_be_last_follows_the_others_whatever_the_registration_order(static):
    reg = ExtensionRegistry()
    reg.add(
        PagesExtension(
            "first", panels=[DashboardPanel("pro", "Pro", static, last=True), DashboardPanel("a", "A", static)]
        )
    )
    reg.add(
        PagesExtension(
            "second", panels=[DashboardPanel("b", "B", static), DashboardPanel("also-last", "Last", static, last=True)]
        )
    )

    panels = reg.describe()["panels"]

    assert [p["id"] for p in panels] == ["a", "b", "pro", "also-last"]
    assert [p.get("last") for p in panels] == [None, None, True, True]


def test_a_panel_last_that_is_not_a_bool_keeps_its_place_and_the_tab_stays(static, caplog):
    reg = registry_with(panels=[DashboardPanel("odd", "Odd", static, last="yes"), DashboardPanel("a", "A", static)])

    panels = reg.describe()["panels"]

    assert [p["id"] for p in panels] == ["odd", "a"] and all("last" not in p for p in panels)
    assert "last is not a bool" in caplog.text


def test_an_extension_written_without_the_new_fields_keeps_working(static):
    reg = registry_with(panels=[DashboardPanel("old", "Old", static, "panel.js", None, None, "Pro")])

    assert reg.describe()["panels"] == [{"id": "old", "title": "Old", "script": "/ext/old/panel.js", "badge": "Pro"}]


def test_the_extensions_route_lists_the_icon_and_the_order_of_the_panels(db, session_factory, static, no_config_save):
    reg = registry_with(
        panels=[DashboardPanel("pro", "Pro", static, icon=CIRCLE, last=True), DashboardPanel("a", "A", static)]
    )
    api = DashboardAPI(session_factory, Config(), db=db, extensions=reg)

    with _create_app(api).test_client() as client:
        panels = client.get("/api/extensions").get_json()["panels"]

    assert [p["id"] for p in panels] == ["a", "pro"]
    assert panels[1]["icon"] == CIRCLE and panels[1]["last"] is True
