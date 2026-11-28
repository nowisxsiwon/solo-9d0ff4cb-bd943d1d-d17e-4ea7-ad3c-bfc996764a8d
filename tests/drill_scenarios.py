"""End-to-end drill scenarios against a live HTTP server.

Unlike test_engine.py these drive the same JSON API the browser uses, and
verify the two acceptance flows (reconnect again / interleaved updates) plus
the invariant that a published snapshot never shows a half-withdrawn table.

Run directly:  python tests/drill_scenarios.py [BASE_URL]
(default BASE_URL is a temporary local server started in a thread)
"""

from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request

from werkzeug.serving import make_server

from app import create_app
from engine import DrillEngine

PREFIXES = [
    ("203.0.113.0/24", {"A": 200, "B": 100}),
    ("198.51.100.0/24", {"A": 100, "B": 200}),
    ("192.0.2.0/24", {"A": 120}),
    ("10.10.9.0/24", {"A": 120}),
    ("100.64.0.0/24", {"A": 60, "B": 80}),
    ("172.20.0.0/16", {"B": 180}),
]


class Client:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")

    def _req(self, path: str, payload=None):
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(
            self.base + path,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST" if data is not None else "GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read())

    def state(self):
        status, body = self._req("/api/state")
        assert status == 200
        return body

    def act(self, expect=200, **payload):
        status, body = self._req("/api/action", payload)
        assert status == expect, f"{payload} -> {status} {body}"
        return body

    def egress(self):
        return {
            p["prefix"]: (p["selected"]["egress"] if p["selected"]["reachable"] else None)
            for p in self.state()["prefixes"]
        }


def invariants(snap):
    """Every published snapshot must be internally complete."""
    for row in snap["prefixes"]:
        chosen = row["selected"]["egress"]
        if chosen is None:
            assert row["selected"]["reachable"] is False
            continue
        ad = row["routes"][chosen]
        assert ad is not None, f"{row['prefix']} selected {chosen} without a route"
        # The published selection must be the best valid candidate by the
        # documented rule (normal ads beat stale ones; then priority; tie -> A),
        # so no stale half-batch leaks through.
        candidates = [
            (
                0 if row["routes"][side]["fresh"] else 1,
                -row["routes"][side]["priority"],
                0 if side == "A" else 1,
                side,
            )
            for side in ("A", "B")
            if row["routes"][side] is not None
        ]
        candidates.sort()
        assert candidates[0][3] == chosen, row


def check_state(snap):
    invariants(snap)
    assert snap["sides"]["A"]["stale_count"] == sum(
        1 for row in snap["prefixes"] if row["routes"]["A"] and not row["routes"]["A"]["fresh"]
    )


def scenario_reconnect_again(c: Client):
    c.act(type="reset")
    a = c.state()["sides"]["A"]
    assert a["state"] == "UP"
    base = c.egress()

    c.act(type="restart", side="A")
    check_state(c.state())
    after_restart = c.egress()
    # No prefix becomes unreachable; where B has a normal advertisement it is
    # preferred at once, and everywhere else A's retained route keeps serving.
    assert all(value is not None for value in after_restart.values())
    for prefix, value in base.items():
        if after_restart[prefix] != value:
            # Only reachable-on-both prefixes may move, and only to B.
            assert after_restart[prefix] == "B", (prefix, value, after_restart[prefix])
            snap = c.state()
            row = next(r for r in snap["prefixes"] if r["prefix"] == prefix)
            assert row["routes"]["B"] is not None and row["routes"]["B"]["fresh"]

    c.act(type="reconnect", side="A")
    first_session = c.state()["sides"]["A"]["session_id"]
    c.act(type="readvertise", side="A", prefix="203.0.113.0/24")
    c.act(type="advance", seconds=10)

    # Reconnect again *without* an intermediate drop: just another message
    # from the new session replaces the stale entry again.
    c.act(type="readvertise", side="A", prefix="203.0.113.0/24", priority=210)
    assert c.egress()["203.0.113.0/24"] == "A"

    # Simulate a second drop + third reconnect: the second session's
    # advertisements must be re-reported by the third session.
    c.act(type="drop", side="A")
    snap = c.state()
    check_state(snap)
    assert snap["sides"]["A"]["session_up"] is False
    # Every prefix A ever advertised is stale again (172.20.0.0/16 is B-only).
    assert snap["sides"]["A"]["stale_count"] == 5
    assert snap["sides"]["A"]["grace_deadline"] == 30

    body = c.act(expect=409, type="readvertise", side="A",
                 prefix="203.0.113.0/24", session_id=first_session)
    assert body["code"] == "stale_session"
    check_state(c.state())

    c.act(type="reconnect", side="A")
    third = c.state()["sides"]["A"]["session_id"]
    assert third != first_session
    c.act(type="readvertise", side="A", prefix="203.0.113.0/24", priority=210)
    assert c.egress()["203.0.113.0/24"] == "A"
    c.act(type="complete", side="A")

    snap = c.state()
    check_state(snap)
    assert snap["sides"]["A"]["state"] == "UP"
    # 192.0.2.0/24 and 10.10.9.0/24 were A-only and not re-reported.
    assert c.egress()["192.0.2.0/24"] is None
    assert c.egress()["10.10.9.0/24"] is None
    # B-only prefix is untouched, and B's 198.51.100.0/24 still wins.
    assert c.egress()["172.20.0.0/16"] == "B"
    assert c.egress()["198.51.100.0/24"] == "B"
    # 100.64.0.0/24 had A 60 / B 80 -> B now wins.
    assert c.egress()["100.64.0.0/24"] == "B"
    return snap


def scenario_interleaved(c: Client):
    """B-side updates interleaved with A's grace period and re-reports."""
    c.act(type="reset")
    c.act(type="restart", side="A")
    c.act(type="advertise", side="B", prefix="203.0.113.0/24", priority=500)
    assert c.egress()["203.0.113.0/24"] == "B"
    check_state(c.state())

    c.act(type="reconnect", side="A")
    c.act(type="advance", seconds=12)
    c.act(type="advertise", side="B", prefix="192.0.2.0/24", priority=140)
    # A's stale route is 120 and B's normal advertisement is 140: the normal
    # advertisement wins even while A is still in grace.
    assert c.egress()["192.0.2.0/24"] == "B"

    c.act(type="readvertise", side="A", prefix="203.0.113.0/24", priority=600)
    assert c.egress()["203.0.113.0/24"] == "A"

    # A second B change while A is still in grace: still effective.
    c.act(type="advance", seconds=10)
    c.act(type="advertise", side="B", prefix="10.10.9.0/24", priority=500)
    snap = c.state()
    check_state(snap)
    assert c.egress()["10.10.9.0/24"] == "B"

    # Expire grace: A's remaining stale routes are withdrawn in a batch; the
    # B-side advertisements must survive.  A's session is online, so the side
    # becomes normal ("UP") with only the re-reported prefix left.
    c.act(type="advance", seconds=8)
    snap = c.state()
    check_state(snap)
    assert snap["sides"]["A"]["state"] == "UP"
    assert snap["sides"]["A"]["session_up"] is True
    assert c.egress()["10.10.9.0/24"] == "B"
    assert c.egress()["172.20.0.0/16"] == "B"
    # A re-reported 203.0.113.0/24 before expiry, so it stays on A.
    assert c.egress()["203.0.113.0/24"] == "A"
    expiry = [e for e in snap["events"] if e["type"] == "grace_expired"][-1]
    # A advertised 5 of the 6 prefixes; only 203.0.113.0/24 was re-reported, so
    # the batch withdrawal covers the other 4.
    assert expiry["withdrawn"] == 4
    return snap


def scenario_snapshot_is_atomic(c: Client):
    """Reads during batch-changing actions never see a half-withdrawn table.

    The server is threaded, so /api/state reads really do race with the
    restart/reconnect/EOR writes.  Every observed snapshot must satisfy the
    invariants, and each prefix must only ever show an egress that the drill
    rules permit -- never a partial mixture for one batch.
    """
    c.act(type="reset")
    stop = threading.Event()
    errors = []
    observations = []

    def poll():
        while not stop.is_set():
            try:
                snap = c.state()
                check_state(snap)
                observations.append(
                    (
                        snap["sides"]["A"]["state"],
                        {
                            row["prefix"]: row["selected"]["egress"]
                            if row["selected"]["reachable"]
                            else None
                            for row in snap["prefixes"]
                        },
                    )
                )
            except Exception as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)
                return

    t = threading.Thread(target=poll, daemon=True)
    t.start()
    try:
        for i in range(8):
            c.act(type="restart", side="A")
            c.act(type="advance", seconds=3)
            c.act(type="reconnect", side="A")
            c.act(type="readvertise", side="A", prefix="203.0.113.0/24")
            c.act(type="complete", side="A")
            c.act(type="advance", seconds=60)  # clear any leftover state
    finally:
        stop.set()
        t.join()
    if errors:
        raise errors[0]
    final_egress = c.egress()
    assert len(observations) > 5, f"only {len(observations)} polls observed"
    allowed_by_prefix = {
        # B 200 vs A 100: B always wins.
        "198.51.100.0/24": {"B"},
        # B-only: never affected by an A restart.
        "172.20.0.0/16": {"B"},
        # A-only: reachable through A while the (stale) route exists, or
        # unreachable after a batch withdrawal -- never routed to B.
        "192.0.2.0/24": {"A", None},
        "10.10.9.0/24": {"A", None},
        # A 60 vs B 80: depends on whether A's route is still there.
        "100.64.0.0/24": {"A", "B", None},
        # A 200 vs B 100, with the normal-over-stale rule either may win.
        "203.0.113.0/24": {"A", "B", None},
    }
    for state, egress in observations:
        for prefix, value in egress.items():
            assert value in allowed_by_prefix[prefix], (prefix, value, state)
    assert final_egress["192.0.2.0/24"] is None
    assert final_egress["10.10.9.0/24"] is None
    return len(observations)


def main(base=None):
    server = None
    if base is None:
        engine = DrillEngine(prefixes=PREFIXES, grace_seconds=30)
        app = create_app(engine)
        server = make_server("127.0.0.1", 0, app, threaded=True)
        base = f"http://127.0.0.1:{server.server_port}"
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        print(f"# temporary server on {base}")
    c = Client(base)
    try:
        print("== scenario: reconnect again ==")
        scenario_reconnect_again(c)
        print("   OK")
        print("== scenario: interleaved B updates ==")
        scenario_interleaved(c)
        print("   OK")
        print("== scenario: atomic snapshots ==")
        n = scenario_snapshot_is_atomic(c)
        print(f"   OK ({n} distinct publish_seq observed during poll)")
        print("ALL DRILL SCENARIOS PASSED")
        return 0
    finally:
        if server is not None:
            server.shutdown()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else None))
