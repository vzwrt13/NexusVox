"""Dashboard routes: what installed extensions add to the dashboard."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from flask import Flask, abort, jsonify, send_from_directory

if TYPE_CHECKING:
    from .api import DashboardAPI

# A panel that cannot be mounted logs under the name it has always carried.
logger = logging.getLogger("nexusvox.dashboard")


def register(app: Flask, api: DashboardAPI) -> None:
    """The extension list, the static files of the tabs and Settings pages, and their mounted blueprints."""

    @app.route("/api/extensions")
    def get_extensions():
        return jsonify(api.extensions.describe())

    @app.route("/ext/<page_id>/<path:filename>")
    def extension_static(page_id, filename):
        page = api.extensions.served_page(page_id)
        if page is None:
            abort(404)
        return send_from_directory(page.static_dir, filename)

    for page in [*api.extensions.panels(), *api.extensions.settings_pages()]:
        if page.blueprint is None:
            continue
        try:
            app.register_blueprint(page.blueprint, url_prefix=f"/api/ext/{page.id}")
        except Exception:  # a clashing blueprint name or a bad route must not take the dashboard down
            logger.exception("Could not mount the API of dashboard page %r; the page stays without it", page.id)
