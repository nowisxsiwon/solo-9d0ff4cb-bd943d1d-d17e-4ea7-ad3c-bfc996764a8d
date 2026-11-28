"""HTTP-level tests: routing, error codes and snapshot publication."""

from __future__ import annotations

import pytest

from app import create_app
from engine import DrillEngine


@pytest.fixture()
def client():
    engine = DrillEngine(
        prefixes=[
            ("203.0.113.0/24", {"A": 200, "B": 100}),
            ("198.51.100.0/24", {"A": 100, "B": 200}),
            ("192.0.2.0/24", {"A": 120}),
        ],
        grace_seconds=30,
    )
    app = create_app(engine)
    app.testing = True
    return app.test_client()


def act(client, **payload):
    return client.post("/api/action", json=payload)


def test_index_and_assets(client):
    page = client.get("/")
    assert page.status_code == 200
    body = page.get_data(as_text=True)
    assert "平滑重启演练" in body
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/style.css").status_code == 200


def test_state_and_config(client):
    snap = client.get("/api/state").get_json()
    assert snap["grace_seconds"] == 30
    assert {row["prefix"] for row in snap["prefixes"]} == {
        "203.0.113.0/24",
        "198.51.100.0/24",
        "192.0.2.0/24",
    }
    cfg = client.get("/api/config").get_json()
    assert [p["prefix"] for p in cfg["prefixes"]][0] == "203.0.113.0/24"


def test_action_flow_returns_fresh_state(client):
    r = act(client, type="restart", side="A")
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is True
    assert body["state"]["sides"]["A"]["state"] == "GRACE"
    assert body["state"]["sides"]["A"]["grace_deadline"] == 30

    r = act(client, type="advance", seconds=5)
    assert r.get_json()["state"]["now"] == 5
    assert r.get_json()["state"]["sides"]["A"]["grace_remaining"] == 25


def test_bad_json_and_unknown_action(client):
    r = client.post("/api/action", data="not json", content_type="text/plain")
    assert r.status_code == 400
    r = act(client, type="dance")
    assert r.status_code == 400
    assert r.get_json()["code"] == "unknown_action"


def test_state_conflict_returns_snapshot(client):
    act(client, type="restart", side="A")
    r = act(client, type="restart", side="A")
    assert r.status_code == 409
    body = r.get_json()
    assert body["code"] == "bad_state"
    assert body["state"]["sides"]["A"]["state"] == "GRACE"


def test_stale_message_is_rejected_with_409_and_counter(client):
    act(client, type="restart", side="A")
    act(client, type="reconnect", side="A")
    session = client.get("/api/state").get_json()["sides"]["A"]["session_id"]
    assert session == 2
    act(client, type="drop", side="A")
    r = act(client, type="readvertise", side="A", prefix="203.0.113.0/24", session_id=2)
    assert r.status_code == 409
    assert r.get_json()["code"] == "stale_session"
    state = client.get("/api/state").get_json()
    assert state["sides"]["A"]["counts"]["stale_ignored"] == 1


def test_state_is_not_cached(client):
    r = client.get("/api/state")
    assert r.headers["Cache-Control"] == "no-store"


def test_reset_endpoint(client):
    act(client, type="restart", side="A")
    r = client.post("/api/reset")
    assert r.status_code == 200
    snap = client.get("/api/state").get_json()
    assert snap["now"] == 0
    assert snap["sides"]["A"]["state"] == "UP"
    assert snap["events"][-1]["type"] == "reset"


def test_healthz(client):
    assert client.get("/healthz").get_json() == {"ok": True}
