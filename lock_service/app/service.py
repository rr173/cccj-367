"""业务服务：确认态缓存、串行化、安全接纳/下发/回执。"""
from __future__ import annotations

import threading
from typing import Optional

from . import safety
from .models import (
    DOWN,
    DRAIN,
    DOWNSTREAM,
    HIGH,
    LOW,
    MAX_ACTIVE_BOATS,
    MOVE_IN,
    MOVE_OUT,
    MOVE_SHIFT,
    RAISE,
    UP,
    UPSTREAM,
)
from .storage import Store


class Conflict(Exception):
    """请求违反规则（409）。"""


class NotFound(Exception):
    """资源不存在（404）。"""


class Service:
    def __init__(self, store: Store):
        self.store = store
        self.lock = threading.RLock()
        self.cfg_payload: Optional[dict] = store.load_config()
        self.boats: list[dict] = store.list_boats()
        self.operations: list[dict] = store.list_operations()
        self.levels: Optional[list[str]] = None
        self.water: Optional[int] = None
        if self.cfg_payload is not None:
            self._rebuild_confirmed()

    # ------------------------------------------------------------------
    # 状态重建与快照
    # ------------------------------------------------------------------
    def _rebuild_confirmed(self) -> None:
        cfg = self.cfg_payload
        self.levels = list(cfg["initial_levels"])
        self.water = cfg["initial_water"]
        cap = cfg["capacity"]
        for op in self.operations:
            if op["status"] != "success":
                continue
            t = op["type"]
            if t == RAISE:
                i = op["chamber"]
                self.levels[i] = HIGH
                self.water -= cfg["costs"][i]
            elif t == DRAIN:
                i = op["chamber"]
                self.levels[i] = LOW
                self.water = min(cap, self.water + cfg["recovers"][i])
            # 移船的船位以 boats 表为准，这里只重放水位/水量

    def _config(self):
        if self.cfg_payload is None:
            raise Conflict("shift not configured")
        c = self.cfg_payload
        return safety.Config(
            n=c["chamber_count"],
            costs=tuple(c["costs"]),
            recovers=tuple(c["recovers"]),
            capacity=c["capacity"],
        )

    def _active_boats(self) -> list[dict]:
        return [b for b in self.boats if b["admitted"] and not b["arrived"]]

    def _snap(self) -> safety.Snap:
        cfg = self._config()
        return safety.make_snap(
            cfg,
            self.levels,
            self.water,
            [{"id": b["id"], "direction": b["direction"], "rank": b["rank"],
              "location": b["location"]} for b in self._active_boats()],
        )

    def _pending(self) -> list[dict]:
        return [{k: v for k, v in op.items() if k not in ("status", "result")}
                for op in self.operations if op["status"] == "pending"]

    # ------------------------------------------------------------------
    # 班次配置
    # ------------------------------------------------------------------
    def setup_shift(self, payload: dict) -> dict:
        with self.lock:
            if self.boats or any(op["status"] == "pending" for op in self.operations):
                raise Conflict("shift already in progress; reset before reconfiguring")
            self.store.reset()
            self.boats = []
            self.operations = []
            self.store.save_config(payload)
            self.cfg_payload = payload
            self.levels = list(payload["initial_levels"])
            self.water = payload["initial_water"]
            return payload

    def reset_shift(self) -> None:
        with self.lock:
            self.store.reset()
            self.cfg_payload = None
            self.boats = []
            self.operations = []
            self.levels = None
            self.water = None

    # ------------------------------------------------------------------
    # 登记
    # ------------------------------------------------------------------
    def register(self, endpoint: str, name: Optional[str]) -> dict:
        with self.lock:
            self._config()
            rank = sum(1 for b in self.boats if b["origin"] == endpoint)
            direction = DOWN if endpoint == UPSTREAM else UP
            bid = self.store.insert_boat(name, endpoint, direction, rank)
            boat = self.store.get_boat(bid)
            self.boats.append(boat)
            return boat

    # ------------------------------------------------------------------
    # 接纳
    # ------------------------------------------------------------------
    def _head_unadmitted(self, endpoint: str) -> Optional[dict]:
        candidates = [b for b in self.boats
                      if b["origin"] == endpoint and not b["admitted"]]
        return min(candidates, key=lambda b: b["rank"]) if candidates else None

    def admit(self, boat_id: int) -> dict:
        with self.lock:
            boat = self.store.get_boat(boat_id)
            if boat is None:
                raise NotFound("boat not found")
            if boat["arrived"]:
                raise Conflict("boat already arrived")
            if boat["admitted"]:
                raise Conflict("boat already admitted")
            head = self._head_unadmitted(boat["origin"])
            if head is None or head["id"] != boat_id:
                raise Conflict("only the head boat of the endpoint queue may be admitted")
            if len(self._active_boats()) >= MAX_ACTIVE_BOATS:
                raise Conflict("at most 8 not-yet-arrived boats are allowed")
            snap = self._snap()
            pending = self._pending()
            if not safety.safe_to_admit(snap, pending, boat_id,
                                        boat["direction"], boat["rank"]):
                raise Conflict(
                    "admission rejected: some outcome of pending operations "
                    "could make full passage impossible"
                )
            self.store.mark_admitted(boat_id)
            fresh = self.store.get_boat(boat_id)
            for i, b in enumerate(self.boats):
                if b["id"] == boat_id:
                    self.boats[i] = fresh
            return fresh

    # ------------------------------------------------------------------
    # 下发操作
    # ------------------------------------------------------------------
    def _build_move_op(self, src: int, dst: int, boat_id: int) -> dict:
        cfg = self._config()
        n = cfg.n
        if not (-1 <= src <= n and -1 <= dst <= n) or src == dst:
            raise Conflict("src/dst out of range or equal")
        boat = next((b for b in self._active_boats() if b["id"] == boat_id), None)
        if boat is None:
            raise NotFound("active boat not found")
        if boat["location"] != src:
            raise Conflict("boat is not at src")
        if boat["direction"] == DOWN and dst != src + 1:
            raise Conflict("boat can only move one cell toward its destination")
        if boat["direction"] == UP and dst != src - 1:
            raise Conflict("boat can only move one cell toward its destination")
        if src in (-1, n):
            t = MOVE_IN
            chamber = dst
        elif dst in (-1, n):
            t = MOVE_OUT
            chamber = src
        else:
            t = MOVE_SHIFT
            chamber = src
        return {"type": t, "chamber": chamber, "src": src, "dst": dst,
                "boat_id": boat_id}

    def issue_level(self, chamber: int, action: str) -> dict:
        with self.lock:
            cfg = self._config()
            if not (0 <= chamber < cfg.n):
                raise Conflict("chamber out of range")
            op = {"type": action, "chamber": chamber, "src": None,
                  "dst": None, "boat_id": None}
            return self._issue(op)

    def issue_move(self, src: int, dst: int, boat_id: int) -> dict:
        with self.lock:
            op = self._build_move_op(src, dst, boat_id)
            return self._issue(op)

    def _issue(self, op: dict) -> dict:
        snap = self._snap()
        pending = self._pending()
        reason = safety.validate_issuance(snap, pending, op)
        if reason is not None:
            raise Conflict(reason)
        if not safety.safe_to_issue(snap, pending, op):
            raise Conflict(
                "operation rejected: some outcome of pending operations "
                "could make full passage impossible"
            )
        op_id = self.store.insert_operation(op)
        stored = self.store.get_operation(op_id)
        self.operations.append(stored)
        return stored

    # ------------------------------------------------------------------
    # 回执
    # ------------------------------------------------------------------
    def receipt(self, op_id: int, result: str) -> dict:
        with self.lock:
            op = self.store.get_operation(op_id)
            if op is None:
                raise NotFound("operation not found")
            if op["status"] != "pending":
                if op["status"] == result:
                    return {"op_id": op_id, "effect": "already_confirmed",
                            "result": result}
                raise Conflict(
                    f"conflicting receipt: operation already confirmed as "
                    f"'{op['status']}', cannot overwrite with '{result}'"
                )
            if result == "failure":
                self.store.set_operation_result(op_id, "failure")
                self._refresh_op(op_id)
                return {"op_id": op_id, "effect": "failure_confirmed",
                        "result": "failure"}

            # 成功：应用到确认态
            cfg = self.cfg_payload
            t = op["type"]
            changes: dict = {}
            if t == RAISE:
                i = op["chamber"]
                if self.levels[i] != LOW or self.water < cfg["costs"][i]:
                    raise Conflict(
                        "success receipt invalid against confirmed state")
                self.levels[i] = HIGH
                self.water -= cfg["costs"][i]
                changes = {"level": {str(i): HIGH}, "water": self.water}
            elif t == DRAIN:
                i = op["chamber"]
                if self.levels[i] != HIGH:
                    raise Conflict("success receipt invalid against confirmed state")
                self.levels[i] = LOW
                self.water = min(cfg["capacity"],
                                 self.water + cfg["recovers"][i])
                changes = {"level": {str(i): LOW}, "water": self.water}
            else:
                bid = op["boat_id"]
                boat = next((b for b in self.boats if b["id"] == bid), None)
                if boat is None or not boat["admitted"] or boat["arrived"] \
                        or boat["location"] != op["src"]:
                    raise Conflict("success receipt invalid against confirmed state")
                if t == MOVE_OUT:
                    self.store.mark_arrived(bid)
                    changes = {"arrived": bid}
                else:
                    self.store.update_boat_location(bid, op["dst"])
                    changes = {"boat": bid, "location": op["dst"]}
                fresh = self.store.get_boat(bid)
                for k, b in enumerate(self.boats):
                    if b["id"] == bid:
                        self.boats[k] = fresh
            self.store.set_operation_result(op_id, "success")
            self._refresh_op(op_id)
            return {"op_id": op_id, "effect": "success_confirmed",
                    "result": "success", "changes": changes}

    def _refresh_op(self, op_id: int) -> None:
        fresh = self.store.get_operation(op_id)
        for k, op in enumerate(self.operations):
            if op["op_id"] == op_id:
                self.operations[k] = fresh

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def status(self) -> dict:
        with self.lock:
            if self.cfg_payload is None:
                return {"configured": False, "boats": [],
                        "pending_operations": [], "issuable_operations": [],
                        "next_at_endpoint": {}}
            cfg = self._config()
            snap = self._snap()
            pending = self._pending()
            issuable = safety.issuable_operations(snap, pending)

            next_view = {}
            memo: dict = {}  # 接纳判定之间共享支配记忆
            for endpoint in (UPSTREAM, DOWNSTREAM):
                head = self._head_unadmitted(endpoint)
                if head is None:
                    next_view[endpoint] = None
                    continue
                can_admit = len(self._active_boats()) < MAX_ACTIVE_BOATS
                reason = None
                if can_admit:
                    can_admit = safety.safe_to_admit(
                        snap, pending, head["id"],
                        head["direction"], head["rank"], memo)
                    if not can_admit:
                        reason = ("some outcome of pending operations could "
                                  "make full passage impossible")
                else:
                    reason = "limit of 8 not-yet-arrived boats reached"
                next_view[endpoint] = {
                    "boat_id": head["id"],
                    "name": head["name"],
                    "can_admit": can_admit,
                    "reason": reason,
                }

            return {
                "configured": True,
                "chamber_count": cfg.n,
                "confirmed": {
                    "water": self.water,
                    "capacity": cfg.capacity,
                    "levels": list(self.levels),
                    "chambers": list(snap.occ),
                    "arrived_boat_ids": [b["id"] for b in self.boats
                                         if b["arrived"]],
                },
                "boats": self._boat_views(),
                "pending_operations": [
                    {**op, "locks": safety.op_locks(op)} for op in pending
                ],
                "issuable_operations": [
                    {**op, "locks": safety.op_locks(op)} for op in issuable
                ],
                "next_at_endpoint": next_view,
            }

    def _boat_views(self) -> list[dict]:
        out = []
        for b in self.boats:
            out.append({
                "boat_id": b["id"],
                "name": b["name"],
                "origin": b["origin"],
                "direction": b["direction"],
                "rank": b["rank"],
                "admitted": b["admitted"],
                "arrived": b["arrived"],
                "location": b["location"],
            })
        return out

    def get_operation_view(self, op_id: int) -> dict:
        with self.lock:
            op = self.store.get_operation(op_id)
            if op is None:
                raise NotFound("operation not found")
            return {**op, "locks": safety.op_locks(op)}
