"""Dashboard routes: dictations whose transcription failed."""

from __future__ import annotations

from typing import TYPE_CHECKING

from flask import Flask, jsonify

if TYPE_CHECKING:
    from .api import DashboardAPI


def register(app: Flask, api: DashboardAPI) -> None:
    """List, transcribe again, discard."""

    @app.route("/api/failed-takes")
    def failed_takes():
        return jsonify(api.get_failed_takes())

    @app.route("/api/failed-takes/<take_id>/retry", methods=["POST"])
    def retry_failed_take(take_id):
        return jsonify(api.retry_failed_take(take_id))

    @app.route("/api/failed-takes/<take_id>", methods=["DELETE"])
    def discard_failed_take(take_id):
        return jsonify(api.discard_failed_take(take_id))
