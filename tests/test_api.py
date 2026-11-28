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


def test_cap_block_present_and_set_cap_flow(client):
    snap = client.get("/api/state").get_json()
    assert snap["cap"]["limited"] is False
    assert snap["cap"]["limit"] is None
    assert snap["cap"]["waitlist"] == []
    assert all(row["b_waitlist_rank"] is None for row in snap["prefixes"])

    # The 3-prefix fixture starts with two B advertisements, so cap 2 fits.
    r = act(client, type="set_cap", side="B", limit=2)
    assert r.status_code == 200
    cap = r.get_json()["state"]["cap"]
    assert cap["limit"] == 2 and cap["limited"] is True
    r = act(client, type="set_cap", side="B", limit=0)
    assert r.status_code == 400
    assert r.get_json()["code"] == "bad_cap"
    r = act(client, type="set_cap", side="A", limit=1)
    assert r.status_code == 400
    assert r.get_json()["code"] == "bad_side"


def test_cap_below_occupied_returns_409_with_snapshot(client):
    # Fixture initially has B routes for 203.0.113.0/24 and 198.51.100.0/24.
    r = act(client, type="set_cap", side="B", limit=1)
    assert r.status_code == 409
    body = r.get_json()
    assert body["code"] == "cap_below_occupied"
    assert body["state"]["cap"]["limit"] is None


def test_cap_waitlist_and_backfill_over_http(client):
    # Fixture starts with B ads for 203.0.113.0/24 and 198.51.100.0/24.
    # Withdraw one so a cap of 1 leaves exactly one occupied slot.
    act(client, type="advertise", side="B", prefix="198.51.100.0/24")
    act(client, type="set_cap", side="B", limit=1)
    act(client, type="advertise", side="B", prefix="198.51.100.0/24", priority=200)
    act(client, type="advertise", side="B", prefix="192.0.2.0/24", priority=300)
    snap = client.get("/api/state").get_json()
    assert [w["prefix"] for w in snap["cap"]["waitlist"]] == [
        "198.51.100.0/24",
        "192.0.2.0/24",
    ]
    queued_row = next(r for r in snap["prefixes"] if r["prefix"] == "192.0.2.0/24")
    assert queued_row["routes"]["B"] is None
    assert queued_row["b_waitlist_rank"] == 2

    # Repeated announcement of a queued prefix only refreshes priority.
    act(client, type="advertise", side="B", prefix="198.51.100.0/24", priority=250)
    snap = client.get("/api/state").get_json()
    first = snap["cap"]["waitlist"][0]
    assert first["prefix"] == "198.51.100.0/24" and first["priority"] == 250

    # Freeing the occupied slot admits the first queued prefix in the response.
    r = act(client, type="advertise", side="B", prefix="203.0.113.0/24")
    state = r.get_json()["state"]
    assert [w["prefix"] for w in state["cap"]["waitlist"]] == ["192.0.2.0/24"]
    row = next(x for x in state["prefixes"] if x["prefix"] == "198.51.100.0/24")
    assert row["routes"]["B"]["priority"] == 250
    assert row["selected"]["egress"] == "B"


def test_reset_lifts_cap_and_clears_waitlist(client):
    act(client, type="advertise", side="B", prefix="198.51.100.0/24")
    act(client, type="set_cap", side="B", limit=1)
    act(client, type="advertise", side="B", prefix="198.51.100.0/24", priority=200)
    act(client, type="advertise", side="B", prefix="192.0.2.0/24", priority=300)
    r = client.post("/api/reset")
    cap = r.get_json()["state"]["cap"]
    assert cap["limited"] is False and cap["waitlist"] == []
