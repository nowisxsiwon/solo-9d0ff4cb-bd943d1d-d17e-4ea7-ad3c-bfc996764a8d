"""In-memory BGP graceful-restart drill model for a dual-uplink border router.

The model has two uplinks/peers (A and B), a handful of IPv4 prefixes and a
per-side, per-prefix priority (local-pref style).  A selected egress is the side
with the highest priority; ties prefer A.  The "A" side is the neighbour used
for the restart drill, while advertisements from "B" can be changed at any
time and take effect immediately.

Key behaviour:

* Restart of A ends its BGP session but keeps its previously advertised routes
  as *stale* routes, so forwarding is not interrupted.  A 30-second grace
  deadline is armed at the first restart.
* For the same prefix a normal (fresh) advertisement always beats a retained
  (stale) one.  A stale route is therefore only used while no live peer
  advertises that prefix; it keeps forwarding alive without shadowing a live
  peer.
* A reconnected A session can re-advertise prefixes one by one.  A normal
  advertisement for a prefix replaces the stale advertisement of that same
  side/prefix, even if its priority is lower.
* If the session drops again before end-of-RIB, all of the previous session's
  advertisements become stale again and must be re-advertised by the next
  session.  The grace deadline is *not* extended; it is still measured from
  the first restart.  Advertisement messages carrying an ended session id are
  ignored.
* End-of-RIB or grace expiry removes every remaining stale route for that side
  in one batch and re-selects only the prefixes whose route set changed.
* The query side reads a published, immutable snapshot.  A batch withdrawal
  can never expose a half-withdrawn table.

The module is intentionally dependency-free so it can be unit tested without
Flask or Docker.
"""

from __future__ import annotations

import copy
import os
import threading
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

SIDES = ("A", "B")
# Smaller rank wins a priority tie.
TIE_ORDER = {"A": 0, "B": 1}

DEFAULT_GRACE_SECONDS = 30

# (prefix, {side: priority}).  There is deliberately no AS path or MED model:
# the drill is about restart retention and incremental re-selection.
DEFAULT_PREFIXES: Tuple[Tuple[str, Dict[str, int]], ...] = (
    ("203.0.113.0/24", {"A": 200, "B": 100}),
    ("198.51.100.0/24", {"A": 100, "B": 200}),
    ("192.0.2.0/24", {"A": 150, "B": 150}),
    ("10.10.9.0/24", {"A": 120}),
    ("100.64.0.0/24", {"A": 60, "B": 80}),
    ("172.20.0.0/16", {"B": 180}),
)

MAX_EVENTS = 500
EVENTS_IN_SNAPSHOT = 200


class ActionError(Exception):
    """An action that the model refuses (mapped to HTTP 4xx by the app)."""

    def __init__(self, message: str, status: int = 400, code: str = "invalid_action"):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


class DrillEngine:
    """Thread-safe graceful-restart drill state machine.

    All mutating calls take ``lock``.  ``snapshot()`` only reads a reference to
    the last fully published snapshot, so readers never need the lock and can
    never observe a partially applied batch.
    """

    def __init__(
        self,
        prefixes: Optional[Sequence[Tuple[str, Mapping[str, int]]]] = None,
        grace_seconds: Optional[int] = None,
    ) -> None:
        self.lock = threading.Lock()
        if grace_seconds is None:
            grace_seconds = int(os.environ.get("GRACE_SECONDS", DEFAULT_GRACE_SECONDS))
        if grace_seconds <= 0:
            raise ValueError("grace_seconds must be positive")
        self.grace_seconds = int(grace_seconds)
        self._config: List[Tuple[str, Dict[str, int]]] = [
            (str(prefix), {str(side): int(prio) for side, prio in prios.items()})
            for prefix, prios in (prefixes if prefixes is not None else DEFAULT_PREFIXES)
        ]
        self._prefix_order = [prefix for prefix, _ in self._config]
        self._prefix_set = set(self._prefix_order)
        self._config_map = {prefix: dict(prios) for prefix, prios in self._config}

        with self.lock:
            self._reset_locked()
            self._append_event(
                "init",
                "演练初始化：A/B 会话建立，所有前缀完成初始选路",
            )
            self._publish()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def snapshot(self) -> Dict[str, Any]:
        """Return the last atomically published snapshot (defensive copy)."""
        snap = self._snapshot
        return copy.deepcopy(snap)

    def builtin_config(self) -> List[Tuple[str, Dict[str, int]]]:
        return [(prefix, dict(prios)) for prefix, prios in self._config]

    def apply(self, action: Mapping[str, Any]) -> Dict[str, Any]:
        """Apply one action and publish a new snapshot.

        On a rejected action the state is unchanged, but the rejection is
        recorded in the event log and a snapshot is still published before the
        error is re-raised.
        """
        if not isinstance(action, Mapping):
            raise ActionError("请求体必须是 JSON 对象", 400, "bad_request")
        atype = action.get("type")
        with self.lock:
            try:
                if atype == "reset":
                    self._act_reset(action)
                elif atype == "restart":
                    self._act_restart(action)
                elif atype == "reconnect":
                    self._act_reconnect(action)
                elif atype == "drop":
                    self._act_drop(action)
                elif atype == "readvertise":
                    self._act_readvertise(action)
                elif atype == "complete":
                    self._act_complete(action)
                elif atype == "advertise":
                    self._act_advertise(action)
                elif atype == "set_cap":
                    self._act_set_cap(action)
                elif atype == "advance":
                    self._act_advance(action)
                else:
                    raise ActionError(
                        f"未知动作 {atype!r}", 400, "unknown_action"
                    )
            except ActionError:
                self._publish()
                raise
            self._publish()
        return self._snapshot

    # ------------------------------------------------------------------
    # Reset / initialisation
    # ------------------------------------------------------------------
    def _reset_locked(self) -> None:
        self.now = 0
        self.routes: Dict[str, Dict[str, Dict[str, Any]]] = {side: {} for side in SIDES}
        self.sides: Dict[str, Dict[str, Any]] = {
            side: {
                "state": "UP",
                "session_up": True,
                "session_id": 1,
                "next_session_seq": 2,
                "last_ended_session_id": None,
                "first_restart_at": None,
                "grace_deadline": None,
                "last_grace_expiry_at": None,
                "counts": {
                    "restart": 0,
                    "reconnect": 0,
                    "drop": 0,
                    "readvertise": 0,
                    "advertise": 0,
                    "withdraw": 0,
                    "eor": 0,
                    "grace_expiry": 0,
                    "stale_ignored": 0,
                    "waitlist_admit": 0,
                    "waitlist_purge": 0,
                },
            }
            for side in SIDES
        }
        self.selection: Dict[str, Optional[str]] = {prefix: None for prefix in self._prefix_order}
        # Side-B receive cap.  ``b_cap`` is None while no cap is configured
        # (unlimited).  Every accepted B prefix occupies one slot, including
        # retained (stale) advertisements inside a grace period.  Prefixes that
        # arrive while every slot is taken wait in FIFO arrival order and do not
        # participate in route selection until admitted.
        self.b_cap: Optional[int] = None
        self.b_waitlist: List[Dict[str, Any]] = []
        self._wait_seq = 0
        self.metrics: Dict[str, Any] = {
            "recompute_batches": 0,
            "recomputed_prefixes": 0,
            "last_recomputed": [],
            "generation": {prefix: 0 for prefix in self._prefix_order},
        }
        self.events: List[Dict[str, Any]] = []
        self.event_seq = 0
        self.publish_seq = 0
        self._snapshot: Optional[Dict[str, Any]] = None

        for prefix, prios in self._config:
            for side in SIDES:
                if side in prios and prios[side] > 0:
                    self.routes[side][prefix] = {
                        "prefix": prefix,
                        "priority": prios[side],
                        "session_id": 1,
                        "fresh": True,
                        "advertised_at": 0,
                        "stale_since": None,
                    }
        self._recompute(self._prefix_order, "initial")

    # ------------------------------------------------------------------
    # Session actions
    # ------------------------------------------------------------------
    def _act_restart(self, action: Mapping[str, Any]) -> None:
        side = self._side(action)
        st = self.sides[side]
        if st["state"] != "UP" or not st["session_up"]:
            raise ActionError(
                "只有会话正常（UP）的一侧可以发起重启；宽限期内请使用“再次掉线”",
                409,
                "bad_state",
            )
        ended = st["session_id"]
        st["state"] = "GRACE"
        st["session_up"] = False
        st["session_id"] = None
        st["last_ended_session_id"] = ended
        st["first_restart_at"] = self.now
        st["grace_deadline"] = self.now + self.grace_seconds
        # A session ending clears that session's waitlisted prefixes; they
        # never reached the route table, so no selection changes are needed.
        purged = self._purge_session_waitlist(side, ended)
        stale_count, rescoped = self._restale_locked(side, "restart_stale_preference")
        st["counts"]["restart"] += 1
        self._append_event(
            "restart",
            (
                f"邻居 {side} 重启：会话 {ended} 结束，链路/转发表保持；"
                f"{stale_count} 条旧通告进入 {self.grace_seconds}s 宽限期"
                + (f"；{len(rescoped)} 条前缀改走正常通告" if rescoped else "")
            ),
            side=side,
            affected=rescoped,
            extra={"ended_session_id": ended, "stale_count": stale_count},
        )

    def _act_reconnect(self, action: Mapping[str, Any]) -> None:
        side = self._side(action)
        st = self.sides[side]
        if st["session_up"]:
            raise ActionError("该侧会话已建立，无需重连", 409, "bad_state")
        if st["state"] not in ("GRACE", "DOWN"):
            raise ActionError("该侧当前状态不允许重连", 409, "bad_state")
        prev_state = st["state"]
        new_session = st["next_session_seq"]
        st["next_session_seq"] += 1
        st["session_id"] = new_session
        st["session_up"] = True
        if prev_state == "DOWN":
            # Grace already expired: old routes were withdrawn, this is a
            # normal fresh session with no stale state to retain.
            st["state"] = "UP"
            st["first_restart_at"] = None
            st["grace_deadline"] = None
        st["counts"]["reconnect"] += 1
        if st["state"] == "GRACE":
            remaining = self._remaining(st)
            message = (
                f"邻居 {side} 重连：建立会话 {new_session}；宽限期仍按首次重启计时，"
                f"剩余 {remaining}s，旧通告等待逐条重报或报齐"
            )
        else:
            message = (
                f"邻居 {side} 重连：建立会话 {new_session}；上次宽限期已结束，"
                "需重新通告前缀"
            )
        self._append_event(
            "reconnect",
            message,
            side=side,
            extra={"session_id": new_session, "previous_state": prev_state},
        )

    def _act_drop(self, action: Mapping[str, Any]) -> None:
        side = self._side(action)
        st = self.sides[side]
        if st["state"] != "GRACE" or not st["session_up"]:
            raise ActionError(
                "只有宽限期内且会话已重连时，才能模拟“再次掉线”",
                409,
                "bad_state",
            )
        ended = st["session_id"]
        st["session_up"] = False
        st["session_id"] = None
        st["last_ended_session_id"] = ended
        purged = self._purge_session_waitlist(side, ended)
        stale_count, rescoped = self._restale_locked(side, "drop_stale_preference")
        st["counts"]["drop"] += 1
        self._append_event(
            "drop",
            (
                f"邻居 {side} 在报齐前再次掉线：会话 {ended} 的通告转为旧通告；"
                f"共 {stale_count} 条待新会话重报，宽限期不变（剩余 "
                f"{self._remaining(st)}s）"
                + (f"；{len(rescoped)} 条前缀改走正常通告" if rescoped else "")
            ),
            side=side,
            affected=rescoped,
            extra={"ended_session_id": ended, "stale_count": stale_count},
        )

    def _act_readvertise(self, action: Mapping[str, Any]) -> None:
        side = self._side(action)
        prefix = self._prefix(action)
        st = self.sides[side]

        # A message carrying an ended session id is a late message: drop it
        # before touching any route, even if the prefix is otherwise valid.
        explicit_session = action.get("session_id")
        if explicit_session is not None:
            if isinstance(explicit_session, bool) or not isinstance(explicit_session, int):
                raise ActionError("session_id 必须是整数", 400, "bad_session")
            active = st["session_id"]
            if active is None or explicit_session != active:
                st["counts"]["stale_ignored"] += 1
                self._append_event(
                    "stale_ignored",
                    (
                        f"忽略迟到消息：会话 {explicit_session} 已失效"
                        f"（当前会话 {active if active is not None else '未建立'}），"
                        f"未改动 {prefix}"
                    ),
                    side=side,
                    extra={
                        "offered_session_id": explicit_session,
                        "active_session_id": active,
                        "prefix": prefix,
                    },
                )
                raise ActionError(
                    f"迟到消息来自已失效的会话 {explicit_session}，已丢弃",
                    409,
                    "stale_session",
                )

        if not st["session_up"]:
            raise ActionError("该侧会话未建立，不能重报前缀", 409, "bad_state")

        priority = action.get("priority")
        old = self.routes[side].get(prefix)
        if priority is None:
            # A re-report means "send the previous advertisement again": keep
            # the priority that the previous session advertised when we still
            # have that stale entry, otherwise fall back to the built-in value.
            if old is not None:
                priority = old["priority"]
            else:
                configured = self._config_map.get(prefix, {}).get(side)
                if configured is None or configured <= 0:
                    raise ActionError(
                        f"{side} 侧没有 {prefix} 的内置优先级，请显式提供 priority",
                        400,
                        "no_builtin_priority",
                    )
                priority = configured
        priority = self._priority(priority)

        # Side B is subject to the receive cap.  Re-reporting a prefix that is
        # already accepted (including a retained stale one) just refreshes it
        # and keeps its slot; a brand-new prefix must win a slot like any other
        # B advertisement, otherwise it joins the FIFO waitlist.  Side A has no
        # cap and keeps the original readvertise behaviour below.
        if side == "B":
            waiting = self._waitlist_entry(side, prefix)
            if waiting is not None:
                waiting["priority"] = priority
                waiting["session_id"] = st["session_id"]
                st["counts"]["readvertise"] += 1
                self._append_event(
                    "waitlist_update",
                    f"{side} 侧候补 {prefix} 重报：优先级更新为 {priority}，候补顺序不变",
                    side=side,
                    extra={"prefix": prefix, "priority": priority, "wait_seq": waiting["seq"]},
                )
                return
            if old is None and not self._has_free_slot(side):
                entry = self._enqueue_waitlist(side, prefix, priority)
                st["counts"]["readvertise"] += 1
                self._append_event(
                    "waitlist_enqueue",
                    (
                        f"{side} 侧名额已满：重报的新前缀 {prefix}（优先级 {priority}）进入候补，"
                        f"当前候补第 {self._waitlist_rank(entry)} 位，暂不参与选路"
                    ),
                    side=side,
                    extra={"prefix": prefix, "priority": priority, "wait_seq": entry["seq"]},
                )
                return

        was_stale = old is not None and not old["fresh"]
        self.routes[side][prefix] = {
            "prefix": prefix,
            "priority": priority,
            "session_id": st["session_id"],
            "fresh": True,
            "advertised_at": self.now,
            "stale_since": None,
        }
        st["counts"]["readvertise"] += 1
        self._recompute([prefix], "readvertise")
        self._append_event(
            "readvertise",
            (
                f"邻居 {side} 通过会话 {st['session_id']} 重报 {prefix}"
                f"（优先级 {priority}）"
                + ("，同前缀旧通告已被正常通告替换" if was_stale else "")
            ),
            side=side,
            affected=[prefix],
            extra={"session_id": st["session_id"], "priority": priority},
        )

    def _act_complete(self, action: Mapping[str, Any]) -> None:
        side = self._side(action)
        st = self.sides[side]
        if st["state"] != "GRACE":
            raise ActionError("只有宽限期内的邻居才能报齐（EOR）", 409, "bad_state")
        if not st["session_up"]:
            raise ActionError("会话尚未重连，不能报齐", 409, "bad_state")
        stale_prefixes = self._stale_prefixes(side)
        for prefix in stale_prefixes:
            del self.routes[side][prefix]
        # Withdrawn stale routes free slots; admit waitlisted prefixes in
        # arrival order, then re-select every affected prefix (withdrawals and
        # admissions) as a single batch inside one published snapshot.
        batch = list(stale_prefixes)
        admitted = self._admit_waitlist(side, "eor_backfill", batch=batch)
        self._recompute(batch, "eor_batch_withdraw")
        st["state"] = "UP"
        st["first_restart_at"] = None
        st["grace_deadline"] = None
        st["counts"]["eor"] += 1
        self._append_event(
            "eor",
            (
                f"邻居 {side} 报齐（EOR）：整批撤下 {len(stale_prefixes)} 条未重报路由，"
                f"仅重选 {len(batch)} 条受影响前缀"
                + (f"；腾出名额后按序接收 {len(admitted)} 条候补" if admitted else "")
            ),
            side=side,
            affected=batch,
            extra={"withdrawn": len(stale_prefixes), "admitted": admitted},
        )

    def _act_advertise(self, action: Mapping[str, Any]) -> None:
        """Normal advertisement/withdrawal, normally used for side B."""
        side = self._side(action)
        prefix = self._prefix(action)
        st = self.sides[side]
        if not st["session_up"]:
            raise ActionError("该侧会话未建立，不能修改通告", 409, "bad_state")

        priority = action.get("priority", None)
        old = self.routes[side].get(prefix)
        waiting = self._waitlist_entry(side, prefix)
        if priority is None:
            if waiting is not None:
                # Explicit withdrawal while still queued: leave the queue at
                # once; no route table entry exists yet.
                self.b_waitlist.remove(waiting)
                st["counts"]["withdraw"] += 1
                self._append_event(
                    "withdraw",
                    f"{side} 侧撤销候补 {prefix}，已移出候补队列",
                    side=side,
                    extra={"waitlisted": True},
                )
                return
            if old is not None:
                del self.routes[side][prefix]
                st["counts"]["withdraw"] += 1
                # Freeing a slot may admit waitlisted prefixes.  The
                # withdrawal and every admission are re-selected together as
                # one batch so queries only see the completed result.
                batch: List[str] = [prefix]
                admitted = self._admit_waitlist(side, "withdraw_backfill", batch=batch)
                self._recompute(batch, "withdraw_backfill" if admitted else "withdraw")
                self._append_event(
                    "withdraw",
                    f"{side} 侧撤销 {prefix} 通告"
                    + (f"；腾出名额后按序接收 {len(admitted)} 条候补" if admitted else ""),
                    side=side,
                    affected=batch,
                    extra={"admitted": admitted},
                )
            else:
                self._append_event(
                    "noop",
                    f"{side} 侧未通告 {prefix}，无需撤销",
                    side=side,
                )
            return

        priority = self._priority(priority)
        if waiting is not None:
            # Another announcement for a queued prefix only refreshes its
            # priority; its arrival position in the queue is unchanged.
            waiting["priority"] = priority
            waiting["session_id"] = st["session_id"]
            st["counts"]["advertise"] += 1
            self._append_event(
                "waitlist_update",
                f"{side} 侧候补 {prefix} 再次通告：优先级更新为 {priority}，候补顺序不变",
                side=side,
                extra={"prefix": prefix, "priority": priority, "wait_seq": waiting["seq"]},
            )
            return

        if old is not None:
            # Updates/re-reports of an accepted prefix always work and keep its
            # slot, even while the cap is full.
            self.routes[side][prefix] = {
                "prefix": prefix,
                "priority": priority,
                "session_id": st["session_id"],
                "fresh": True,
                "advertised_at": self.now,
                "stale_since": None,
            }
            self._recompute([prefix], "advertise")
            st["counts"]["advertise"] += 1
            self._append_event(
                "advertise",
                f"{side} 侧更新 {prefix} 通告，优先级 {priority}",
                side=side,
                affected=[prefix],
                extra={"priority": priority},
            )
            return

        # A brand-new prefix: it must win a slot before joining route
        # selection; otherwise it joins the FIFO waitlist.
        if self._has_free_slot(side):
            self._install_route(side, prefix, priority, reason="advertise")
            st["counts"]["advertise"] += 1
            self._append_event(
                "advertise",
                f"{side} 侧接收新前缀 {prefix}（优先级 {priority}），占用一个名额",
                side=side,
                affected=[prefix],
                extra={"priority": priority},
            )
        else:
            entry = self._enqueue_waitlist(side, prefix, priority)
            st["counts"]["advertise"] += 1
            self._append_event(
                "waitlist_enqueue",
                (
                    f"{side} 侧名额已满：{prefix}（优先级 {priority}）进入候补，"
                    f"当前候补第 {self._waitlist_rank(entry)} 位，暂不参与选路"
                ),
                side=side,
                extra={"prefix": prefix, "priority": priority, "wait_seq": entry["seq"]},
            )

    def _act_set_cap(self, action: Mapping[str, Any]) -> None:
        """Configure (or lift) the side-B prefix receive cap."""
        side = self._side(action)
        if side != "B":
            raise ActionError("接收上限仅支持 B 上联", 400, "bad_side")
        raw = action.get("limit", None)
        if raw is None:
            new_cap = None
        else:
            if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
                raise ActionError("limit 必须是正整数；留空/ null 表示不限额", 400, "bad_cap")
            new_cap = raw

        occupied = self._occupied_slots(side)
        if new_cap is not None and new_cap < occupied:
            # Lowering below the current occupancy would evict live routes,
            # which the drill forbids: keep the previous cap untouched.
            raise ActionError(
                (
                    f"新上限 {new_cap} 低于当前已占用名额 {occupied}，"
                    "已保留原上限不变"
                ),
                409,
                "cap_below_occupied",
            )

        previous = self.b_cap
        self.b_cap = new_cap
        if new_cap is None:
            message = "B 上联接收上限已取消，恢复不限额"
        else:
            message = f"B 上联接收上限设为 {new_cap}（当前已占用 {occupied} 个名额）"
        self._append_event(
            "set_cap",
            message,
            side=side,
            extra={"limit": new_cap, "previous_limit": previous, "occupied": occupied},
        )
        # Raising the cap (or lifting it) frees slots: admit waitlisted
        # prefixes in arrival order and re-select them in one batch.
        batch: List[str] = []
        self._admit_waitlist(side, "cap_backfill", batch=batch)
        if batch:
            self._recompute(batch, "cap_backfill")

    def _act_advance(self, action: Mapping[str, Any]) -> None:
        seconds = action.get("seconds")
        if isinstance(seconds, bool) or not isinstance(seconds, int) or seconds <= 0:
            raise ActionError("seconds 必须是正整数", 400, "bad_seconds")
        target = self.now + seconds
        start = self.now
        # Process due grace expiries in deadline order, at their own logical
        # time, then leave the clock at the requested target.
        due = [
            side
            for side in SIDES
            if self.sides[side]["state"] == "GRACE"
            and self.sides[side]["grace_deadline"] is not None
            and self.sides[side]["grace_deadline"] <= target
        ]
        due.sort(key=lambda s: self.sides[s]["grace_deadline"])
        for side in due:
            self.now = self.sides[side]["grace_deadline"]
            self._expire_grace(side)
        self.now = target
        self._append_event(
            "advance",
            f"时钟推进 {seconds}s：T+{start}s → T+{target}s",
            extra={"from": start, "to": target},
        )

    # ------------------------------------------------------------------
    # Grace expiry
    # ------------------------------------------------------------------
    def _expire_grace(self, side: str) -> None:
        st = self.sides[side]
        stale_prefixes = self._stale_prefixes(side)
        for prefix in stale_prefixes:
            del self.routes[side][prefix]
        batch = list(stale_prefixes)
        admitted = self._admit_waitlist(side, "grace_expiry_backfill", batch=batch)
        self._recompute(batch, "grace_expiry_batch_withdraw")
        st["state"] = "UP" if st["session_up"] else "DOWN"
        st["first_restart_at"] = None
        st["grace_deadline"] = None
        st["last_grace_expiry_at"] = self.now
        st["counts"]["grace_expiry"] += 1
        self._append_event(
            "grace_expired",
            (
                f"邻居 {side} 宽限期到期：整批撤下 {len(stale_prefixes)} 条未重报路由，"
                f"仅重选 {len(batch)} 条受影响前缀；"
                + ("会话在线，转为正常" if st["session_up"] else "会话仍离线")
                + (f"；腾出名额后按序接收 {len(admitted)} 条候补" if admitted else "")
            ),
            side=side,
            affected=batch,
            extra={"withdrawn": len(stale_prefixes), "admitted": admitted},
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _mark_side_stale(self, side: str) -> int:
        """Mark all fresh routes of a side stale (retained for forwarding)."""
        count = 0
        for ad in self.routes[side].values():
            if ad["fresh"]:
                ad["fresh"] = False
                ad["stale_since"] = self.now
                count += 1
        return count

    def _restale_locked(self, side: str, reason: str) -> Tuple[int, List[str]]:
        """Turn a side's live advertisements stale and re-select what changed.

        Selection prefers a normal advertisement over a retained one for the
        same prefix, so demoting this side's routes can move prefixes to the
        other side immediately.  Only prefixes this side advertised can change,
        and they are recomputed together as one batch.
        """
        count = self._mark_side_stale(side)
        affected = self._stale_prefixes(side)
        self._recompute(affected, reason)
        rescoped = [prefix for prefix in affected if self.selection.get(prefix) != side]
        return count, rescoped

    def _stale_prefixes(self, side: str) -> List[str]:
        return [
            prefix
            for prefix in self._prefix_order
            if prefix in self.routes[side] and not self.routes[side][prefix]["fresh"]
        ]

    # ------------------------------------------------------------ B cap ----
    def _occupied_slots(self, side: str) -> int:
        """Slots taken by accepted prefixes on a side.

        Each accepted prefix occupies one slot, including retained (stale)
        advertisements kept for forwarding during the grace period.
        """
        return len(self.routes[side])

    def _has_free_slot(self, side: str) -> bool:
        cap = self.b_cap if side == "B" else None
        if cap is None:
            return True
        return self._occupied_slots(side) < cap

    def _waitlist_entry(self, side: str, prefix: str) -> Optional[Dict[str, Any]]:
        for entry in self.b_waitlist:
            if entry["side"] == side and entry["prefix"] == prefix:
                return entry
        return None

    def _waitlist_rank(self, entry: Mapping[str, Any]) -> int:
        for idx, queued in enumerate(self.b_waitlist, start=1):
            if queued is entry or queued["seq"] == entry["seq"]:
                return idx
        return 0

    def _enqueue_waitlist(self, side: str, prefix: str, priority: int) -> Dict[str, Any]:
        self._wait_seq += 1
        entry = {
            "seq": self._wait_seq,
            "side": side,
            "prefix": prefix,
            "priority": priority,
            "session_id": self.sides[side]["session_id"],
            "enqueued_at": self.now,
        }
        self.b_waitlist.append(entry)
        return entry

    def _install_route(self, side: str, prefix: str, priority: int, reason: str) -> None:
        self.routes[side][prefix] = {
            "prefix": prefix,
            "priority": priority,
            "session_id": self.sides[side]["session_id"],
            "fresh": True,
            "advertised_at": self.now,
            "stale_since": None,
        }
        self._recompute([prefix], reason)

    def _install_route_deferred(self, side: str, prefix: str, priority: int) -> None:
        """Install a route without re-selecting yet.

        The caller batches every affected prefix (withdrawals and admissions
        alike) into a single ``_recompute`` call, so a published snapshot can
        never show the withdrawal without the backfill or vice versa.
        """
        self.routes[side][prefix] = {
            "prefix": prefix,
            "priority": priority,
            "session_id": self.sides[side]["session_id"],
            "fresh": True,
            "advertised_at": self.now,
            "stale_since": None,
        }

    def _admit_waitlist(
        self, side: str, reason: str, batch: Optional[List[str]] = None
    ) -> List[str]:
        """Admit still-valid waitlisted prefixes in arrival order.

        Called whenever slots may have freed (withdrawal, EOR, grace expiry,
        cap raised).  When ``batch`` is supplied the admitted prefixes are
        installed but their re-selection is deferred into that batch, so the
        triggering change and the backfill land in one atomic snapshot;
        otherwise each admission re-selects on its own (still under the lock).
        """
        admitted: List[str] = []
        if not self.b_waitlist:
            return admitted
        for entry in list(self.b_waitlist):
            if entry["side"] != side:
                continue
            if not self._has_free_slot(side):
                break
            self.b_waitlist.remove(entry)
            if batch is None:
                self._install_route(side, entry["prefix"], entry["priority"], reason)
            else:
                self._install_route_deferred(side, entry["prefix"], entry["priority"])
                batch.append(entry["prefix"])
            admitted.append(entry["prefix"])
        if admitted:
            self.sides[side]["counts"]["waitlist_admit"] = (
                self.sides[side]["counts"].get("waitlist_admit", 0) + len(admitted)
            )
            self._append_event(
                "waitlist_admit",
                (
                    f"{side} 侧腾出名额：按候补顺序接收 {len(admitted)} 条前缀"
                    f"（{', '.join(admitted)}），并在同一批完成选路"
                ),
                side=side,
                affected=admitted,
                extra={"admitted": list(admitted), "reason": reason},
            )
        return admitted

    def _purge_session_waitlist(self, side: str, ended_session_id: Optional[int]) -> int:
        """Drop waitlist entries owned by a session that just ended."""
        before = len(self.b_waitlist)
        purged = [
            entry
            for entry in self.b_waitlist
            if entry["side"] == side
            and (ended_session_id is None or entry["session_id"] == ended_session_id)
        ]
        if not purged:
            return 0
        for entry in purged:
            self.b_waitlist.remove(entry)
        self.sides[side]["counts"]["waitlist_purge"] = (
            self.sides[side]["counts"].get("waitlist_purge", 0) + len(purged)
        )
        self._append_event(
            "waitlist_purge",
            (
                f"{side} 侧会话 {ended_session_id} 结束：清除该会话 "
                f"{len(purged)} 条候补（{', '.join(e['prefix'] for e in purged)}）"
            ),
            side=side,
            extra={"session_id": ended_session_id, "purged": [e["prefix"] for e in purged]},
        )
        return len(purged)

    def _best_egress(self, prefix: str) -> Tuple[Optional[str], bool]:
        candidates = []
        for side in SIDES:
            ad = self.routes[side].get(prefix)
            if ad is not None and ad["priority"] > 0:
                candidates.append((ad["priority"], TIE_ORDER[side], side))
        if not candidates:
            return None, False
        # "同前缀优先用正常通告": for the same prefix a fresh (normal)
        # advertisement beats a retained (stale) one.  Only routes of equal
        # freshness are compared by priority; among them a tie goes to A.
        # A stale route is therefore used only when no normal advertisement
        # exists for that prefix, which is what keeps forwarding alive across
        # the restart without letting old state shadow a live peer.
        candidates.sort(
            key=lambda item: (
                0 if self.routes[item[2]][prefix]["fresh"] else 1,
                -item[0],
                item[1],
            )
        )
        best = candidates[0]
        tie = (
            len(candidates) > 1
            and candidates[1][0] == best[0]
            and self.routes[candidates[1][2]][prefix]["fresh"]
            == self.routes[best[2]][prefix]["fresh"]
        )
        return best[2], tie

    def _recompute(self, prefixes: Iterable[str], reason: str) -> List[str]:
        """Re-select only the supplied prefixes; record the batch for audit."""
        affected = sorted({p for p in prefixes if p in self._prefix_set})
        for prefix in affected:
            egress, _ = self._best_egress(prefix)
            self.selection[prefix] = egress
            self.metrics["generation"][prefix] += 1
        if affected:
            self.metrics["recompute_batches"] += 1
            self.metrics["recomputed_prefixes"] += len(affected)
            self.metrics["last_recomputed"] = affected
            # Keep reason handy for tests/UI; not itself an event.
            self.metrics["last_reason"] = reason
        return affected

    def _remaining(self, st: Mapping[str, Any]) -> int:
        if st.get("grace_deadline") is None:
            return 0
        return max(0, int(st["grace_deadline"] - self.now))

    def _side(self, action: Mapping[str, Any]) -> str:
        side = action.get("side", "A")
        if side not in SIDES:
            raise ActionError("side 必须是 A 或 B", 400, "bad_side")
        return side

    def _prefix(self, action: Mapping[str, Any]) -> str:
        prefix = action.get("prefix")
        if prefix not in self._prefix_set:
            raise ActionError(f"未知前缀 {prefix!r}", 400, "bad_prefix")
        return prefix

    def _priority(self, value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
            raise ActionError("priority 必须是 1..65535 的整数", 400, "bad_priority")
        return value

    def _act_reset(self, action: Mapping[str, Any]) -> None:
        self._reset_locked()
        self._append_event("reset", "演练已重置：时钟归零，A/B 恢复初始通告")

    # ------------------------------------------------------------------
    # Events / snapshot publication
    # ------------------------------------------------------------------
    def _append_event(
        self,
        event_type: str,
        message: str,
        side: Optional[str] = None,
        affected: Optional[Sequence[str]] = None,
        extra: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.event_seq += 1
        event: Dict[str, Any] = {
            "seq": self.event_seq,
            "time": self.now,
            "type": event_type,
            "side": side,
            "message": message,
            "affected": list(affected or []),
        }
        if extra:
            event.update(extra)
        self.events.append(event)
        if len(self.events) > MAX_EVENTS:
            del self.events[: len(self.events) - MAX_EVENTS]

    def _selected_view(self, prefix: str) -> Dict[str, Any]:
        egress = self.selection.get(prefix)
        if egress is None:
            return {
                "egress": None,
                "reachable": False,
                "priority": None,
                "fresh": None,
                "session_id": None,
                "tie_break": False,
                "via_stale": False,
            }
        ad = self.routes[egress].get(prefix)
        if ad is None:  # defensive; mutations recompute before publishing
            return {
                "egress": None,
                "reachable": False,
                "priority": None,
                "fresh": None,
                "session_id": None,
                "tie_break": False,
                "via_stale": False,
            }
        tie = False
        for other in SIDES:
            if other == egress:
                continue
            other_ad = self.routes[other].get(prefix)
            if (
                other_ad is not None
                and other_ad["priority"] == ad["priority"]
                and other_ad["fresh"] == ad["fresh"]
            ):
                tie = True
                break
        return {
            "egress": egress,
            "reachable": True,
            "priority": ad["priority"],
            "fresh": ad["fresh"],
            "session_id": ad["session_id"],
            "tie_break": tie,
            "via_stale": not ad["fresh"],
        }

    def _route_view(self, side: str, prefix: str) -> Optional[Dict[str, Any]]:
        ad = self.routes[side].get(prefix)
        if ad is None:
            return None
        view = {
            "priority": ad["priority"],
            "fresh": ad["fresh"],
            "session_id": ad["session_id"],
            "advertised_at": ad["advertised_at"],
            "age": max(0, self.now - ad["advertised_at"]),
            "stale_since": ad["stale_since"],
        }
        if not ad["fresh"] and ad["stale_since"] is not None:
            view["stale_age"] = max(0, self.now - ad["stale_since"])
        return view

    def _publish(self) -> None:
        sides_view: Dict[str, Any] = {}
        for side in SIDES:
            st = self.sides[side]
            sides_view[side] = {
                "state": st["state"],
                "session_up": st["session_up"],
                "session_id": st["session_id"],
                "last_ended_session_id": st["last_ended_session_id"],
                "grace_deadline": st["grace_deadline"],
                "grace_remaining": self._remaining(st) if st["state"] == "GRACE" else None,
                "first_restart_at": st["first_restart_at"],
                "last_grace_expiry_at": st["last_grace_expiry_at"],
                "stale_count": len(self._stale_prefixes(side)),
                "counts": dict(st["counts"]),
            }

        prefixes_view = []
        waitlisted_prefixes = {entry["prefix"]: rank for rank, entry in enumerate(self.b_waitlist, start=1)}
        for prefix in self._prefix_order:
            prefixes_view.append(
                {
                    "prefix": prefix,
                    "builtin": dict(self._config_map[prefix]),
                    "selected": self._selected_view(prefix),
                    "routes": {
                        "A": self._route_view("A", prefix),
                        "B": self._route_view("B", prefix),
                    },
                    "b_waitlist_rank": waitlisted_prefixes.get(prefix),
                    "generation": self.metrics["generation"][prefix],
                }
            )

        self.publish_seq += 1
        b_occupied = self._occupied_slots("B")
        cap_view: Dict[str, Any] = {
            "side": "B",
            "limit": self.b_cap,
            "limited": self.b_cap is not None,
            "occupied": b_occupied,
            "available": None if self.b_cap is None else max(0, self.b_cap - b_occupied),
            "waitlist": [
                {
                    "rank": idx,
                    "seq": entry["seq"],
                    "side": entry["side"],
                    "prefix": entry["prefix"],
                    "priority": entry["priority"],
                    "session_id": entry["session_id"],
                    "enqueued_at": entry["enqueued_at"],
                }
                for idx, entry in enumerate(self.b_waitlist, start=1)
            ],
        }
        self._snapshot = {
            "now": self.now,
            "grace_seconds": self.grace_seconds,
            "publish_seq": self.publish_seq,
            "sides": sides_view,
            "cap": cap_view,
            "prefixes": prefixes_view,
            "metrics": {
                "recompute_batches": self.metrics["recompute_batches"],
                "recomputed_prefixes": self.metrics["recomputed_prefixes"],
                "last_recomputed": list(self.metrics["last_recomputed"]),
                "last_reason": self.metrics.get("last_reason"),
                "generation": dict(self.metrics["generation"]),
            },
            "events": [dict(event) for event in self.events[-EVENTS_IN_SNAPSHOT:]],
            "event_total": self.event_seq,
            "builtin": {prefix: dict(prios) for prefix, prios in self._config},
        }
