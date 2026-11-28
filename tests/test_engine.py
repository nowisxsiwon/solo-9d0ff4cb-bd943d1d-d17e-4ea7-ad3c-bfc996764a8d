"""Engine unit tests: graceful-restart semantics, stale-session handling and
incremental re-selection.

Run with: python -m pytest -q
"""

from __future__ import annotations

import pytest

from engine import ActionError, DrillEngine

A, B = "A", "B"


def paired_engine(grace: int = 30) -> DrillEngine:
    """Deterministic 3-prefix fixture.

    * p1: A wins when both are fresh (A 200 > B 100)
    * p2: B wins when both are fresh (B 200 > A 100)
    * p3: only A advertises it (A 120) -> A-only reachability
    """
    return DrillEngine(
        prefixes=[
            ("203.0.113.0/24", {A: 200, B: 100}),
            ("198.51.100.0/24", {A: 100, B: 200}),
            ("192.0.2.0/24", {A: 120}),
        ],
        grace_seconds=grace,
    )


def sel(engine: DrillEngine) -> dict:
    return {row["prefix"]: row["selected"] for row in engine.snapshot()["prefixes"]}


def egress(engine: DrillEngine, prefix: str):
    return sel(engine)[prefix]["egress"]


def side(engine: DrillEngine, name: str) -> dict:
    return engine.snapshot()["sides"][name]


def do(engine: DrillEngine, **action):
    return engine.apply(action)


# ---------------------------------------------------------------- initial ---
def test_initial_selection_and_tie_preference():
    engine = paired_engine()
    snapshot = engine.snapshot()
    assert snapshot["now"] == 0
    assert egress(engine, "203.0.113.0/24") == A
    assert egress(engine, "198.51.100.0/24") == B
    assert egress(engine, "192.0.2.0/24") == A
    # Initial selection counts as one batch over all prefixes.
    assert snapshot["metrics"]["recompute_batches"] == 1
    assert snapshot["metrics"]["last_recomputed"] == [
        "192.0.2.0/24",
        "198.51.100.0/24",
        "203.0.113.0/24",
    ]


def test_tie_prefers_a():
    engine = DrillEngine(prefixes=[("10.0.0.0/24", {A: 100, B: 100})], grace_seconds=30)
    assert egress(engine, "10.0.0.0/24") == A


# --------------------------------------------------------------- restart ---
def test_restart_keeps_forwarding_via_stale_and_does_not_reselect_immediately():
    engine = paired_engine()
    before = engine.snapshot()["metrics"]["recompute_batches"]
    do(engine, type="restart", side=A)

    a_side = side(engine, A)
    assert a_side["state"] == "GRACE"
    assert a_side["session_up"] is False
    assert a_side["grace_deadline"] == 30
    assert a_side["stale_count"] == 3
    # No route was withdrawn.  Where B has a normal advertisement it is
    # preferred for that prefix ("同前缀优先用正常通告"); where A's retained
    # route is the only path (or A still has the higher priority and there is
    # no fresher alternative) forwarding continues through it.
    assert egress(engine, "192.0.2.0/24") == A
    assert sel(engine)["192.0.2.0/24"]["via_stale"] is True
    assert egress(engine, "203.0.113.0/24") == B  # B's normal ad wins
    assert egress(engine, "198.51.100.0/24") == B
    # Only prefixes that A advertised were re-selected, as one batch.
    snap = engine.snapshot()
    assert snap["metrics"]["recompute_batches"] == before + 1
    assert snap["metrics"]["last_reason"] == "restart_stale_preference"
    assert snap["metrics"]["last_recomputed"] == [
        "192.0.2.0/24",
        "198.51.100.0/24",
        "203.0.113.0/24",
    ]


def test_restart_when_already_down_is_rejected():
    engine = paired_engine()
    do(engine, type="restart", side=A)
    with pytest.raises(ActionError) as err:
        do(engine, type="restart", side=A)
    assert err.value.status == 409


# ------------------------------------------------------------- re-advert ---
def test_readvertise_replaces_stale_for_same_prefix_even_with_lower_priority():
    engine = paired_engine()
    do(engine, type="restart", side=A)
    do(engine, type="reconnect", side=A)
    do(engine, type="readvertise", side=A, prefix="203.0.113.0/24", priority=50)

    route = next(
        row for row in engine.snapshot()["prefixes"] if row["prefix"] == "203.0.113.0/24"
    )["routes"][A]
    assert route["fresh"] is True
    assert route["priority"] == 50
    # B's normal 100 now wins because A's normal advertisement is only 50.
    assert egress(engine, "203.0.113.0/24") == B
    assert side(engine, A)["stale_count"] == 2


def test_normal_advertisement_beats_stale_for_same_prefix():
    """A live peer's normal advertisement wins over A's retained copy."""
    engine = paired_engine()
    do(engine, type="restart", side=A)  # A 203.0.113.0/24 is stale at 200
    # B re-advertises at a priority far below A's retained 200.
    do(engine, type="advertise", side=B, prefix="203.0.113.0/24", priority=10)
    assert egress(engine, "203.0.113.0/24") == B
    assert sel(engine)["203.0.113.0/24"]["via_stale"] is False


def test_stale_route_still_used_when_no_normal_alternative_exists():
    engine = paired_engine()
    do(engine, type="restart", side=A)
    # A-only prefix has no normal advertisement anywhere; the stale route
    # keeps forwarding.
    assert egress(engine, "192.0.2.0/24") == A
    assert sel(engine)["192.0.2.0/24"]["via_stale"] is True


def test_eor_does_not_touch_the_other_side():
    engine = paired_engine()
    do(engine, type="restart", side=A)
    do(engine, type="reconnect", side=A)
    b_before = {
        row["prefix"]: dict(row["routes"][B] or {})
        for row in engine.snapshot()["prefixes"]
    }
    do(engine, type="complete", side=A)
    b_after = {
        row["prefix"]: dict(row["routes"][B] or {})
        for row in engine.snapshot()["prefixes"]
    }
    assert b_before == b_after


def test_readvertise_without_priority_reuses_previous_advertisement():
    engine = paired_engine()
    do(engine, type="restart", side=A)
    do(engine, type="reconnect", side=A)
    do(engine, type="readvertise", side=A, prefix="203.0.113.0/24", priority=250)
    do(engine, type="drop", side=A)
    do(engine, type="reconnect", side=A)
    do(engine, type="readvertise", side=A, prefix="203.0.113.0/24")
    route = next(
        row for row in engine.snapshot()["prefixes"] if row["prefix"] == "203.0.113.0/24"
    )["routes"][A]
    assert route["priority"] == 250
    assert route["fresh"] is True


def test_advance_without_pending_grace_only_moves_clock():
    engine = paired_engine()
    do(engine, type="advance", seconds=7)
    snap = engine.snapshot()
    assert snap["now"] == 7
    assert snap["sides"]["A"]["state"] == "UP"
    assert all(row["selected"]["reachable"] for row in snap["prefixes"])


def test_reconnect_after_expiry_starts_a_plain_session():
    engine = paired_engine(grace=30)
    do(engine, type="restart", side=A)
    do(engine, type="advance", seconds=30)
    assert side(engine, A)["state"] == "DOWN"
    do(engine, type="reconnect", side=A)
    snap = engine.snapshot()
    assert snap["sides"]["A"]["state"] == "UP"
    assert snap["sides"]["A"]["grace_deadline"] is None
    # Nothing stale is left to re-report or withdraw.
    assert snap["sides"]["A"]["stale_count"] == 0
    do(engine, type="readvertise", side=A, prefix="192.0.2.0/24", priority=120)
    assert egress(engine, "192.0.2.0/24") == A


def test_eor_withdraws_only_unreported_prefixes_in_one_batch():
    engine = paired_engine()
    do(engine, type="restart", side=A)
    do(engine, type="reconnect", side=A)
    do(engine, type="readvertise", side=A, prefix="203.0.113.0/24")
    batches_before = engine.snapshot()["metrics"]["recompute_batches"]
    # A-only prefix p3 was not re-advertised: after EOR it must be unreachable.
    assert egress(engine, "192.0.2.0/24") == A

    do(engine, type="complete", side=A)

    snap = engine.snapshot()
    assert side(engine, A)["state"] == "UP"
    assert egress(engine, "203.0.113.0/24") == A
    assert egress(engine, "192.0.2.0/24") is None
    # p2 (A stale 100 lost to B 200) is unaffected by the withdrawal.
    assert egress(engine, "198.51.100.0/24") == B
    assert snap["metrics"]["recompute_batches"] == batches_before + 1
    assert snap["metrics"]["last_recomputed"] == ["192.0.2.0/24", "198.51.100.0/24"]
    assert snap["metrics"]["last_reason"] == "eor_batch_withdraw"
    eor = [e for e in snap["events"] if e["type"] == "eor"][-1]
    assert eor["withdrawn"] == 2


def test_eor_requires_reconnect_first():
    engine = paired_engine()
    do(engine, type="restart", side=A)
    with pytest.raises(ActionError):
        do(engine, type="complete", side=A)


# --------------------------------------------------------------- re-drop ---
def test_drop_before_eor_restales_previous_session_and_ignores_late_messages():
    engine = paired_engine()
    do(engine, type="restart", side=A)
    do(engine, type="reconnect", side=A)
    do(engine, type="readvertise", side=A, prefix="203.0.113.0/24")
    session2 = side(engine, A)["session_id"]
    assert session2 is not None

    do(engine, type="advance", seconds=10)
    do(engine, type="drop", side=A)
    a_side = side(engine, A)
    assert a_side["session_up"] is False
    assert a_side["stale_count"] == 3  # session-2 report went stale again
    assert a_side["grace_deadline"] == 30  # NOT extended by the drop

    # A late message from the ended session is rejected and changes nothing.
    before = sel(engine)
    with pytest.raises(ActionError) as err:
        do(engine, type="readvertise", side=A, prefix="203.0.113.0/24", session_id=session2)
    assert err.value.code == "stale_session"
    assert sel(engine) == before
    assert side(engine, A)["counts"]["stale_ignored"] == 1

    # Third session must re-report the previous session's advertisement.
    do(engine, type="reconnect", side=A)
    # B's normal 100 beats A's stale 200 while A has not re-reported.
    assert egress(engine, "203.0.113.0/24") == B
    assert sel(engine)["203.0.113.0/24"]["via_stale"] is False
    do(engine, type="readvertise", side=A, prefix="203.0.113.0/24")
    do(engine, type="complete", side=A)
    assert side(engine, A)["state"] == "UP"
    assert egress(engine, "192.0.2.0/24") is None


def test_grace_timer_is_still_measured_from_first_restart_after_rechain():
    engine = paired_engine(grace=30)
    do(engine, type="restart", side=A)
    do(engine, type="advance", seconds=20)
    do(engine, type="reconnect", side=A)
    do(engine, type="advance", seconds=5)
    do(engine, type="drop", side=A)
    assert side(engine, A)["grace_remaining"] == 5
    do(engine, type="advance", seconds=5)
    assert side(engine, A)["state"] == "DOWN"
    assert egress(engine, "192.0.2.0/24") is None


# --------------------------------------------------------------- expiry ---
def test_grace_expiry_batch_withdraws_and_reselects_only_affected():
    engine = paired_engine(grace=30)
    do(engine, type="advance", seconds=30)  # no-op timing-wise
    do(engine, type="restart", side=A)
    do(engine, type="advance", seconds=29)
    assert side(engine, A)["state"] == "GRACE"
    batches_before = engine.snapshot()["metrics"]["recompute_batches"]

    do(engine, type="advance", seconds=1)
    snap = engine.snapshot()
    assert snap["now"] == 60
    assert side(engine, A)["state"] == "DOWN"
    assert egress(engine, "192.0.2.0/24") is None
    assert egress(engine, "203.0.113.0/24") == B  # B's still-valid 100 takes over
    assert snap["metrics"]["recompute_batches"] == batches_before + 1
    assert snap["metrics"]["last_reason"] == "grace_expiry_batch_withdraw"


def test_advance_past_multiple_deadlines_expires_at_each_logical_time():
    engine = paired_engine(grace=30)
    do(engine, type="restart", side=A)
    do(engine, type="restart", side=B)
    do(engine, type="advance", seconds=100)
    snap = engine.snapshot()
    assert snap["now"] == 100
    assert side(engine, A)["state"] == "DOWN"
    assert side(engine, B)["state"] == "DOWN"
    expiries = [e for e in snap["events"] if e["type"] == "grace_expired"]
    assert [e["time"] for e in expiries] == [30, 30]


# ----------------------------------------------------------- other side ---
def test_other_side_advertisement_takes_effect_immediately():
    engine = paired_engine()
    do(engine, type="advertise", side=B, prefix="192.0.2.0/24", priority=300)
    assert egress(engine, "192.0.2.0/24") == B
    do(engine, type="advertise", side=B, prefix="192.0.2.0/24")  # withdraw
    assert egress(engine, "192.0.2.0/24") == A  # falls back to A's built-in route


def test_other_side_keeps_working_during_a_grace_period():
    engine = DrillEngine(
        prefixes=[("10.20.0.0/24", {A: 200, B: 100}), ("10.30.0.0/24", {A: 100, B: 200})],
        grace_seconds=30,
    )
    do(engine, type="restart", side=A)
    do(engine, type="advertise", side=B, prefix="10.30.0.0/24", priority=500)
    assert egress(engine, "10.30.0.0/24") == B
    # Normal (fresh) B advertisement wins over A's stale retained route.
    do(engine, type="advertise", side=B, prefix="10.20.0.0/24", priority=900)
    assert egress(engine, "10.20.0.0/24") == B


# ---------------------------------------------------------- atomic view ---
def test_snapshot_publication_is_monotonic_and_internally_consistent():
    engine = paired_engine()
    seen = engine.snapshot()["publish_seq"]
    do(engine, type="restart", side=A)
    do(engine, type="reconnect", side=A)
    do(engine, type="readvertise", side=A, prefix="203.0.113.0/24")
    do(engine, type="complete", side=A)
    after = engine.snapshot()["publish_seq"]
    assert after >= seen + 4
    # Every prefix in a published snapshot has at most one BGP route selected,
    # and the selected side must appear in that prefix's route table.
    snap = engine.snapshot()
    for row in snap["prefixes"]:
        chosen = row["selected"]["egress"]
        if chosen is not None:
            assert row["routes"][chosen] is not None


def test_returned_snapshot_is_a_defensive_copy():
    engine = paired_engine()
    snap = engine.snapshot()
    snap["prefixes"][0]["selected"]["egress"] = "Z"
    assert engine.snapshot()["prefixes"][0]["selected"]["egress"] in (A, B, None)


# ------------------------------------------------------------- validation ---
@pytest.mark.parametrize(
    "action,code",
    [
        ({"type": "nope"}, "unknown_action"),
        ({"type": "restart", "side": "Z"}, "bad_side"),
        ({"type": "readvertise", "side": "A", "prefix": "1.2.3.0/24"}, "bad_prefix"),
        ({"type": "advance", "seconds": 0}, "bad_seconds"),
        ({"type": "advertise", "side": "B", "prefix": "203.0.113.0/24", "priority": 0}, "bad_priority"),
    ],
)
def test_invalid_actions(action, code):
    engine = paired_engine()
    with pytest.raises(ActionError) as err:
        engine.apply(action)
    assert err.value.code == code


def test_rejected_action_still_publishes_and_records_nothing_in_state():
    engine = paired_engine()
    seq = engine.snapshot()["publish_seq"]
    with pytest.raises(ActionError):
        do(engine, type="nope")
    assert engine.snapshot()["publish_seq"] == seq + 1
    assert egress(engine, "203.0.113.0/24") == A


# ------------------------------------------------------------- B receive cap
def cap_only_engine(grace: int = 30) -> DrillEngine:
    """Four A-only prefixes so B advertisements are all operator-driven."""
    return DrillEngine(
        prefixes=[
            ("192.0.2.1/24", {A: 100}),
            ("192.0.2.2/24", {A: 100}),
            ("192.0.2.3/24", {A: 100}),
            ("192.0.2.4/24", {A: 100}),
        ],
        grace_seconds=grace,
    )


def cap_view(engine_or_snap) -> dict:
    snap = engine_or_snap if isinstance(engine_or_snap, dict) else engine_or_snap.snapshot()
    return snap["cap"]


def waitlist(engine: DrillEngine):
    return [(w["rank"], w["prefix"]) for w in cap_view(engine)["waitlist"]]


def test_cap_starts_unlimited_and_snapshot_exposes_cap_block():
    engine = cap_only_engine()
    cap = cap_view(engine)
    assert cap["limited"] is False
    assert cap["limit"] is None
    assert cap["occupied"] == 0
    assert cap["available"] is None
    assert cap["waitlist"] == []


def test_set_cap_requires_positive_integer():
    engine = cap_only_engine()
    for bad in (0, -1, 1.5, "2", True, None):
        if bad is None:
            continue  # None means "lift the cap", not an invalid value
        with pytest.raises(ActionError) as err:
            do(engine, type="set_cap", side=B, limit=bad)
        assert err.value.code == "bad_cap"
    # Only side B supports a receive cap.
    with pytest.raises(ActionError) as err:
        do(engine, type="set_cap", side=A, limit=2)
    assert err.value.code == "bad_side"


def test_cap_below_occupied_is_rejected_and_keeps_previous_cap():
    engine = cap_only_engine()
    do(engine, type="set_cap", side=B, limit=2)
    do(engine, type="advertise", side=B, prefix="192.0.2.1/24", priority=200)
    do(engine, type="advertise", side=B, prefix="192.0.2.2/24", priority=200)
    before = engine.snapshot()
    with pytest.raises(ActionError) as err:
        do(engine, type="set_cap", side=B, limit=1)
    assert err.value.code == "cap_below_occupied"
    assert err.value.status == 409
    after = engine.snapshot()
    assert cap_view(after)["limit"] == 2
    assert after["prefixes"] == before["prefixes"]    # Setting the same/higher value is accepted.
    do(engine, type="set_cap", side=B, limit=2)
    do(engine, type="set_cap", side=B, limit=3)
    assert cap_view(engine)["limit"] == 3


def test_stale_b_routes_keep_occupying_slots_during_grace():
    engine = cap_only_engine()
    do(engine, type="set_cap", side=B, limit=2)
    do(engine, type="advertise", side=B, prefix="192.0.2.1/24", priority=200)
    do(engine, type="advertise", side=B, prefix="192.0.2.2/24", priority=200)
    do(engine, type="restart", side=B)
    cap = cap_view(engine)
    assert cap["occupied"] == 2  # retained stale advertisements still hold slots
    assert cap["available"] == 0
    # A new prefix cannot be admitted while stale routes retain the slots.
    do(engine, type="reconnect", side=B)
    do(engine, type="advertise", side=B, prefix="192.0.2.3/24", priority=200)
    assert waitlist(engine) == [(1, "192.0.2.3/24")]


def test_full_cap_queues_new_prefixes_in_arrival_order_and_skips_selection():
    engine = cap_only_engine()
    do(engine, type="set_cap", side=B, limit=2)
    do(engine, type="advertise", side=B, prefix="192.0.2.1/24", priority=500)
    do(engine, type="advertise", side=B, prefix="192.0.2.2/24", priority=500)
    do(engine, type="advertise", side=B, prefix="192.0.2.3/24", priority=500)
    do(engine, type="advertise", side=B, prefix="192.0.2.4/24", priority=500)
    cap = cap_view(engine)
    assert cap["occupied"] == 2
    assert cap["available"] == 0
    assert waitlist(engine) == [(1, "192.0.2.3/24"), (2, "192.0.2.4/24")]
    # Waitlisted prefixes carry no B route and do not participate in selection.
    for queued in ("192.0.2.3/24", "192.0.2.4/24"):
        row = next(r for r in engine.snapshot()["prefixes"] if r["prefix"] == queued)
        assert row["routes"][B] is None
        assert row["selected"]["egress"] == A
        assert row["b_waitlist_rank"] is not None
    # Accepted prefixes still select B.
    assert egress(engine, "192.0.2.1/24") == B


def test_repeated_announcement_of_waitlisted_prefix_updates_priority_only():
    engine = cap_only_engine()
    do(engine, type="set_cap", side=B, limit=1)
    do(engine, type="advertise", side=B, prefix="192.0.2.1/24", priority=200)
    do(engine, type="advertise", side=B, prefix="192.0.2.2/24", priority=200)
    do(engine, type="advertise", side=B, prefix="192.0.2.3/24", priority=200)
    do(engine, type="advertise", side=B, prefix="192.0.2.2/24", priority=999)
    assert waitlist(engine) == [(1, "192.0.2.2/24"), (2, "192.0.2.3/24")]
    entry = cap_view(engine)["waitlist"][0]
    assert entry["priority"] == 999  # priority refreshed ...
    assert entry["rank"] == 1        # ... arrival position unchanged


def test_withdraw_waitlisted_prefix_dequeues_without_touching_routes():
    engine = cap_only_engine()
    do(engine, type="set_cap", side=B, limit=1)
    do(engine, type="advertise", side=B, prefix="192.0.2.1/24", priority=200)
    do(engine, type="advertise", side=B, prefix="192.0.2.2/24", priority=200)
    do(engine, type="advertise", side=B, prefix="192.0.2.3/24", priority=200)
    do(engine, type="advertise", side=B, prefix="192.0.2.2/24")  # withdraw while queued
    assert waitlist(engine) == [(1, "192.0.2.3/24")]
    row = next(r for r in engine.snapshot()["prefixes"] if r["prefix"] == "192.0.2.2/24")
    assert row["routes"][B] is None


def test_updates_of_accepted_prefix_keep_working_when_full():
    engine = cap_only_engine()
    do(engine, type="set_cap", side=B, limit=1)
    do(engine, type="advertise", side=B, prefix="192.0.2.1/24", priority=200)
    do(engine, type="advertise", side=B, prefix="192.0.2.2/24", priority=200)  # queued
    # Re-report the accepted prefix at a new priority: still one slot occupied.
    do(engine, type="advertise", side=B, prefix="192.0.2.1/24", priority=400)
    cap = cap_view(engine)
    assert cap["occupied"] == 1
    assert waitlist(engine) == [(1, "192.0.2.2/24")]
    row = next(r for r in engine.snapshot()["prefixes"] if r["prefix"] == "192.0.2.1/24")
    assert row["routes"][B]["priority"] == 400


def test_manual_withdraw_backfills_waitlist_in_arrival_order_one_batch():
    engine = cap_only_engine()
    do(engine, type="set_cap", side=B, limit=1)
    do(engine, type="advertise", side=B, prefix="192.0.2.1/24", priority=200)
    do(engine, type="advertise", side=B, prefix="192.0.2.2/24", priority=200)
    do(engine, type="advertise", side=B, prefix="192.0.2.3/24", priority=300)
    batches_before = engine.snapshot()["metrics"]["recompute_batches"]
    do(engine, type="advertise", side=B, prefix="192.0.2.1/24")  # withdraw frees the slot
    snap = engine.snapshot()
    # p2 (first in queue) is admitted and re-selected in the same action.
    assert waitlist(engine) == [(1, "192.0.2.3/24")]
    assert egress(engine, "192.0.2.2/24") == B
    row = next(r for r in snap["prefixes"] if r["prefix"] == "192.0.2.2/24")
    assert row["routes"][B]["priority"] == 200
    assert snap["metrics"]["last_reason"] == "withdraw_backfill"
    assert snap["metrics"]["recompute_batches"] == batches_before + 1
    admit = [e for e in snap["events"] if e["type"] == "waitlist_admit"][-1]
    assert admit["admitted"] == ["192.0.2.2/24"]


def test_raising_cap_admits_waitlist_and_lifting_cap_clears_queue():
    engine = cap_only_engine()
    do(engine, type="set_cap", side=B, limit=1)
    do(engine, type="advertise", side=B, prefix="192.0.2.1/24", priority=200)
    do(engine, type="advertise", side=B, prefix="192.0.2.2/24", priority=200)
    do(engine, type="advertise", side=B, prefix="192.0.2.3/24", priority=200)
    do(engine, type="set_cap", side=B, limit=3)
    cap = cap_view(engine)
    assert cap["occupied"] == 3
    assert cap["waitlist"] == []
    assert egress(engine, "192.0.2.2/24") == B
    assert egress(engine, "192.0.2.3/24") == B

    # Fill again, then lift the cap entirely: everyone is admitted.
    do(engine, type="advertise", side=B, prefix="192.0.2.4/24", priority=200)
    assert waitlist(engine) == [(1, "192.0.2.4/24")]
    do(engine, type="set_cap", side=B)
    cap = cap_view(engine)
    assert cap["limited"] is False
    assert cap["limit"] is None
    assert cap["waitlist"] == []
    assert egress(engine, "192.0.2.4/24") == B


def test_b_session_end_purges_that_sessions_waitlist():
    engine = cap_only_engine()
    do(engine, type="set_cap", side=B, limit=1)
    do(engine, type="advertise", side=B, prefix="192.0.2.1/24", priority=200)
    do(engine, type="advertise", side=B, prefix="192.0.2.2/24", priority=200)
    do(engine, type="advertise", side=B, prefix="192.0.2.3/24", priority=200)
    assert waitlist(engine) == [(1, "192.0.2.2/24"), (2, "192.0.2.3/24")]
    do(engine, type="restart", side=B)
    assert cap_view(engine)["waitlist"] == []
    assert side(engine, B)["counts"]["waitlist_purge"] == 2
    # Accepted routes went stale but were not withdrawn; slots stay occupied.
    assert cap_view(engine)["occupied"] == 1


def test_drop_during_grace_also_purges_session_waitlist():
    engine = cap_only_engine()
    do(engine, type="set_cap", side=B, limit=1)
    do(engine, type="advertise", side=B, prefix="192.0.2.1/24", priority=200)
    do(engine, type="restart", side=B)
    do(engine, type="reconnect", side=B)
    # The stale retained route still holds the single slot.
    do(engine, type="advertise", side=B, prefix="192.0.2.2/24", priority=200)
    assert waitlist(engine) == [(1, "192.0.2.2/24")]
    do(engine, type="drop", side=B)
    assert cap_view(engine)["waitlist"] == []
    assert side(engine, B)["counts"]["waitlist_purge"] == 1


def test_eor_withdraw_frees_slot_and_backfills_waitlist():
    engine = cap_only_engine()
    do(engine, type="set_cap", side=B, limit=1)
    do(engine, type="advertise", side=B, prefix="192.0.2.1/24", priority=200)
    do(engine, type="restart", side=B)  # purges any queue; p1 stale keeps the slot
    do(engine, type="reconnect", side=B)
    do(engine, type="advertise", side=B, prefix="192.0.2.2/24", priority=200)  # queued
    assert waitlist(engine) == [(1, "192.0.2.2/24")]
    do(engine, type="complete", side=B)  # stale p1 withdrawn -> slot frees -> p2 admitted
    snap = engine.snapshot()
    assert cap_view(snap)["waitlist"] == []
    assert egress(engine, "192.0.2.2/24") == B
    assert egress(engine, "192.0.2.1/24") == A  # stale p1 was withdrawn
    eor = [e for e in snap["events"] if e["type"] == "eor"][-1]
    assert eor["admitted"] == ["192.0.2.2/24"]


def test_grace_expiry_backfills_waitlist_in_same_batch():
    engine = cap_only_engine(grace=30)
    do(engine, type="set_cap", side=B, limit=1)
    do(engine, type="advertise", side=B, prefix="192.0.2.1/24", priority=200)
    do(engine, type="restart", side=B)
    do(engine, type="reconnect", side=B)
    do(engine, type="advertise", side=B, prefix="192.0.2.2/24", priority=200)  # queued
    batches_before = engine.snapshot()["metrics"]["recompute_batches"]
    do(engine, type="advance", seconds=30)
    snap = engine.snapshot()
    assert side(engine, B)["state"] == "UP"
    assert cap_view(snap)["waitlist"] == []
    assert egress(engine, "192.0.2.2/24") == B
    # Expiry withdrawal and backfill admission share one published batch.
    assert snap["metrics"]["recompute_batches"] == batches_before + 1


def test_b_readvertise_of_new_prefix_also_respects_cap_and_queues():
    engine = cap_only_engine()
    do(engine, type="set_cap", side=B, limit=1)
    do(engine, type="advertise", side=B, prefix="192.0.2.1/24", priority=200)
    # A re-report of a brand-new B prefix must not bypass the cap.
    do(engine, type="readvertise", side=B, prefix="192.0.2.2/24", priority=200)
    cap = cap_view(engine)
    assert cap["occupied"] == 1
    assert waitlist(engine) == [(1, "192.0.2.2/24")]
    # Re-reporting the queued prefix only refreshes its priority.
    do(engine, type="readvertise", side=B, prefix="192.0.2.2/24", priority=300)
    assert cap_view(engine)["waitlist"][0]["priority"] == 300
    assert waitlist(engine) == [(1, "192.0.2.2/24")]
    # A readvertise of an already accepted (stale) prefix keeps its slot.
    do(engine, type="restart", side=B)
    do(engine, type="reconnect", side=B)
    do(engine, type="readvertise", side=B, prefix="192.0.2.1/24", priority=250)
    assert cap_view(engine)["occupied"] == 1
    row = next(r for r in engine.snapshot()["prefixes"] if r["prefix"] == "192.0.2.1/24")
    assert row["routes"][B]["fresh"] is True and row["routes"][B]["priority"] == 250


def test_a_readvertise_is_unaffected_by_b_cap():
    engine = cap_only_engine()
    do(engine, type="set_cap", side=B, limit=1)
    do(engine, type="restart", side=A)
    do(engine, type="reconnect", side=A)
    # A-side re-reports never go through the B cap gate.
    do(engine, type="readvertise", side=A, prefix="192.0.2.1/24", priority=200)
    assert egress(engine, "192.0.2.1/24") == A


def test_reset_restores_unlimited_cap_and_clears_waitlist():
    engine = cap_only_engine()
    do(engine, type="set_cap", side=B, limit=1)
    do(engine, type="advertise", side=B, prefix="192.0.2.1/24", priority=200)
    do(engine, type="advertise", side=B, prefix="192.0.2.2/24", priority=200)
    assert waitlist(engine) == [(1, "192.0.2.2/24")]
    do(engine, type="reset")
    cap = cap_view(engine)
    assert cap["limited"] is False
    assert cap["limit"] is None
    assert cap["occupied"] == 0
    assert cap["waitlist"] == []
    assert all(row["b_waitlist_rank"] is None for row in engine.snapshot()["prefixes"])
