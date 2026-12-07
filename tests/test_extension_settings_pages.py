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
        ({"icon": None}, "icon is not SVG markup"),
        ({"icon": "<img src=x onerror=alert(1)>"}, "icon is not SVG markup"),
        ({"icon": '<svg viewBox="0 0 24 24"></svg>'}, "icon is not SVG markup"),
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
