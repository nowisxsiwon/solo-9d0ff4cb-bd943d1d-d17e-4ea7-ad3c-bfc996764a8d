"""Flask drill page for BGP graceful restart on a dual-uplink border router."""

from __future__ import annotations

import os
import time

from flask import Flask, jsonify, request, render_template

from engine import ActionError, DrillEngine


def create_app(engine: DrillEngine | None = None) -> Flask:
    app = Flask(__name__)
    app.config["JSON_SORT_KEYS"] = False
    if engine is None:
        engine = DrillEngine()
    app.config["ENGINE"] = engine

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/state")
    def state():
        return jsonify(engine.snapshot())

    @app.get("/api/config")
    def config():
        return jsonify(
            {
                "grace_seconds": engine.grace_seconds,
                "cap_supported_side": "B",
                "prefixes": [
                    {"prefix": prefix, "builtin": prios}
                    for prefix, prios in engine.builtin_config()
                ],
            }
        )

    @app.post("/api/action")
    def action():
        payload = request.get_json(silent=True)
        if payload is None:
            return (
                jsonify({"error": "请求体必须是 JSON", "code": "bad_request"}),
                400,
            )
        try:
            snapshot = engine.apply(payload)
        except ActionError as err:
            return (
                jsonify(
                    {
                        "error": err.message,
                        "code": err.code,
                        "state": engine.snapshot(),
                    }
                ),
                err.status,
            )
        return jsonify({"ok": True, "state": snapshot})

    @app.post("/api/reset")
    def reset():
        try:
            snapshot = engine.apply({"type": "reset"})
        except ActionError as err:  # pragma: no cover - reset takes no input
            return jsonify({"error": err.message, "code": err.code}), err.status
        return jsonify({"ok": True, "state": snapshot})

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True})

    @app.after_request
    def no_store(response):
        if request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    return app


app = create_app()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)
