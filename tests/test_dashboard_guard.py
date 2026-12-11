"""Access checks of the dashboard server: Host, Origin and the session cookie."""

from __future__ import annotations

import time

import pytest

from nexusvox.config import Config
from nexusvox.dashboard import _PORT, _create_app
from nexusvox.dashboard.api import DashboardAPI
from nexusvox.dashboard.guard import COOKIE_NAME, LAUNCH_PARAM, LAUNCH_TTL_S

HOST = f"127.0.0.1:{_PORT}"


@pytest.fixture
def app(db, session_factory):
    return _create_app(DashboardAPI(session_factory, Config(), db=db))


@pytest.fixture
def guard(app):
    return app.extensions["nexusvox_guard"]


class _Client:
    """A client with its own host and cookie; it does not use the signed-in helper from conftest."""

    def __init__(self, app, cookie: str | None = None, host: str = HOST) -> None:
        self._client = app.test_client()
        self._client.delete_cookie(COOKIE_NAME, domain="127.0.0.1")
        self.host = host
        if cookie is not None:
            self._client.set_cookie(COOKIE_NAME, cookie, domain=host.split(":")[0])

    def _call(self, method, path, **kwargs):
        return getattr(self._client, method)(path, base_url=f"http://{self.host}", **kwargs)

    def get(self, path, **kwargs):
        return self._call("get", path, **kwargs)

    def post(self, path, **kwargs):
        return self._call("post", path, **kwargs)


def _client(app, cookie: str | None = None, host: str = HOST) -> _Client:
    return _Client(app, cookie, host)


def test_valid_request_passes(app, guard):
    assert _client(app, guard.session_token).get("/api/dictionary").status_code == 200


def test_missing_token_is_rejected(app):
    client = _client(app)
    assert client.get("/api/dictionary").status_code == 403
    assert client.post("/api/models/switch", json={"model": "x"}).status_code == 403
    assert client.get("/").status_code == 403


def test_wrong_token_is_rejected(app):
    assert _client(app, "not-the-token").get("/api/dictionary").status_code == 403


@pytest.mark.parametrize("host", ["evil.example.com", "evil.example.com:47392", "127.0.0.1", "127.0.0.1:1234"])
def test_foreign_host_is_rejected_even_with_token(app, guard, host):
    client = _client(app, guard.session_token, host)
    assert client.get("/api/dictionary").status_code == 403


def test_localhost_host_is_accepted(app, guard):
    client = _client(app, guard.session_token, f"localhost:{_PORT}")
    assert client.get("/api/dictionary").status_code == 200


def test_cross_origin_is_rejected_even_with_token(app, guard):
    client = _client(app, guard.session_token)
    assert client.get("/api/dictionary", headers={"Origin": "https://evil.example.com"}).status_code == 403
    assert client.post("/api/models/switch", json={}, headers={"Origin": "null"}).status_code == 403


def test_same_origin_is_accepted(app, guard):
    client = _client(app, guard.session_token)
    assert client.get("/api/dictionary", headers={"Origin": f"http://{HOST}"}).status_code == 200


def test_launch_secret_is_traded_for_the_cookie_once(app, guard):
    secret = guard.new_launch_secret()
    client = _client(app)
    first = client.get(f"/?{LAUNCH_PARAM}={secret}&tab=meetings")
    assert first.status_code == 302
    assert first.headers["Location"].endswith("/#meetings")
    cookie = first.headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    assert client._client.get("/api/dictionary", base_url=f"http://{HOST}").status_code == 200  # cookie jar holds it

    assert _client(app).get(f"/?{LAUNCH_PARAM}={secret}").status_code == 403  # spent


def test_unknown_launch_secret_is_rejected(app):
    assert _client(app).get(f"/?{LAUNCH_PARAM}=guess").status_code == 403


def test_cross_port_same_site_request_is_rejected(app, guard):
    """A page on another localhost port is same-site: the cookie rides along, but it is not same-origin."""
    client = _client(app, guard.session_token)
    assert client.get("/api/dictionary", headers={"Sec-Fetch-Site": "same-site"}).status_code == 403
    assert client.get("/api/dictionary", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.get("/api/dictionary", headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200
    assert client.get("/", headers={"Sec-Fetch-Site": "none"}).status_code == 200  # typed or bookmarked


def test_api_refusal_is_json_the_script_recognises(app):
    resp = _client(app).get("/api/extensions")
    assert resp.status_code == 403
    assert resp.headers["X-NexusVox-Denied"] == "1"
    assert resp.get_json()["denied"] is True
    page = _client(app).get("/")
    assert page.headers["X-NexusVox-Denied"] == "1" and page.mimetype == "text/html"


def test_launch_secret_expires(app, guard, monkeypatch):
    secret = guard.new_launch_secret()
    clock = time.monotonic()
    monkeypatch.setattr("nexusvox.dashboard.guard.time.monotonic", lambda: clock + LAUNCH_TTL_S + 1)
    assert _client(app).get(f"/?{LAUNCH_PARAM}={secret}").status_code == 403
    guard.new_launch_secret()
    assert len(guard._launch_secrets) == 1  # the expired one is dropped when a new one is minted


@pytest.mark.parametrize("tab", ["meetings", "a-b-1"])
def test_good_tab_goes_into_the_redirect(app, guard, tab):
    resp = _client(app).get(f"/?{LAUNCH_PARAM}={guard.new_launch_secret()}&tab={tab}")
    assert resp.headers["Location"].endswith(f"/#{tab}")


@pytest.mark.parametrize("tab", ["%0D%0Aevil", "A%20B", "x" * 40, "a/b"])
def test_odd_tab_is_dropped_and_the_secret_still_works(app, guard, tab):
    resp = _client(app).get(f"/?{LAUNCH_PARAM}={guard.new_launch_secret()}&tab={tab}")
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/") and "#" not in resp.headers["Location"]


def test_extension_routes_are_covered(db, session_factory, tmp_path):
    """The routes an extension mounts (backend blueprint and panel files) sit behind the same hook."""
    from test_extensions import DummyExtension

    from nexusvox.extensions import ExtensionRegistry

    static = tmp_path / "panel-static"
    static.mkdir()
    (static / "panel.js").write_text("// panel", encoding="utf-8")
    registry = ExtensionRegistry()
    assert registry.add(DummyExtension(static))
    app = _create_app(DashboardAPI(session_factory, Config(), db=db, extensions=registry))
    token = app.extensions["nexusvox_guard"].session_token

    for url in ("/api/ext/dummy-tab/hello", "/ext/dummy-tab/panel.js"):
        assert _client(app).get(url).status_code == 403, url
        assert _client(app, "wrong").get(url).status_code == 403, url
        assert _client(app, token).get(url).status_code == 200, url
        assert _client(app, token, "evil.example.com").get(url).status_code == 403, url


def test_every_route_without_arguments_is_refused_without_the_cookie(app):
    client = _client(app)
    for rule in app.url_map.iter_rules():
        if "GET" in rule.methods and not rule.arguments:
            assert client.get(rule.rule).status_code == 403, rule.rule


def test_a_busy_port_means_no_browser_and_no_started_flag(db, monkeypatch):
    import nexusvox.dashboard as dashboard

    def busy(*args, **kwargs):
        raise OSError("address in use")

    opened: list[str] = []
    monkeypatch.setattr(dashboard, "_make_server", busy)
    monkeypatch.setattr(dashboard, "show_message", lambda *a, **k: None)
    monkeypatch.setattr(dashboard.webbrowser, "open", opened.append)
    monkeypatch.setattr(dashboard, "_server_started", False)
    monkeypatch.setattr(dashboard, "_start_failed", False)
    monkeypatch.setattr(dashboard, "_api", None)
    monkeypatch.setattr(dashboard, "_guard", None)
    monkeypatch.setattr(dashboard.DashboardAPI, "sweep_meeting_leftovers", lambda self: None)

    dashboard.open_dashboard(db, Config())

    assert opened == []
    assert dashboard._server_started is False


def _fresh_dashboard(db, monkeypatch):
    import nexusvox.dashboard as dashboard

    shown: list[str] = []
    opened: list[str] = []
    monkeypatch.setattr(dashboard, "show_message", shown.append)
    monkeypatch.setattr(dashboard.webbrowser, "open", opened.append)
    monkeypatch.setattr(dashboard, "_server_started", False)
    monkeypatch.setattr(dashboard, "_start_failed", False)
    monkeypatch.setattr(dashboard, "_api", None)
    monkeypatch.setattr(dashboard, "_guard", None)
    monkeypatch.setattr(dashboard, "_port", dashboard._PORT)
    monkeypatch.setattr(dashboard.DashboardAPI, "sweep_meeting_leftovers", lambda self: None)
    return dashboard, shown, opened


def test_a_held_port_falls_back_to_another_and_opens_that_one(db, monkeypatch):
    import socket

    dashboard, shown, opened = _fresh_dashboard(db, monkeypatch)
    started: list[int] = []

    class FakeServer:
        def serve_forever(self):
            pass

    def fake_make_server(port, wsgi_app):
        started.append(port)
        return FakeServer()

    with socket.socket() as probe:  # a port nobody holds, standing in for the usual one
        probe.bind(("127.0.0.1", 0))
        free = probe.getsockname()[1]
    monkeypatch.setattr(dashboard, "_PORT", free)
    monkeypatch.setattr(dashboard, "_FALLBACK_PORTS", (free + 1, free + 2))

    def make(port, wsgi_app):
        if port == free:
            raise OSError("address in use")
        return fake_make_server(port, wsgi_app)

    monkeypatch.setattr(dashboard, "_make_server", make)
    dashboard.open_dashboard(db, Config())

    assert started == [free + 1]
    assert len(opened) == 1 and opened[0].startswith(f"http://127.0.0.1:{free + 1}/?launch=")
    assert shown == []


def test_every_port_held_shows_one_message_and_is_not_retried(db, monkeypatch):
    dashboard, shown, opened = _fresh_dashboard(db, monkeypatch)
    attempts: list[int] = []

    def busy(port, wsgi_app):
        attempts.append(port)
        raise OSError("address in use")

    monkeypatch.setattr(dashboard, "_make_server", busy)

    dashboard.open_dashboard(db, Config())
    first_api = dashboard.running_dashboard_api()
    tried = len(attempts)
    dashboard.open_dashboard(db, Config())

    assert opened == []
    assert dashboard._server_started is False
    assert len(shown) == 1 and "port" in shown[0]
    assert len(attempts) == tried  # not probed again
    assert dashboard.running_dashboard_api() is first_api  # one API, so one meeting session


def _free_ports(count):
    import socket

    socks = [socket.socket() for _ in range(count)]
    try:
        for sock in socks:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in socks]
    finally:
        for sock in socks:
            sock.close()


def test_real_held_port_falls_back_and_serves(db, monkeypatch):
    import socket
    import urllib.request

    dashboard, shown, opened = _fresh_dashboard(db, monkeypatch)
    first, second = _free_ports(2)
    monkeypatch.setattr(dashboard, "_PORT", first)
    monkeypatch.setattr(dashboard, "_FALLBACK_PORTS", (second,))
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", first))
        holder.listen()
        dashboard.open_dashboard(db, Config())  # must not raise SystemExit

    assert shown == []
    assert len(opened) == 1 and opened[0].startswith(f"http://127.0.0.1:{second}/?launch=")
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())  # the launch URL sets the cookie
    with opener.open(opened[0], timeout=5) as response:
        assert response.status == 200


def test_real_every_port_held_gives_one_message_and_no_exit(db, monkeypatch):
    import socket

    dashboard, shown, opened = _fresh_dashboard(db, monkeypatch)
    first, second = _free_ports(2)
    monkeypatch.setattr(dashboard, "_PORT", first)
    monkeypatch.setattr(dashboard, "_FALLBACK_PORTS", (second,))
    with socket.socket() as one, socket.socket() as two:
        one.bind(("127.0.0.1", first))
        two.bind(("127.0.0.1", second))
        dashboard.open_dashboard(db, Config())
        dashboard.open_dashboard(db, Config())

    assert opened == []
    assert len(shown) == 1 and "port" in shown[0]


def test_the_meeting_sweep_starts_even_when_every_dashboard_port_is_taken(db, monkeypatch):
    import threading

    dashboard, _, _ = _fresh_dashboard(db, monkeypatch)
    swept = threading.Event()
    monkeypatch.setattr(dashboard.DashboardAPI, "sweep_meeting_leftovers", lambda self: swept.set())
    monkeypatch.setattr(dashboard, "_bind_server", lambda app: None)

    dashboard.ensure_dashboard_api(db, Config())

    assert swept.wait(2)


def _switch_app(loop):
    import types

    app = types.SimpleNamespace(_loop=loop, status={"status": "idle"}, ended=[])
    app.get_switch_status = lambda: app.status
    app.get_learn_status = app.on_feedback_mode = app._transcriber = app._on_quit = None
    app._end_switch = lambda status, error=None: app.ended.append((status, error))
    return app


def test_a_switch_that_raises_before_settling_leaves_an_error_status(db, monkeypatch):
    import asyncio

    dashboard, _, _ = _fresh_dashboard(db, monkeypatch)
    monkeypatch.setattr(dashboard, "_bind_server", lambda app: None)
    loop = asyncio.new_event_loop()
    app = _switch_app(loop)

    async def refuse(model_id, wait=False):
        raise RuntimeError("Docker is not available")

    app.switch_model = refuse
    import threading

    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        api = dashboard.ensure_dashboard_api(db, Config(), app)
        api._on_model_switch("parakeet")
        deadline = __import__("time").time() + 3
        while not app.ended and __import__("time").time() < deadline:
            __import__("time").sleep(0.01)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(2)
        loop.close()

    assert app.ended == [("error", "Docker is not available")]


def test_a_switch_on_a_closed_loop_is_refused_without_an_unawaited_coroutine(db, monkeypatch):
    import asyncio
    import warnings

    dashboard, _, _ = _fresh_dashboard(db, monkeypatch)
    monkeypatch.setattr(dashboard, "_bind_server", lambda app: None)
    loop = asyncio.new_event_loop()
    loop.close()
    app = _switch_app(loop)
    app.switch_model = lambda model_id: (_ for _ in ()).throw(AssertionError("must not be created"))
    api = dashboard.ensure_dashboard_api(db, Config(), app)

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        result = api.set_model(next(iter(__import__("nexusvox.config", fromlist=["x"]).MODEL_REGISTRY)))

    assert result["ok"] is False
