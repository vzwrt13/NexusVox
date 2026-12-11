"""Dashboard routes: models and the compute device."""

from __future__ import annotations

from typing import TYPE_CHECKING

from flask import Flask, jsonify

from .routes_base import _json_object

if TYPE_CHECKING:
    from .api import DashboardAPI


def register(app: Flask, api: DashboardAPI) -> None:
    """Listing and switching the transcription model, and the compute device."""

    @app.route("/api/models")
    def get_models():
        return jsonify(api.get_available_models())

    @app.route("/api/models/current")
    def get_current_model():
        return jsonify(api.get_current_model())

    @app.route("/api/models/switch", methods=["POST"])
    def switch_model():
        data = _json_object()
        return jsonify(api.set_model(data.get("model", "")))

    @app.route("/api/models/status")
    def model_status():
        return jsonify(api.get_model_status())

    @app.route("/api/models/download")
    def model_download_state():
        return jsonify(api.get_model_download())

    @app.route("/api/models/downloads")
    def model_downloads():
        return jsonify(api.get_model_downloads())

    @app.route("/api/models/download", methods=["POST"])
    def model_download_start():
        model = _json_object().get("model")
        result = api.start_model_download(model if isinstance(model, str) else None)
        return jsonify(result), (400 if "refused" in result else 200)

    @app.route("/api/models/delete", methods=["POST"])
    def model_delete():
        result = api.delete_model(_json_object().get("model"))
        return jsonify(result), (400 if "refused" in result else 409 if "error" in result else 200)

    @app.route("/api/models/move", methods=["POST"])
    def model_move():
        result = api.move_to_model(_json_object().get("model"))
        return jsonify(result), (400 if "refused" in result else 200)

    @app.route("/api/models/note")
    def model_note():
        return jsonify(api.get_model_note())

    @app.route("/api/models/note/close", methods=["POST"])
    def model_note_close():
        return jsonify(api.close_model_note())

    # ---- Device endpoints --------------------------------------------------

    @app.route("/api/device")
    def get_device():
        return jsonify(api.get_device())

    @app.route("/api/device", methods=["POST"])
    def set_device():
        data = _json_object()
        return jsonify(api.set_device(data.get("device", "auto")))
