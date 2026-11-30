"""业务服务：确认态缓存、串行化、安全接纳/下发/回执，以及结算。"""
from __future__ import annotations

import json
import threading
from typing import Optional

from . import safety
from .models import (
    CORRECTION_CHARGE,
    CORRECTION_CREDIT,
    DOWN,
    DRAIN,
    DRAIN_REFUND,
    DOWNSTREAM,
    HIGH,
    LOW,
    MAX_ACTIVE_BOATS,
    MOVE_IN,
    MOVE_OUT,
    MOVE_SHIFT,
    PUBLIC_ACCOUNT,
    RAISE,
    RAISE_EXPENSE,
    UP,
    UPSTREAM,
)
from .storage import Store


class Conflict(Exception):
    """请求违反规则（409）。"""


class NotFound(Exception):
    """资源不存在（404）。"""


def _params(spec: dict) -> str:
    return json.dumps(spec, sort_keys=True, ensure_ascii=False)


class Service:
    def __init__(self, store: Store):
        self.store = store
        self.lock = threading.RLock()
        self.cfg_payload: Optional[dict] = store.load_config()
        self.shift_id: Optional[int] = None
        self.boats: list[dict] = []
        self.operations: list[dict] = []
        self.levels: Optional[list[str]] = None
        self.water: Optional[int] = None
        if self.cfg_payload is not None:
            self.shift_id = store.ensure_legacy_shift()
            self.boats = store.list_boats()
            self.operations = store.list_operations(self.shift_id)
            self._rebuild_confirmed()

    # ------------------------------------------------------------------
    # 状态重建与快照
    # ------------------------------------------------------------------
    @property
    def accounting(self) -> bool:
        return bool(self.cfg_payload
                    and self.cfg_payload.get("accounting_enabled"))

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

    def _boat(self, boat_id: int) -> Optional[dict]:
        return next((b for b in self.boats if b["id"] == boat_id), None)

    # ------------------------------------------------------------------
    # 班次配置
    # ------------------------------------------------------------------
    def setup_shift(self, payload: dict) -> dict:
        with self.lock:
            if self.cfg_payload is not None and (
                    self.boats
                    or any(op["status"] == "pending"
                           for op in self.operations)):
                raise Conflict(
                    "shift already in progress; reset before reconfiguring")
            initial_high = [i for i, lvl in
                            enumerate(payload["initial_levels"]) if lvl == HIGH]
            sid = self.store.start_shift(payload, initial_high)
            self.shift_id = sid
            self.cfg_payload = payload
            self.boats = []
            self.operations = []
            self.levels = list(payload["initial_levels"])
            self.water = payload["initial_water"]
            return {**payload, "shift_id": sid}

    def reset_shift(self) -> None:
        with self.lock:
            self.store.reset_shift()
            self.cfg_payload = None
            self.shift_id = None
            self.boats = []
            self.operations = []
            self.levels = None
            self.water = None

    # ------------------------------------------------------------------
    # 登记
    # ------------------------------------------------------------------
    def register(self, endpoint: str, name: Optional[str],
                 payer: Optional[str] = None) -> dict:
        with self.lock:
            self._config()
            rank = sum(1 for b in self.boats if b["origin"] == endpoint)
            direction = DOWN if endpoint == UPSTREAM else UP
            normalized = payer.strip() if payer and payer.strip() \
                else PUBLIC_ACCOUNT
            bid = self.store.insert_boat(name, endpoint, direction, rank,
                                         normalized)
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
        op_id = self.store.insert_operation(op, self.shift_id)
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
            if op["status"] == "abandoned":
                raise Conflict("operation belongs to a closed shift")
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

            # 成功：应用到确认态；核算班次在同一事务里记账
            cfg = self.cfg_payload
            t = op["type"]
            changes: dict = {}
            flow = None
            raise_account = None
            open_upsert = None
            open_delete = None
            boat_change = None
            new_level: Optional[str] = None
            new_water: Optional[int] = None
            if t == RAISE:
                i = op["chamber"]
                if self.levels[i] != LOW or self.water < cfg["costs"][i]:
                    raise Conflict(
                        "success receipt invalid against confirmed state")
                new_level, new_water = HIGH, self.water - cfg["costs"][i]
                changes = {"level": {str(i): HIGH}, "water": new_water}
                if self.accounting:
                    payer = self._chamber_payer(i)
                    flow = {
                        "shift_id": self.shift_id, "kind": RAISE_EXPENSE,
                        "amount": cfg["costs"][i], "payer": payer,
                        "chamber": i, "op_id": op_id,
                        "source_raise_op_id": op_id,
                    }
                    raise_account = {
                        "raise_op_id": op_id, "shift_id": self.shift_id,
                        "chamber": i, "original_payer": payer,
                        "current_payer": payer,
                    }
                    open_upsert = {
                        "shift_id": self.shift_id, "chamber": i,
                        "raise_op_id": op_id, "payer": payer,
                        "source": "raise",
                    }
            elif t == DRAIN:
                i = op["chamber"]
                if self.levels[i] != HIGH:
                    raise Conflict("success receipt invalid against confirmed state")
                new_level = LOW
                new_water = min(cfg["capacity"],
                                self.water + cfg["recovers"][i])
                changes = {"level": {str(i): LOW}, "water": new_water}
                if self.accounting:
                    flow = self._settle_drain(i, op_id, self.water)
                    open_delete = (self.shift_id, i)
            else:
                bid = op["boat_id"]
                boat = next((b for b in self.boats if b["id"] == bid), None)
                if boat is None or not boat["admitted"] or boat["arrived"] \
                        or boat["location"] != op["src"]:
                    raise Conflict("success receipt invalid against confirmed state")
                if t == MOVE_OUT:
                    changes = {"arrived": bid}
                    boat_change = {"boat_id": bid, "arrived": True}
                else:
                    changes = {"boat": bid, "location": op["dst"]}
                    boat_change = {"boat_id": bid, "location": op["dst"]}

            self.store.apply_success_receipt(
                op_id,
                boat_change=boat_change,
                flow=flow,
                raise_account=raise_account,
                open_upsert=open_upsert,
                open_delete=open_delete,
            )
            # 事务提交成功后才更新内存缓存，避免记账与确认态分裂
            if new_level is not None:
                self.levels[op["chamber"]] = new_level
                self.water = new_water
            self._refresh_op(op_id)
            if boat_change is not None:
                self._refresh_boat(boat_change["boat_id"])
            return {"op_id": op_id, "effect": "success_confirmed",
                    "result": "success", "changes": changes}

    def _chamber_payer(self, chamber: int) -> str:
        """确认态下该闸内的船的付款方；空闸归值班公账。"""
        snap = self._snap()
        bid = snap.occ[chamber]
        if bid is None:
            return PUBLIC_ACCOUNT
        boat = self._boat(bid)
        if boat is None or not boat.get("payer"):
            return PUBLIC_ACCOUNT
        return boat["payer"]

    def _settle_drain(self, chamber: int, drain_op_id: int,
                      pre_water: int) -> Optional[dict]:
        """首次成功降水：把实际进入水池的回收量退给该闸当前周期的付款方。

        满池溢出部分不计；初始即为高位的闸其首次回收归公账。
        返回需要落库的退补流水（可能为 None）。
        """
        cfg = self.cfg_payload
        room = max(0, cfg["capacity"] - pre_water)
        recovered = min(cfg["recovers"][chamber], room)
        if recovered <= 0:
            return None
        opened = self.store.get_open(self.shift_id, chamber)
        if opened is None or opened["raise_op_id"] is None:
            payer = PUBLIC_ACCOUNT
            raise_op_id = None
        else:
            payer = opened["payer"]
            raise_op_id = opened["raise_op_id"]
            already = sum(-f["amount"] for f in
                          self.store.refunds_for_raise(raise_op_id))
            owed = max(0, cfg["costs"][chamber] - already)
            recovered = min(recovered, owed)
            if recovered <= 0:
                return None
        return {
            "shift_id": self.shift_id, "kind": DRAIN_REFUND,
            "amount": -recovered, "payer": payer, "chamber": chamber,
            "op_id": drain_op_id, "source_raise_op_id": raise_op_id,
        }

    def _refresh_op(self, op_id: int) -> None:
        fresh = self.store.get_operation(op_id)
        for k, op in enumerate(self.operations):
            if op["op_id"] == op_id:
                self.operations[k] = fresh

    def _refresh_boat(self, boat_id: int) -> None:
        fresh = self.store.get_boat(boat_id)
        for k, b in enumerate(self.boats):
            if b["id"] == boat_id:
                self.boats[k] = fresh

    # ------------------------------------------------------------------
    # 结算：查询
    # ------------------------------------------------------------------
    def list_flows(self, payer: Optional[str] = None,
                   unbilled: Optional[bool] = None,
                   shift_id: Optional[int] = None) -> list[dict]:
        with self.lock:
            if payer is not None and not payer.strip():
                raise Conflict("payer must not be empty")
            return self.store.list_flows(payer=payer, unbilled=unbilled,
                                         shift_id=shift_id)

    # ------------------------------------------------------------------
    # 结算：更正归属
    # ------------------------------------------------------------------
    def correct_raise(self, request_id: str, raise_op_id: int,
                      expected_payer: str, correct_payer: str) -> dict:
        with self.lock:
            spec = {"raise_op_id": raise_op_id,
                    "expected_payer": expected_payer,
                    "correct_payer": correct_payer}
            cached = self.store.get_request(request_id)
            if cached is not None:
                if cached["kind"] != "correction" \
                        or cached["params"] != _params(spec):
                    raise Conflict(
                        "request_id already used with different parameters")
                return cached["response"]
            op = self.store.get_operation(raise_op_id)
            if op is None:
                raise NotFound("raise operation not found")
            if op["type"] != RAISE:
                raise Conflict("operation is not a raise")
            if op["status"] != "success":
                raise Conflict("only successfully confirmed raises can be corrected")
            account = self.store.get_raise_account(raise_op_id)
            if account is None:
                raise Conflict(
                    "raise was not settled under accounting")
            if account["current_payer"] != expected_payer:
                raise Conflict(
                    f"expected payer does not match current payer "
                    f"'{account['current_payer']}'")
            if correct_payer == expected_payer:
                raise Conflict("correct payer must differ from current payer")

            cost = self._shift_cost(account["shift_id"], account["chamber"])
            refunded = sum(-f["amount"] for f in
                           self.store.refunds_for_raise(raise_op_id))
            transfer = max(0, cost - refunded)

            flows: list[dict] = []
            if transfer > 0:
                # 每条更正流水都指回原升水回执与闸室，可逐条追溯
                flows.append({
                    "shift_id": account["shift_id"],
                    "kind": CORRECTION_CREDIT, "amount": -transfer,
                    "payer": expected_payer, "chamber": account["chamber"],
                    "op_id": raise_op_id,
                    "source_raise_op_id": raise_op_id,
                    "counter_op_id": raise_op_id,
                    "correction_request_id": request_id,
                })
                flows.append({
                    "shift_id": account["shift_id"],
                    "kind": CORRECTION_CHARGE, "amount": transfer,
                    "payer": correct_payer, "chamber": account["chamber"],
                    "op_id": raise_op_id,
                    "source_raise_op_id": raise_op_id,
                    "counter_op_id": raise_op_id,
                    "correction_request_id": request_id,
                })
            response = {
                "request_id": request_id,
                "raise_op_id": raise_op_id,
                "shift_id": account["shift_id"],
                "chamber": account["chamber"],
                "previous_payer": expected_payer,
                "payer": correct_payer,
                "refunded": refunded,
                "cumulative_expense": cost,
                "transfer": transfer,
            }
            ids = self.store.apply_correction(
                raise_op_id=raise_op_id, shift_id=account["shift_id"],
                chamber=account["chamber"], expected_payer=expected_payer,
                correct_payer=correct_payer, transfer=transfer, flows=flows,
                request_id=request_id, params=_params(spec),
                response_template=response,
                open_update=self._is_current_open(account["shift_id"],
                                                  account["chamber"],
                                                  raise_op_id),
            )
            return {**response, "flow_ids": ids}

    def _shift_cost(self, shift_id: int, chamber: int) -> int:
        shift = self.store.get_shift(shift_id)
        if shift is None:
            raise NotFound("shift not found")
        return int(shift["payload"]["costs"][chamber])

    def _is_current_open(self, shift_id: int, chamber: int,
                         raise_op_id: int) -> bool:
        opened = self.store.get_open(shift_id, chamber)
        return bool(opened and opened["raise_op_id"] == raise_op_id
                    and self.shift_id == shift_id)

    # ------------------------------------------------------------------
    # 结算：账单
    # ------------------------------------------------------------------
    def create_bill(self, request_id: str, payer: str,
                    entry_ids: list[int]) -> dict:
        with self.lock:
            spec = {"payer": payer, "entry_ids": list(entry_ids)}
            cached = self.store.get_request(request_id)
            if cached is not None:
                if cached["kind"] != "bill" \
                        or cached["params"] != _params(spec):
                    raise Conflict(
                        "request_id already used with different parameters")
                return cached["response"]
            if not payer.strip():
                raise Conflict("payer must not be empty")
            if not entry_ids:
                raise Conflict("at least one entry is required")
            if len(set(entry_ids)) != len(entry_ids):
                raise Conflict("duplicate entry ids in bill request")
            flows = self.store.get_flows_by_ids(entry_ids)
            by_id = {f["flow_id"]: f for f in flows}
            for fid in entry_ids:
                f = by_id.get(fid)
                if f is None:
                    raise NotFound(f"flow {fid} not found")
                if f["payer"] != payer:
                    raise Conflict(
                        f"flow {fid} does not belong to payer '{payer}'")
                if f["bill_id"] is not None:
                    raise Conflict(f"flow {fid} is already settled in bill "
                                   f"{f['bill_id']}")
            net = sum(by_id[fid]["amount"] for fid in entry_ids)
            response_extra = {
                "request_id": request_id,
                "payer": payer,
                "net": net,
                "entry_ids": list(entry_ids),
            }
            bill_id = self.store.create_bill(
                shift_id=self.shift_id, payer=payer, net=net,
                flow_ids=list(entry_ids), request_id=request_id,
                params=_params(spec), response_extra=response_extra)
            return {**response_extra, "bill_id": bill_id,
                    "entries": self.store.get_bill(bill_id)["entries"]}

    def get_bill(self, bill_id: int) -> dict:
        with self.lock:
            bill = self.store.get_bill(bill_id)
            if bill is None:
                raise NotFound("bill not found")
            return bill

    def list_bills(self, payer: Optional[str] = None) -> list[dict]:
        with self.lock:
            return self.store.list_bills(payer=payer)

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
                "shift_id": self.shift_id,
                "accounting": {"enabled": self.accounting},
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
                "payer": b["payer"],
            })
        return out

    def get_operation_view(self, op_id: int) -> dict:
        with self.lock:
            op = self.store.get_operation(op_id)
            if op is None:
                raise NotFound("operation not found")
            return {**op, "locks": safety.op_locks(op)}
