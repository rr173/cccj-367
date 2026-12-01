"""盲演沙盘：考题冻结、独立沙盘开设与按剧本送达回执。

设计要点：

* **冻结**在正式班次 Service 的同一把全局锁内读取全部现场事实，因此考题
  快照中的配置、确认水位/水量、船位、两端队列、未决指令与值守分工必然
  属于同一个现场。
* 每个沙盘使用**独立的 SQLite 文件**并各跑一个完整的 :class:`Service`，
  正式班次的登记、接纳、安全下发、分闸值守与交接规则全部原样复用；
  沙盘库强制关闭点数核算，结算流水只可能产生在正式班次。
* 沙盘从第 0 拍开始，冻结时的未决指令带着原占闸与升水预留进入沙盘；
  新增申请、交接单与指令编号都只属于本沙盘。
* 回执由本模块的回执引擎按剧本在推进时代送（``system=True``），参演组
  没有手工回执入口，也读不到尚未送达的安排。
"""
from __future__ import annotations

import os
import threading
from typing import Optional

from .models import DRAIN, HIGH, RAISE
from .service import Conflict, Forbidden, NotFound, Service
from .storage import Store


# ---------------------------------------------------------------------------
# 剧本动作键：换水位按升降种类与闸号区分，移船按起止位置区分
# ---------------------------------------------------------------------------
def level_action_key(action: str, chamber: int) -> str:
    return f"level:{action}:{chamber}"


def move_action_key(src: int, dst: int) -> str:
    return f"move:{src}:{dst}"


def op_action_key(op: dict) -> str:
    if op["type"] in (RAISE, DRAIN):
        return level_action_key(op["type"], op["chamber"])
    return move_action_key(op["src"], op["dst"])


class SandboxError(Exception):
    """盲演管理类错误（409）。"""


class SandboxManager:
    """考题与沙盘的目录管理，以及沙盘运行时的惰性加载。"""

    def __init__(self, main_store: Store, sandbox_dir: str,
                 instructors: set[str]):
        self.store = main_store
        self.sandbox_dir = sandbox_dir
        self.instructors = set(instructors)
        os.makedirs(sandbox_dir, exist_ok=True)
        self._runtimes: dict[int, SandboxRuntime] = {}
        self._rlock = threading.RLock()

    # ------------------------------------------------------------------
    # 教练身份
    # ------------------------------------------------------------------
    def require_instructor(self, operator: Optional[str]) -> None:
        if not operator or not operator.strip():
            raise Forbidden(
                "instructor identity required (X-Operator header)")
        if operator.strip() not in self.instructors:
            raise Forbidden(f"'{operator.strip()}' is not a configured "
                            "instructor")

    # ------------------------------------------------------------------
    # 考题冻结
    # ------------------------------------------------------------------
    def freeze_exam(self, snapshot: dict, script: dict,
                    name: Optional[str]) -> dict:
        """校验剧本并把冻结现场与剧本存成考题。"""
        pending_ids = set(snapshot["pending_op_ids"])
        pending_rules = self._validate_pending_rules(script, pending_ids)
        dynamic_rules = self._validate_dynamic_rules(script)
        payload = {
            "snapshot": snapshot,
            "script": {
                "pending_receipts": pending_rules,
                "dynamic_receipts": dynamic_rules,
            },
        }
        exam_id = self.store.insert_exam(payload, name)
        return self.exam_view(self.store.get_exam(exam_id))

    @staticmethod
    def _validate_pending_rules(script: dict,
                                pending_ids: set[int]) -> list[dict]:
        rules = script.get("pending_receipts", [])
        seen: set[int] = set()
        out = []
        for r in rules:
            op_id = r.get("op_id")
            if not isinstance(op_id, int):
                raise SandboxError(
                    "pending receipt rule requires integer op_id")
            if op_id not in pending_ids:
                raise SandboxError(
                    f"pending receipt rule references op {op_id} which is "
                    "not a pending operation at freeze time")
            if op_id in seen:
                raise SandboxError(
                    f"duplicate receipt arrangement for pending op {op_id}")
            seen.add(op_id)
            tick = r.get("receipt_tick")
            result = r.get("result")
            if not isinstance(tick, int) or isinstance(tick, bool) \
                    or tick <= 0:
                raise SandboxError(
                    "receipt_tick must be a positive integer")
            if result not in ("success", "failure"):
                raise SandboxError(
                    "pending receipt result must be success or failure")
            out.append({"op_id": op_id, "receipt_tick": tick,
                        "result": result})
        return out

    @staticmethod
    def _validate_dynamic_rules(script: dict) -> list[dict]:
        rules = script.get("dynamic_receipts", [])
        seen: set[tuple] = set()
        out = []
        for r in rules:
            kind = r.get("kind")
            occurrence = r.get("occurrence")
            delay = r.get("delay")
            result = r.get("result")
            if not isinstance(occurrence, int) or isinstance(occurrence, bool) \
                    or occurrence <= 0:
                raise SandboxError(
                    "dynamic rule occurrence must be a positive integer")
            if not isinstance(delay, int) or isinstance(delay, bool) \
                    or delay <= 0:
                raise SandboxError(
                    "dynamic rule delay must be a positive integer")
            if result not in ("success", "failure"):
                raise SandboxError(
                    "dynamic rule result must be success or failure")
            if kind == "level":
                action = r.get("action")
                chamber = r.get("chamber")
                if action not in (RAISE, DRAIN):
                    raise SandboxError(
                        "level dynamic rule action must be raise or drain")
                if not isinstance(chamber, int) or isinstance(chamber, bool) \
                        or chamber < 0:
                    raise SandboxError(
                        "level dynamic rule requires non-negative chamber")
                key = level_action_key(action, chamber)
            elif kind == "move":
                src, dst = r.get("src"), r.get("dst")
                if not isinstance(src, int) or isinstance(src, bool) \
                        or not isinstance(dst, int) or isinstance(dst, bool) \
                        or src == dst:
                    raise SandboxError(
                        "move dynamic rule requires distinct integer src/dst")
                key = move_action_key(src, dst)
            else:
                raise SandboxError(
                    "dynamic rule kind must be 'level' or 'move'")
            sig = (key, occurrence)
            if sig in seen:
                raise SandboxError(
                    f"duplicate dynamic arrangement: {key} occurrence "
                    f"{occurrence}")
            seen.add(sig)
            norm = {"kind": kind, "occurrence": occurrence, "delay": delay,
                    "result": result}
            if kind == "level":
                norm["action"] = r["action"]
                norm["chamber"] = r["chamber"]
                norm["action_key"] = key
            else:
                norm["src"] = r["src"]
                norm["dst"] = r["dst"]
                norm["action_key"] = key
            out.append(norm)
        return out

    # ------------------------------------------------------------------
    # 考题 / 沙盘查询
    # ------------------------------------------------------------------
    def exam_view(self, row: dict) -> dict:
        snap = row["snapshot"]
        return {
            "exam_id": row["exam_id"],
            "name": row["name"],
            "created_at": row["created_at"],
            "source_shift_id": snap["shift_id"],
            "script": row["script"],
            "frozen": {
                "config": snap["config"],
                "confirmed": snap["confirmed"],
                "boats": snap["boats"],
                "pending_op_ids": snap["pending_op_ids"],
                "pending_operations": [
                    {k: v for k, v in op.items()
                     if k in ("op_id", "type", "chamber", "src", "dst",
                              "boat_id", "receipt_owner", "shift_id")}
                    for op in snap["operations"]
                    if op["status"] == "pending"],
                "duty": snap["duty"],
            },
        }

    def get_exam(self, exam_id: int) -> dict:
        row = self.store.get_exam(exam_id)
        if row is None:
            raise NotFound("exam not found")
        return self.exam_view(row)

    def list_exams(self) -> list[dict]:
        return [self.exam_view(r) for r in self.store.list_exams()]

    # ------------------------------------------------------------------
    # 开设沙盘
    # ------------------------------------------------------------------
    def open_sandbox(self, exam_id: int, operators: list[str],
                     name: Optional[str]) -> dict:
        exam = self.store.get_exam(exam_id)
        if exam is None:
            raise NotFound("exam not found")
        clean = [o.strip() for o in operators if o and o.strip()]
        if not clean:
            raise SandboxError(
                "at least one participating operator identity is required")
        if len(set(clean)) != len(clean):
            raise SandboxError("duplicate participating operators")
        snap = exam["snapshot"]
        if snap["duty"]["enabled"]:
            registered = set(snap["duty"]["operators"])
            unknown = [o for o in clean if o not in registered]
            if unknown:
                raise SandboxError(
                    "duty-enabled exam: participants must come from the "
                    f"frozen registered operators; unknown={unknown}")
        sandbox_id = self.store.insert_sandbox(
            exam_id, "", clean, name)
        db_path = os.path.join(
            self.sandbox_dir, f"sandbox_{sandbox_id}.db")
        self.store.conn.execute(
            "UPDATE sandboxes SET db_path=? WHERE sandbox_id=?",
            (db_path, sandbox_id))
        self.store.conn.commit()
        self._bootstrap_sandbox(db_path, exam, sandbox_id)
        return self.sandbox_view(self.store.get_sandbox(sandbox_id))

    def _bootstrap_sandbox(self, db_path: str, exam: dict,
                           sandbox_id: int) -> None:
        snap = exam["snapshot"]
        cfg = dict(snap["config"])
        # 沙盘不产生点数结算：核算只在正式班次发生
        cfg["accounting_enabled"] = False
        sb_store = Store(db_path)
        try:
            initial_high = [i for i, lvl in
                            enumerate(cfg["initial_levels"])
                            if lvl == HIGH]
            sid = sb_store.start_shift(cfg, initial_high)
            if snap["duty"]["enabled"]:
                sb_store.save_duty_setup(
                    sid, snap["duty"]["operators"],
                    [a["operator"] for a in
                     sorted(snap["duty"]["assignments"],
                            key=lambda a: a["chamber"])])
            for b in snap["boats"]:
                sb_store.insert_boat_with_id(
                    b["id"], b["name"], b["origin"], b["direction"],
                    b["rank"], b["admitted"], b["arrived"], b["location"],
                    b["payer"])
            for op in snap["operations"]:
                payload = {k: v for k, v in op.items()
                           if k in ("type", "chamber", "src", "dst",
                                    "boat_id")}
                sb_store.insert_operation_with_id(
                    op["op_id"], payload, sid,
                    op.get("receipt_owner"),
                    status=op["status"], result=op.get("result"))
            sb_store.init_sandbox_meta(exam["exam_id"], sandbox_id)
            # 冻结未决指令的回执排期：有安排按剧本，无安排下一拍成功
            arranged = {r["op_id"]: r
                        for r in exam["script"]["pending_receipts"]}
            for op_id in snap["pending_op_ids"]:
                rule = arranged.get(op_id)
                if rule is None:
                    sb_store.insert_sb_schedule(
                        op_id, issue_tick=0, due_tick=1, result="success")
                else:
                    sb_store.insert_sb_schedule(
                        op_id, issue_tick=0,
                        due_tick=rule["receipt_tick"],
                        result=rule["result"])
        finally:
            sb_store.close()

    def sandbox_view(self, row: dict) -> dict:
        rt = self._runtime(row["sandbox_id"])
        with rt.lock:
            return {
                "sandbox_id": row["sandbox_id"],
                "exam_id": row["exam_id"],
                "name": row["name"],
                "created_at": row["created_at"],
                "participants": row["operators"],
                "tick": rt.store.get_sb_tick(),
                "db_path": row["db_path"],
            }

    def list_sandboxes(self, exam_id: Optional[int] = None) -> list[dict]:
        return [self.sandbox_view(r)
                for r in self.store.list_sandboxes(exam_id)]

    def get_sandbox_row(self, sandbox_id: int) -> dict:
        row = self.store.get_sandbox(sandbox_id)
        if row is None:
            raise NotFound("sandbox not found")
        return row

    # ------------------------------------------------------------------
    # 运行时加载（惰性；重启后从沙盘库重建）
    # ------------------------------------------------------------------
    def _runtime(self, sandbox_id: int) -> "SandboxRuntime":
        with self._rlock:
            rt = self._runtimes.get(sandbox_id)
            if rt is None:
                row = self.get_sandbox_row(sandbox_id)
                rt = SandboxRuntime(row, self)
                self._runtimes[sandbox_id] = rt
            return rt

    def runtime_for(self, sandbox_id: int,
                    operator: Optional[str]) -> "SandboxRuntime":
        """参演身份核对后返回沙盘运行时。"""
        row = self.get_sandbox_row(sandbox_id)
        if not operator or not operator.strip():
            raise Forbidden(
                "participant identity required (X-Operator header)")
        who = operator.strip()
        if who not in row["operators"]:
            raise Forbidden(
                f"'{who}' is not allowed to enter sandbox {sandbox_id}")
        return self._runtime(sandbox_id)

    def close(self) -> None:
        for rt in list(self._runtimes.values()):
            rt.store.close()
        self._runtimes.clear()


class SandboxRuntime:
    """单个沙盘的 Service、剧本与拍次引擎。"""

    def __init__(self, row: dict, manager: SandboxManager):
        self.row = row
        self.manager = manager
        self.store = Store(row["db_path"])
        self.service = Service(self.store)
        self.lock = self.service.lock
        exam = manager.store.get_exam(row["exam_id"])
        self.dynamic_rules = exam["script"]["dynamic_receipts"]
        # 动作键 -> 按第几次实际下发组织的规则
        self._dynamic_by_key: dict[str, dict[int, dict]] = {}
        for rule in self.dynamic_rules:
            self._dynamic_by_key.setdefault(
                rule["action_key"], {})[rule["occurrence"]] = rule

    # ------------------------------------------------------------------
    def _require_participant(self, operator: Optional[str]) -> str:
        if not operator or not operator.strip():
            raise Forbidden(
                "participant identity required (X-Operator header)")
        who = operator.strip()
        if who not in self.row["operators"]:
            raise Forbidden(
                f"'{who}' is not allowed to enter this sandbox")
        return who

    # ------------------------------------------------------------------
    # 指令下发包装：计次并登记回执排期（同一把锁内，与推进严格串行）
    # ------------------------------------------------------------------
    def _schedule_new_operation(self, op: dict) -> None:
        """新指令成功生成后推进对应动作计次并安排回执。

        只有真正生成新指令（而非申请/重发取回旧指令）才推进计次；
        各沙盘的计次独立保存在各自沙盘库中。
        """
        key = op_action_key(op)
        n = self.store.inc_sb_counter(key)
        self.store.conn.commit()
        rule = self._dynamic_by_key.get(key, {}).get(n)
        issue_tick = self.store.get_sb_tick()
        if rule is None:
            # 没有安排的指令：下一拍收到成功回执
            self.store.insert_sb_schedule(
                op["op_id"], issue_tick, issue_tick + 1, "success")
        else:
            self.store.insert_sb_schedule(
                op["op_id"], issue_tick, issue_tick + rule["delay"],
                rule["result"])

    def issue_level(self, chamber: int, action: str,
                    operator: Optional[str]) -> dict:
        who = self._require_participant(operator)
        with self.lock:
            op = self.service.issue_level(chamber, action)
            self._schedule_new_operation(op)
            return op

    def issue_move(self, src: int, dst: int, boat_id: int,
                   operator: Optional[str]) -> dict:
        self._require_participant(operator)
        with self.lock:
            op = self.service.issue_move(src, dst, boat_id)
            self._schedule_new_operation(op)
            return op

    def issue_duty_request(self, req_id: int,
                           operator: Optional[str]) -> dict:
        who = self._require_participant(operator)
        with self.lock:
            result = self.service.issue_duty_request(req_id, who)
            # 仅在真正生成新指令时计次；重发取回原指令（already_issued）不计
            if result.get("effect") == "issued":
                self._schedule_new_operation(result["operation"])
            return result

    # ------------------------------------------------------------------
    # 值守流程：身份沿用演练环境的 X-Operator，规则全部复用 Service
    # ------------------------------------------------------------------
    def duty_status(self, operator: Optional[str]) -> dict:
        who = self._require_participant(operator)
        with self.lock:
            return self.service.duty_status(who)

    def create_duty_request(self, spec: dict,
                            operator: Optional[str]) -> dict:
        who = self._require_participant(operator)
        with self.lock:
            return self.service.create_duty_request(spec, who)

    def sign_duty_request(self, req_id: int,
                          operator: Optional[str]) -> dict:
        who = self._require_participant(operator)
        with self.lock:
            return self.service.sign_duty_request(req_id, who)

    def get_duty_request(self, req_id: int,
                         operator: Optional[str]) -> dict:
        who = self._require_participant(operator)
        with self.lock:
            return self.service.get_duty_request_view(req_id, who)

    def list_duty_requests(self, operator: Optional[str]) -> list[dict]:
        who = self._require_participant(operator)
        with self.lock:
            return self.service.list_duty_requests(who)

    def list_handovers(self, operator: Optional[str]) -> dict:
        who = self._require_participant(operator)
        with self.lock:
            return self.service.list_my_handovers(who)

    def create_handover(self, to_operator: str, chambers: list[int],
                        transfer_op_ids: list[int],
                        operator: Optional[str]) -> dict:
        who = self._require_participant(operator)
        with self.lock:
            return self.service.create_handover(
                to_operator, chambers, transfer_op_ids, who)

    def get_handover(self, handover_id: int,
                     operator: Optional[str]) -> dict:
        who = self._require_participant(operator)
        with self.lock:
            return self.service.get_handover_view(handover_id, who)

    def accept_handover(self, handover_id: int,
                        operator: Optional[str]) -> dict:
        who = self._require_participant(operator)
        with self.lock:
            return self.service.accept_handover(handover_id, who)

    # ------------------------------------------------------------------
    # 登记 / 接纳 / 查询（参演身份核对后复用正式班次规则）
    # ------------------------------------------------------------------
    def register(self, endpoint: str, name: Optional[str],
                 payer: Optional[str], operator: Optional[str]) -> dict:
        self._require_participant(operator)
        with self.lock:
            return self.service.register(endpoint, name, payer)

    def admit(self, boat_id: int, operator: Optional[str]) -> dict:
        self._require_participant(operator)
        with self.lock:
            return self.service.admit(boat_id)

    def status(self, operator: Optional[str]) -> dict:
        self._require_participant(operator)
        with self.lock:
            view = self.service.status()
            view["sandbox_id"] = self.row["sandbox_id"]
            view["tick"] = self.store.get_sb_tick()
            return view

    def get_operation(self, op_id: int,
                      operator: Optional[str]) -> dict:
        self._require_participant(operator)
        with self.lock:
            return self.service.get_operation_view(op_id)

    # ------------------------------------------------------------------
    # 回执查询：只暴露已经送达的回执，未送达安排参演组不可见
    # ------------------------------------------------------------------
    def list_receipts(self, operator: Optional[str]) -> list[dict]:
        self._require_participant(operator)
        with self.lock:
            return self.store.list_sb_receipts()

    def full_schedule(self) -> list[dict]:
        """教练视角：全部排期（含未送达）。"""
        with self.lock:
            return self.store.list_sb_schedule()

    # ------------------------------------------------------------------
    # 推进一拍
    # ------------------------------------------------------------------
    def advance(self, request_id: str,
                operator: Optional[str]) -> dict:
        """推进一拍并送达本拍应到的回执（教练接口）。

        同沙盘同 ``request_id`` 重送返回原推进结果（幂等）。推进与派发在
        同一把锁内串行：派发拍次按其在锁内生效的位置计算，查询只能看到
        推进前或整拍完成后的现场。
        """
        self.manager.require_instructor(operator)
        return self._advance(request_id)

    def _advance(self, request_id: str) -> dict:
        import json
        with self.lock:
            cached = self.store.get_advance_token(request_id)
            if cached is not None and cached.get("status") == "complete":
                return cached
            from_tick = self.store.get_sb_tick()
            to_tick = from_tick + 1
            due = self.store.due_sb_schedule(to_tick)
            delivered = []
            # 先登记“推进中”令牌：重启后可凭它补完未送达的本拍回执，
            # 已送达回执因 Service 的幂等不会再次生效。
            pending_response = {
                "request_id": request_id,
                "sandbox_id": self.row["sandbox_id"],
                "from_tick": from_tick,
                "tick": to_tick,
                "receipts": delivered,
                "status": "in_progress",
            }
            self.store.record_advance_token(request_id, pending_response)
            for item in due:
                op_id = item["op_id"]
                try:
                    res = self.service.receipt(
                        op_id, item["result"], system=True)
                    effect = res.get("effect", "applied")
                    detail = res
                except Conflict as exc:
                    # 规则冲突（理论上不会发生）：记录但不改变指令，
                    # 仍标记为已送达，保证重启后不重复尝试
                    effect = "rejected"
                    detail = {"error": str(exc)}
                self.store.mark_sb_delivered(op_id)
                rid = self.store.insert_sb_receipt(
                    op_id, to_tick, item["result"], effect, detail)
                self.store.conn.commit()
                delivered.append({
                    "receipt_id": rid, "op_id": op_id,
                    "tick": to_tick, "result": item["result"],
                    "effect": effect,
                })
            self.store.set_sb_tick(to_tick)
            response = {
                "request_id": request_id,
                "sandbox_id": self.row["sandbox_id"],
                "from_tick": from_tick,
                "tick": to_tick,
                "receipts": delivered,
                "status": "complete",
            }
            # 同号覆盖为最终结果；重送始终取回这份完整响应
            self.store.conn.execute(
                "INSERT OR REPLACE INTO sb_advance_tokens(request_id, "
                "response) VALUES (?, ?)",
                (request_id, json.dumps(response)))
            self.store.conn.commit()
            return response

    def recover_pending_advances(self) -> None:
        """重启恢复：补完任何停在 in_progress 的推进。"""
        import json
        rows = self.store.conn.execute(
            "SELECT request_id, response FROM sb_advance_tokens").fetchall()
        for r in rows:
            resp = json.loads(r["response"])
            if resp.get("status") == "in_progress":
                self._advance(resp["request_id"])
