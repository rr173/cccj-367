"""SQLite 持久化。所有写操作在主服务的全局顺序锁内调用。

重启后用自增 op_id / boat_id / flow_id / bill_id 继续编号：核算班次的
指令编号与流水编号跨班次、跨重启都不复用。已确认回执、更正请求与账单
请求均落盘，重复请求可安全重试。
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator, Optional

from .models import DOWN


SCHEMA = """
CREATE TABLE IF NOT EXISTS config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS boats (
    boat_id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT,
    origin TEXT NOT NULL,
    direction TEXT NOT NULL,
    end_rank INTEGER NOT NULL,
    admitted INTEGER NOT NULL,
    arrived INTEGER NOT NULL,
    location TEXT,
    payer TEXT
);
CREATE TABLE IF NOT EXISTS operations (
    op_id INTEGER PRIMARY KEY AUTOINCREMENT,
    payload TEXT NOT NULL,
    status TEXT NOT NULL,
    result TEXT
);
CREATE TABLE IF NOT EXISTS shifts (
    shift_id INTEGER PRIMARY KEY AUTOINCREMENT,
    payload TEXT NOT NULL,
    status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS flows (
    flow_id INTEGER PRIMARY KEY AUTOINCREMENT,
    shift_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    amount INTEGER NOT NULL,
    payer TEXT NOT NULL,
    chamber INTEGER NOT NULL,
    op_id INTEGER,
    source_raise_op_id INTEGER,
    counter_op_id INTEGER,
    correction_request_id TEXT,
    created_tick INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS chamber_open (
    shift_id INTEGER NOT NULL,
    chamber INTEGER NOT NULL,
    raise_op_id INTEGER,
    payer TEXT NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (shift_id, chamber)
);
CREATE TABLE IF NOT EXISTS raise_accounts (
    raise_op_id INTEGER PRIMARY KEY,
    shift_id INTEGER NOT NULL,
    chamber INTEGER NOT NULL,
    original_payer TEXT NOT NULL,
    current_payer TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bills (
    bill_id INTEGER PRIMARY KEY AUTOINCREMENT,
    shift_id INTEGER,
    payer TEXT NOT NULL,
    net INTEGER NOT NULL,
    created_tick INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS bill_entries (
    bill_id INTEGER NOT NULL,
    flow_id INTEGER NOT NULL,
    PRIMARY KEY (bill_id, flow_id),
    UNIQUE (flow_id)
);
CREATE TABLE IF NOT EXISTS settlement_requests (
    request_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    shift_id INTEGER,
    params TEXT NOT NULL,
    response TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS duty_assignments (
    shift_id INTEGER NOT NULL,
    chamber INTEGER NOT NULL,
    operator TEXT NOT NULL,
    PRIMARY KEY (shift_id, chamber)
);
CREATE TABLE IF NOT EXISTS duty_operators (
    shift_id INTEGER NOT NULL,
    operator TEXT NOT NULL,
    PRIMARY KEY (shift_id, operator)
);
CREATE TABLE IF NOT EXISTS op_requests (
    req_id INTEGER PRIMARY KEY AUTOINCREMENT,
    shift_id INTEGER NOT NULL,
    payload TEXT NOT NULL,
    affected_chambers TEXT NOT NULL,
    status TEXT NOT NULL,
    created_by TEXT NOT NULL,
    issued_op_id INTEGER,
    issued_by TEXT
);
CREATE TABLE IF NOT EXISTS op_signatures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    req_id INTEGER NOT NULL,
    shift_id INTEGER NOT NULL,
    chamber INTEGER NOT NULL,
    operator TEXT NOT NULL,
    signed_rowid INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS handovers (
    handover_id INTEGER PRIMARY KEY AUTOINCREMENT,
    shift_id INTEGER NOT NULL,
    from_operator TEXT NOT NULL,
    to_operator TEXT NOT NULL,
    status TEXT NOT NULL,
    snapshot TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS exams (
    exam_id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sandboxes (
    sandbox_id INTEGER PRIMARY KEY AUTOINCREMENT,
    exam_id INTEGER NOT NULL,
    name TEXT,
    db_path TEXT NOT NULL,
    operators TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

# 沙盘专用附加表（只建在沙盘库中）：拍次、回执排期、计次与推进幂等令牌。
SANDBOX_META_SCHEMA = """
CREATE TABLE IF NOT EXISTS sb_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sb_schedule (
    op_id INTEGER PRIMARY KEY,
    issue_tick INTEGER NOT NULL,
    due_tick INTEGER NOT NULL,
    result TEXT NOT NULL,
    delivered INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sb_receipts (
    receipt_id INTEGER PRIMARY KEY AUTOINCREMENT,
    op_id INTEGER NOT NULL,
    tick INTEGER NOT NULL,
    result TEXT NOT NULL,
    effect TEXT NOT NULL,
    detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sb_advance_tokens (
    request_id TEXT PRIMARY KEY,
    response TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sb_counters (
    counter_key TEXT PRIMARY KEY,
    n INTEGER NOT NULL
);
"""


class Store:
    def __init__(self, path: str):
        self.path = path
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()
        self._tick = self._max_tick()

    def _migrate(self) -> None:
        """兼容旧库：补齐新列，历史行保持原样（历史回执无需补记）。"""
        cols = {r["name"] for r in
                self.conn.execute("PRAGMA table_info(operations)").fetchall()}
        if "shift_id" not in cols:
            self.conn.execute("ALTER TABLE operations ADD COLUMN shift_id INTEGER")
        if "receipt_owner" not in cols:
            # 启用分闸值守的班次，每条已下发指令的唯一回执负责人
            self.conn.execute(
                "ALTER TABLE operations ADD COLUMN receipt_owner TEXT")
        cols = {r["name"] for r in
                self.conn.execute("PRAGMA table_info(boats)").fetchall()}
        if "payer" not in cols:
            self.conn.execute("ALTER TABLE boats ADD COLUMN payer TEXT")

    def _max_tick(self) -> int:
        row = self.conn.execute(
            "SELECT MAX(t) AS m FROM ("
            " SELECT MAX(created_tick) AS t FROM flows"
            " UNION ALL SELECT MAX(created_tick) AS t FROM bills)"
        ).fetchone()
        return int(row["m"] or 0)

    def next_tick(self) -> int:
        self._tick += 1
        return self._tick

    def close(self) -> None:
        self.conn.commit()
        self.conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """把多条结算写入合并为一个原子提交。"""
        try:
            yield self.conn
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise

    # ---------------- 配置 ----------------
    def save_config(self, payload: dict) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO config(id, payload) VALUES (1, ?)",
            (json.dumps(payload),),
        )
        self.conn.commit()

    def load_config(self) -> Optional[dict]:
        row = self.conn.execute("SELECT payload FROM config WHERE id=1").fetchone()
        return json.loads(row["payload"]) if row else None

    # ---------------- 班次 ----------------
    def active_shift_id(self) -> Optional[int]:
        row = self.conn.execute(
            "SELECT shift_id FROM shifts WHERE status='active' "
            "ORDER BY shift_id DESC LIMIT 1"
        ).fetchone()
        return int(row["shift_id"]) if row else None

    def get_shift(self, shift_id: int) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM shifts WHERE shift_id=?", (shift_id,)
        ).fetchone()
        if row is None:
            return None
        return {"shift_id": row["shift_id"], "status": row["status"],
                "payload": json.loads(row["payload"])}

    def ensure_legacy_shift(self) -> Optional[int]:
        """旧库没有 shifts 行：把当前配置登记为一个未启用核算的班次。"""
        sid = self.active_shift_id()
        if sid is not None:
            return sid
        cfg = self.load_config()
        if cfg is None:
            return None
        with self.tx() as conn:
            cur = conn.execute(
                "INSERT INTO shifts(payload, status) VALUES (?, 'active')",
                (json.dumps(cfg),),
            )
            sid = int(cur.lastrowid)
            conn.execute(
                "UPDATE operations SET shift_id=? WHERE shift_id IS NULL", (sid,)
            )
        return sid

    def start_shift(self, payload: dict,
                    initial_high_chambers: list[int]) -> int:
        """结束当前班次，建立新班次；历史流水与账单保留。"""
        payload = dict(payload)
        with self.tx() as conn:
            row = conn.execute(
                "SELECT shift_id FROM shifts WHERE status='active' "
                "ORDER BY shift_id DESC LIMIT 1"
            ).fetchone()
            if row is not None:
                old = int(row["shift_id"])
                conn.execute("UPDATE shifts SET status='closed' WHERE shift_id=?",
                             (old,))
                # 未发生的降水回收随旧班次结束
                conn.execute("DELETE FROM chamber_open WHERE shift_id=?", (old,))
            cur = conn.execute(
                "INSERT INTO shifts(payload, status) VALUES (?, 'active')",
                (json.dumps(payload),),
            )
            sid = int(cur.lastrowid)
            conn.execute("DELETE FROM config")
            conn.execute("DELETE FROM boats")
            conn.execute(
                "DELETE FROM sqlite_sequence WHERE name='boats'")
            conn.execute(
                "INSERT INTO config(id, payload) VALUES (1, ?)",
                (json.dumps(payload),),
            )
            for i in initial_high_chambers:
                conn.execute(
                    "INSERT OR REPLACE INTO chamber_open"
                    "(shift_id, chamber, raise_op_id, payer, source) "
                    "VALUES (?, ?, NULL, 'public', 'initial')",
                    (sid, i),
                )
        return sid

    def reset_shift(self) -> None:
        """结束当前班次：清空在途可用数据，但保留历史流水与账单。"""
        with self.tx() as conn:
            row = conn.execute(
                "SELECT shift_id FROM shifts WHERE status='active' "
                "ORDER BY shift_id DESC LIMIT 1"
            ).fetchone()
            if row is not None:
                old = int(row["shift_id"])
                conn.execute("UPDATE shifts SET status='reset' WHERE shift_id=?",
                             (old,))
                conn.execute("DELETE FROM chamber_open WHERE shift_id=?", (old,))
                conn.execute(
                    "UPDATE operations SET status='abandoned', result='abandoned' "
                    "WHERE shift_id=? AND status='pending'", (old,))
            conn.execute("DELETE FROM config")
            conn.execute("DELETE FROM boats")
            conn.execute("DELETE FROM sqlite_sequence WHERE name='boats'")

    def reset(self) -> None:
        """兼容旧调用：等同于结束当前班次。"""
        self.reset_shift()

    # ---------------- 船 ----------------
    def insert_boat(self, name: Optional[str], origin: str, direction: str,
                    end_rank: int, payer: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO boats(name, origin, direction, end_rank, admitted, "
            "arrived, location, payer) VALUES (?, ?, ?, ?, 0, 0, ?, ?)",
            (name, origin, direction, end_rank, json.dumps(None), payer),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    @staticmethod
    def _boat_row(r: sqlite3.Row) -> dict:
        raw_loc = r["location"]
        return {
            "id": r["boat_id"],
            "name": r["name"],
            "origin": r["origin"],
            "direction": r["direction"],
            "rank": r["end_rank"],
            "admitted": bool(r["admitted"]),
            "arrived": bool(r["arrived"]),
            "location": json.loads(raw_loc) if raw_loc is not None else None,
            "payer": r["payer"],
        }

    def list_boats(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM boats ORDER BY boat_id"
        ).fetchall()
        return [self._boat_row(r) for r in rows]

    def get_boat(self, boat_id: int) -> Optional[dict]:
        r = self.conn.execute(
            "SELECT * FROM boats WHERE boat_id=?", (boat_id,)
        ).fetchone()
        return self._boat_row(r) if r is not None else None

    def mark_admitted(self, boat_id: int) -> None:
        b = self.get_boat(boat_id)
        assert b is not None
        cfg = self.load_config()
        loc = -1 if b["direction"] == DOWN else cfg["chamber_count"]
        self.conn.execute(
            "UPDATE boats SET admitted=1, location=? WHERE boat_id=?",
            (json.dumps(loc), boat_id),
        )
        self.conn.commit()

    def update_boat_location(self, boat_id: int,
                             location: Optional[int]) -> None:
        self.conn.execute(
            "UPDATE boats SET location=? WHERE boat_id=?",
            (json.dumps(location), boat_id),
        )

    def mark_arrived(self, boat_id: int) -> None:
        self.conn.execute(
            "UPDATE boats SET arrived=1, location=NULL WHERE boat_id=?",
            (boat_id,),
        )

    # ---------------- 操作 ----------------
    def insert_operation(self, payload: dict, shift_id: Optional[int],
                         receipt_owner: Optional[str] = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO operations(payload, status, result, shift_id, "
            "receipt_owner) VALUES (?, 'pending', NULL, ?, ?)",
            (json.dumps(payload), shift_id, receipt_owner),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    @staticmethod
    def _op_row(r: sqlite3.Row) -> dict:
        keys = r.keys()
        return {"op_id": r["op_id"], **json.loads(r["payload"]),
                "status": r["status"], "result": r["result"],
                "shift_id": r["shift_id"],
                "receipt_owner": r["receipt_owner"]
                if "receipt_owner" in keys else None}

    def list_operations(self, shift_id: Optional[int] = None) -> list[dict]:
        if shift_id is None:
            rows = self.conn.execute(
                "SELECT * FROM operations ORDER BY op_id").fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM operations WHERE shift_id=? ORDER BY op_id",
                (shift_id,)).fetchall()
        return [self._op_row(r) for r in rows]

    def get_operation(self, op_id: int) -> Optional[dict]:
        r = self.conn.execute(
            "SELECT * FROM operations WHERE op_id=?", (op_id,)
        ).fetchone()
        return self._op_row(r) if r is not None else None

    def set_operation_result(self, op_id: int, result: str) -> None:
        self.conn.execute(
            "UPDATE operations SET status=?, result=? WHERE op_id=?",
            (result, result, op_id),
        )
        self.conn.commit()

    def apply_success_receipt(self, op_id: int, *,
                              boat_change: Optional[dict] = None,
                              flow: Optional[dict] = None,
                              raise_account: Optional[dict] = None,
                              open_upsert: Optional[dict] = None,
                              open_delete: Optional[tuple[int, int]] = None,
                              ) -> Optional[int]:
        """回执生效与结算记账在同一事务中提交。"""
        flow_id = None
        with self.tx() as conn:
            if flow is not None:
                cur = conn.execute(
                    "INSERT INTO flows(shift_id, kind, amount, payer, chamber, "
                    "op_id, source_raise_op_id, counter_op_id, "
                    "correction_request_id, created_tick) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (flow["shift_id"], flow["kind"], flow["amount"],
                     flow["payer"], flow["chamber"], flow.get("op_id"),
                     flow.get("source_raise_op_id"),
                     flow.get("counter_op_id"),
                     flow.get("correction_request_id"),
                     self.next_tick()),
                )
                flow_id = int(cur.lastrowid)
            if raise_account is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO raise_accounts"
                    "(raise_op_id, shift_id, chamber, original_payer, "
                    "current_payer) VALUES (?, ?, ?, ?, ?)",
                    (raise_account["raise_op_id"], raise_account["shift_id"],
                     raise_account["chamber"], raise_account["original_payer"],
                     raise_account["current_payer"]),
                )
            if open_upsert is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO chamber_open"
                    "(shift_id, chamber, raise_op_id, payer, source) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (open_upsert["shift_id"], open_upsert["chamber"],
                     open_upsert.get("raise_op_id"), open_upsert["payer"],
                     open_upsert.get("source", "raise")),
                )
            if open_delete is not None:
                conn.execute(
                    "DELETE FROM chamber_open WHERE shift_id=? AND chamber=?",
                    open_delete,
                )
            if boat_change is not None:
                if boat_change.get("arrived"):
                    conn.execute(
                        "UPDATE boats SET arrived=1, location=NULL WHERE boat_id=?",
                        (boat_change["boat_id"],))
                else:
                    conn.execute(
                        "UPDATE boats SET location=? WHERE boat_id=?",
                        (json.dumps(boat_change["location"]),
                         boat_change["boat_id"]))
            conn.execute(
                "UPDATE operations SET status='success', result='success' "
                "WHERE op_id=?", (op_id,))
        return flow_id

    # ---------------- 结算：流水 ----------------
    @staticmethod
    def _flow_row(r: sqlite3.Row) -> dict:
        return {
            "flow_id": r["flow_id"],
            "shift_id": r["shift_id"],
            "kind": r["kind"],
            "amount": r["amount"],
            "payer": r["payer"],
            "chamber": r["chamber"],
            "op_id": r["op_id"],
            "source_raise_op_id": r["source_raise_op_id"],
            "counter_op_id": r["counter_op_id"],
            "correction_request_id": r["correction_request_id"],
            "created_tick": r["created_tick"],
            "bill_id": r["bill_id"] if "bill_id" in r.keys() else None,
        }

    def insert_flow(self, conn: sqlite3.Connection, flow: dict) -> int:
        cur = conn.execute(
            "INSERT INTO flows(shift_id, kind, amount, payer, chamber, op_id, "
            "source_raise_op_id, counter_op_id, correction_request_id, "
            "created_tick) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (flow["shift_id"], flow["kind"], flow["amount"], flow["payer"],
             flow["chamber"], flow.get("op_id"),
             flow.get("source_raise_op_id"), flow.get("counter_op_id"),
             flow.get("correction_request_id"), self.next_tick()),
        )
        return int(cur.lastrowid)

    def list_flows(self, payer: Optional[str] = None,
                   unbilled: Optional[bool] = None,
                   shift_id: Optional[int] = None) -> list[dict]:
        sql = ("SELECT f.*, be.bill_id AS bill_id FROM flows f "
               "LEFT JOIN bill_entries be ON be.flow_id = f.flow_id")
        where, args = [], []
        if payer is not None:
            where.append("f.payer=?")
            args.append(payer)
        if shift_id is not None:
            where.append("f.shift_id=?")
            args.append(shift_id)
        if unbilled is True:
            where.append("be.bill_id IS NULL")
        elif unbilled is False:
            where.append("be.bill_id IS NOT NULL")
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY f.flow_id"
        rows = self.conn.execute(sql, args).fetchall()
        return [self._flow_row(r) for r in rows]

    def get_flows_by_ids(self, flow_ids: list[int]) -> list[dict]:
        if not flow_ids:
            return []
        marks = ",".join("?" for _ in flow_ids)
        rows = self.conn.execute(
            "SELECT f.*, be.bill_id AS bill_id FROM flows f "
            "LEFT JOIN bill_entries be ON be.flow_id = f.flow_id "
            f"WHERE f.flow_id IN ({marks}) ORDER BY f.flow_id",
            flow_ids,
        ).fetchall()
        return [self._flow_row(r) for r in rows]

    def flows_for_raise(self, raise_op_id: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT f.*, be.bill_id AS bill_id FROM flows f "
            "LEFT JOIN bill_entries be ON be.flow_id = f.flow_id "
            "WHERE f.source_raise_op_id=? ORDER BY f.flow_id",
            (raise_op_id,),
        ).fetchall()
        return [self._flow_row(r) for r in rows]

    def refunds_for_raise(self, raise_op_id: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT f.*, be.bill_id AS bill_id FROM flows f "
            "LEFT JOIN bill_entries be ON be.flow_id = f.flow_id "
            "WHERE f.source_raise_op_id=? AND f.kind='drain_refund' "
            "ORDER BY f.flow_id",
            (raise_op_id,),
        ).fetchall()
        return [self._flow_row(r) for r in rows]

    # ---------------- 结算：闸室当前周期 ----------------
    def get_open(self, shift_id: int, chamber: int) -> Optional[dict]:
        r = self.conn.execute(
            "SELECT * FROM chamber_open WHERE shift_id=? AND chamber=?",
            (shift_id, chamber)).fetchone()
        if r is None:
            return None
        return {"shift_id": r["shift_id"], "chamber": r["chamber"],
                "raise_op_id": r["raise_op_id"], "payer": r["payer"],
                "source": r["source"]}

    def get_raise_account(self, raise_op_id: int) -> Optional[dict]:
        r = self.conn.execute(
            "SELECT * FROM raise_accounts WHERE raise_op_id=?",
            (raise_op_id,)).fetchone()
        if r is None:
            return None
        return dict(r)

    def apply_correction(self, *, raise_op_id: int, shift_id: int,
                         chamber: int, expected_payer: str,
                         correct_payer: str, transfer: int,
                         flows: list[dict], request_id: str,
                         params: str, response_template: dict,
                         open_update: bool) -> list[int]:
        """更正：冲回旧方、补记新方、更新当前归属、登记请求，原子提交。"""
        ids: list[int] = []
        with self.tx() as conn:
            for f in flows:
                ids.append(self.insert_flow(conn, f))
            conn.execute(
                "UPDATE raise_accounts SET current_payer=? WHERE raise_op_id=?",
                (correct_payer, raise_op_id))
            if open_update:
                conn.execute(
                    "UPDATE chamber_open SET payer=? "
                    "WHERE shift_id=? AND chamber=? AND raise_op_id=?",
                    (correct_payer, shift_id, chamber, raise_op_id))
            conn.execute(
                "INSERT INTO settlement_requests"
                "(request_id, kind, shift_id, params, response) "
                "VALUES (?, 'correction', ?, ?, ?)",
                (request_id, shift_id, params,
                 json.dumps({**response_template, "flow_ids": ids})))
        return ids

    # ---------------- 结算：账单与请求 ----------------
    def get_request(self, request_id: str) -> Optional[dict]:
        r = self.conn.execute(
            "SELECT * FROM settlement_requests WHERE request_id=?",
            (request_id,)).fetchone()
        if r is None:
            return None
        return {"request_id": r["request_id"], "kind": r["kind"],
                "shift_id": r["shift_id"], "params": r["params"],
                "response": json.loads(r["response"])}

    def create_bill(self, *, shift_id: Optional[int], payer: str,
                    net: int, flow_ids: list[int], request_id: str,
                    params: str, response_extra: dict) -> int:
        with self.tx() as conn:
            cur = conn.execute(
                "INSERT INTO bills(shift_id, payer, net, created_tick) "
                "VALUES (?, ?, ?, ?)",
                (shift_id, payer, net, self.next_tick()))
            bill_id = int(cur.lastrowid)
            for fid in flow_ids:
                conn.execute(
                    "INSERT INTO bill_entries(bill_id, flow_id) VALUES (?, ?)",
                    (bill_id, fid))
            response_extra = {**response_extra, "bill_id": bill_id,
                              "entries": [self._flow_row(f) for f in conn.execute(
                                  "SELECT f.*, be.bill_id AS bill_id FROM "
                                  "bill_entries be JOIN flows f ON "
                                  "f.flow_id = be.flow_id WHERE be.bill_id=? "
                                  "ORDER BY f.flow_id", (bill_id,)).fetchall()]}
            conn.execute(
                "INSERT INTO settlement_requests"
                "(request_id, kind, shift_id, params, response) "
                "VALUES (?, 'bill', ?, ?, ?)",
                (request_id, shift_id, params, json.dumps(response_extra)))
        return bill_id
        return bill_id

    def get_bill(self, bill_id: int) -> Optional[dict]:
        r = self.conn.execute(
            "SELECT * FROM bills WHERE bill_id=?", (bill_id,)).fetchone()
        if r is None:
            return None
        flows = self.conn.execute(
            "SELECT f.*, be.bill_id AS bill_id FROM bill_entries be "
            "JOIN flows f ON f.flow_id = be.flow_id "
            "WHERE be.bill_id=? ORDER BY f.flow_id", (bill_id,)
        ).fetchall()
        return {
            "bill_id": r["bill_id"],
            "shift_id": r["shift_id"],
            "payer": r["payer"],
            "net": r["net"],
            "created_tick": r["created_tick"],
            "entries": [self._flow_row(f) for f in flows],
        }

    def list_bills(self, payer: Optional[str] = None) -> list[dict]:
        if payer is None:
            rows = self.conn.execute(
                "SELECT bill_id FROM bills ORDER BY bill_id").fetchall()
        else:
            rows = self.conn.execute(
                "SELECT bill_id FROM bills WHERE payer=? ORDER BY bill_id",
                (payer,)).fetchall()
        return [self.get_bill(r["bill_id"]) for r in rows]

    # ------------------------------------------------------------------
    # 分闸值守
    # ------------------------------------------------------------------
    def save_duty_setup(self, shift_id: int, operators: list[str],
                        chamber_operators: list[str]) -> None:
        """开班登记值守员并给每闸指定一人（与班次建立同事务语义）。"""
        with self.tx() as conn:
            conn.execute("DELETE FROM duty_operators WHERE shift_id=?",
                         (shift_id,))
            conn.execute("DELETE FROM duty_assignments WHERE shift_id=?",
                         (shift_id,))
            for op in operators:
                conn.execute(
                    "INSERT INTO duty_operators(shift_id, operator) "
                    "VALUES (?, ?)", (shift_id, op))
            for chamber, op in enumerate(chamber_operators):
                conn.execute(
                    "INSERT INTO duty_assignments(shift_id, chamber, operator) "
                    "VALUES (?, ?, ?)", (shift_id, chamber, op))

    def list_duty_operators(self, shift_id: int) -> list[str]:
        rows = self.conn.execute(
            "SELECT operator FROM duty_operators WHERE shift_id=? "
            "ORDER BY operator", (shift_id,)).fetchall()
        return [r["operator"] for r in rows]

    def list_duty_assignments(self, shift_id: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT chamber, operator FROM duty_assignments "
            "WHERE shift_id=? ORDER BY chamber", (shift_id,)).fetchall()
        return [{"chamber": r["chamber"], "operator": r["operator"]}
                for r in rows]

    def get_duty_assignment(self, shift_id: int,
                            chamber: int) -> Optional[str]:
        r = self.conn.execute(
            "SELECT operator FROM duty_assignments WHERE shift_id=? AND "
            "chamber=?", (shift_id, chamber)).fetchone()
        return r["operator"] if r is not None else None

    def set_duty_assignment(self, shift_id: int, chamber: int,
                            operator: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO duty_assignments(shift_id, chamber, "
            "operator) VALUES (?, ?, ?)", (shift_id, chamber, operator))
        self.conn.commit()

    # ---------------- 操作申请 ----------------
    def insert_op_request(self, shift_id: int, payload: dict,
                          affected: list[int], created_by: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO op_requests(shift_id, payload, affected_chambers, "
            "status, created_by) VALUES (?, ?, ?, 'open', ?)",
            (shift_id, json.dumps(payload), json.dumps(affected), created_by))
        self.conn.commit()
        return int(cur.lastrowid)

    @staticmethod
    def _req_row(r: sqlite3.Row) -> dict:
        return {
            "req_id": r["req_id"],
            "shift_id": r["shift_id"],
            "payload": json.loads(r["payload"]),
            "affected_chambers": json.loads(r["affected_chambers"]),
            "status": r["status"],
            "created_by": r["created_by"],
            "issued_op_id": r["issued_op_id"],
            "issued_by": r["issued_by"],
        }

    def get_op_request(self, req_id: int) -> Optional[dict]:
        r = self.conn.execute(
            "SELECT * FROM op_requests WHERE req_id=?", (req_id,)).fetchone()
        return self._req_row(r) if r is not None else None

    def list_op_requests(self, shift_id: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM op_requests WHERE shift_id=? ORDER BY req_id",
            (shift_id,)).fetchall()
        return [self._req_row(r) for r in rows]

    def upsert_signature(self, req_id: int, shift_id: int, chamber: int,
                         operator: str) -> bool:
        """登记一条闸室签署，返回是否为该闸当前最新签署。

        同一闸室不同值守员、以及同一值守员交出再接回后的重签，都各写一行
        并以 signed_rowid 标明先后；有效性判定永远取每闸最新一条。
        若该值守员已经是此闸的最新签署人，则调用幂等、不新增行。
        """
        latest = self.conn.execute(
            "SELECT operator FROM op_signatures s "
            "JOIN (SELECT chamber, MAX(signed_rowid) AS max_row "
            "      FROM op_signatures WHERE req_id=? GROUP BY chamber) m "
            "ON m.chamber = s.chamber AND m.max_row = s.signed_rowid "
            "WHERE s.req_id=? AND s.chamber=?",
            (req_id, req_id, chamber)).fetchone()
        if latest is not None and latest["operator"] == operator:
            return False
        nxt = self.conn.execute(
            "SELECT COALESCE(MAX(signed_rowid), 0) + 1 AS nxt "
            "FROM op_signatures WHERE req_id=?", (req_id,)).fetchone()
        self.conn.execute(
            "INSERT INTO op_signatures(req_id, shift_id, chamber, operator, "
            "signed_rowid) VALUES (?, ?, ?, ?, ?)",
            (req_id, shift_id, chamber, operator, int(nxt["nxt"])))
        self.conn.commit()
        return True

    def list_signatures(self, req_id: int) -> list[dict]:
        """每个闸室只返回最新一条签署（用于有效性判定）。"""
        rows = self.conn.execute(
            "SELECT s.chamber AS chamber, s.operator AS operator "
            "FROM op_signatures s "
            "JOIN (SELECT chamber, MAX(signed_rowid) AS max_row "
            "      FROM op_signatures WHERE req_id=? GROUP BY chamber) m "
            "ON m.chamber = s.chamber AND m.max_row = s.signed_rowid "
            "WHERE s.req_id=? ORDER BY s.chamber", (req_id, req_id)).fetchall()
        return [{"chamber": r["chamber"], "operator": r["operator"]}
                for r in rows]

    def list_all_signatures(self, req_id: int) -> list[dict]:
        """返回申请的全部签署记录（含被交接覆盖的历史签署，按时间排序）。"""
        rows = self.conn.execute(
            "SELECT chamber, operator, signed_rowid FROM op_signatures "
            "WHERE req_id=? ORDER BY signed_rowid, chamber",
            (req_id,)).fetchall()
        return [{"chamber": r["chamber"], "operator": r["operator"],
                 "signed_rowid": r["signed_rowid"]} for r in rows]

    def insert_operation_and_issue(self, payload: dict, shift_id: int,
                                   receipt_owner: str, req_id: int,
                                   issued_by: str) -> int:
        """指令落盘与申请转已下发在同一事务提交。"""
        with self.tx() as conn:
            cur = conn.execute(
                "INSERT INTO operations(payload, status, result, shift_id, "
                "receipt_owner) VALUES (?, 'pending', NULL, ?, ?)",
                (json.dumps(payload), shift_id, receipt_owner))
            op_id = int(cur.lastrowid)
            conn.execute(
                "UPDATE op_requests SET status='issued', issued_op_id=?, "
                "issued_by=? WHERE req_id=?", (op_id, issued_by, req_id))
        return op_id

    def set_operation_owner(self, op_id: int, operator: str) -> None:
        self.conn.execute(
            "UPDATE operations SET receipt_owner=? WHERE op_id=?",
            (operator, op_id))
        self.conn.commit()

    # ---------------- 交接单 ----------------
    def insert_handover(self, shift_id: int, from_operator: str,
                        to_operator: str, snapshot: dict) -> int:
        cur = self.conn.execute(
            "INSERT INTO handovers(shift_id, from_operator, to_operator, "
            "status, snapshot) VALUES (?, ?, ?, 'proposed', ?)",
            (shift_id, from_operator, to_operator, json.dumps(snapshot)))
        self.conn.commit()
        return int(cur.lastrowid)

    @staticmethod
    def _handover_row(r: sqlite3.Row) -> dict:
        return {
            "handover_id": r["handover_id"],
            "shift_id": r["shift_id"],
            "from_operator": r["from_operator"],
            "to_operator": r["to_operator"],
            "status": r["status"],
            "snapshot": json.loads(r["snapshot"]),
        }

    def get_handover(self, handover_id: int) -> Optional[dict]:
        r = self.conn.execute(
            "SELECT * FROM handovers WHERE handover_id=?",
            (handover_id,)).fetchone()
        return self._handover_row(r) if r is not None else None

    def list_handovers(self, shift_id: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM handovers WHERE shift_id=? ORDER BY handover_id",
            (shift_id,)).fetchall()
        return [self._handover_row(r) for r in rows]

    def accept_handover(self, *, shift_id: int, handover_id: int,
                        chamber_assignments: list[tuple[int, str]],
                        transferred_owners: list[tuple[int, str]]) -> None:
        """整单生效：闸室值守与指令回执负责人在同一事务改写。"""
        with self.tx() as conn:
            for chamber, operator in chamber_assignments:
                conn.execute(
                    "INSERT OR REPLACE INTO duty_assignments(shift_id, "
                    "chamber, operator) VALUES (?, ?, ?)",
                    (shift_id, chamber, operator))
            for op_id, operator in transferred_owners:
                conn.execute(
                    "UPDATE operations SET receipt_owner=? WHERE op_id=?",
                    (operator, op_id))
            conn.execute(
                "UPDATE handovers SET status='accepted' WHERE handover_id=?",
                (handover_id,))

    def reject_handover(self, handover_id: int) -> None:
        self.conn.execute(
            "UPDATE handovers SET status='rejected' WHERE handover_id=?",
            (handover_id,))
        self.conn.commit()

    # ------------------------------------------------------------------
    # 显式编号写入（仅用于沙盘从冻结快照恢复现场；正式班次仍走 AUTOINCREMENT）
    # ------------------------------------------------------------------
    def insert_boat_with_id(self, boat_id: int, name: Optional[str],
                            origin: str, direction: str, end_rank: int,
                            admitted: bool, arrived: bool,
                            location: Optional[int], payer: str) -> None:
        self.conn.execute(
            "INSERT INTO boats(boat_id, name, origin, direction, end_rank, "
            "admitted, arrived, location, payer) VALUES (?, ?, ?, ?, ?, ?, "
            "?, ?, ?)",
            (boat_id, name, origin, direction, end_rank, int(admitted),
             int(arrived), json.dumps(location), payer),
        )
        self.conn.execute(
            "INSERT OR REPLACE INTO sqlite_sequence(name, seq) VALUES "
            "('boats', ?)", (boat_id,))

    def insert_operation_with_id(self, op_id: int, payload: dict,
                                 shift_id: Optional[int],
                                 receipt_owner: Optional[str],
                                 status: str = "pending",
                                 result: Optional[str] = None) -> None:
        self.conn.execute(
            "INSERT INTO operations(op_id, payload, status, result, shift_id, "
            "receipt_owner) VALUES (?, ?, ?, ?, ?, ?)",
            (op_id, json.dumps(payload), status, result, shift_id,
             receipt_owner),
        )
        self.conn.execute(
            "INSERT OR REPLACE INTO sqlite_sequence(name, seq) VALUES "
            "('operations', ?)", (op_id,))

    # ------------------------------------------------------------------
    # 盲演考题与沙盘目录（正式班次数据与沙盘现场分库存放）
    # ------------------------------------------------------------------
    def insert_exam(self, payload: dict, name: Optional[str]) -> int:
        from datetime import datetime, timezone
        cur = self.conn.execute(
            "INSERT INTO exams(name, payload, created_at) VALUES (?, ?, ?)",
            (name, json.dumps(payload),
             datetime.now(timezone.utc).isoformat()),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    @staticmethod
    def _exam_row(r: sqlite3.Row) -> dict:
        return {"exam_id": r["exam_id"], "name": r["name"],
                "created_at": r["created_at"],
                **json.loads(r["payload"])}

    def get_exam(self, exam_id: int) -> Optional[dict]:
        r = self.conn.execute(
            "SELECT * FROM exams WHERE exam_id=?", (exam_id,)).fetchone()
        return self._exam_row(r) if r is not None else None

    def list_exams(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM exams ORDER BY exam_id").fetchall()
        return [self._exam_row(r) for r in rows]

    def insert_sandbox(self, exam_id: int, db_path: str,
                       operators: list[str], name: Optional[str]) -> int:
        from datetime import datetime, timezone
        cur = self.conn.execute(
            "INSERT INTO sandboxes(exam_id, name, db_path, operators, "
            "created_at) VALUES (?, ?, ?, ?, ?)",
            (exam_id, name, db_path, json.dumps(operators),
             datetime.now(timezone.utc).isoformat()),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    @staticmethod
    def _sandbox_row(r: sqlite3.Row) -> dict:
        return {"sandbox_id": r["sandbox_id"], "exam_id": r["exam_id"],
                "name": r["name"], "db_path": r["db_path"],
                "operators": json.loads(r["operators"]),
                "created_at": r["created_at"]}

    def get_sandbox(self, sandbox_id: int) -> Optional[dict]:
        r = self.conn.execute(
            "SELECT * FROM sandboxes WHERE sandbox_id=?",
            (sandbox_id,)).fetchone()
        return self._sandbox_row(r) if r is not None else None

    def list_sandboxes(self, exam_id: Optional[int] = None) -> list[dict]:
        if exam_id is None:
            rows = self.conn.execute(
                "SELECT * FROM sandboxes ORDER BY sandbox_id").fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM sandboxes WHERE exam_id=? ORDER BY sandbox_id",
                (exam_id,)).fetchall()
        return [self._sandbox_row(r) for r in rows]

    # ------------------------------------------------------------------
    # 沙盘元数据（调用方为沙盘库的 Store）
    # ------------------------------------------------------------------
    def init_sandbox_meta(self, exam_id: int, sandbox_id: int) -> None:
        self.conn.executescript(SANDBOX_META_SCHEMA)
        self.conn.execute(
            "INSERT OR REPLACE INTO sb_meta(key, value) VALUES "
            "('exam_id', ?), ('sandbox_id', ?), ('tick', '0')",
            (str(exam_id), str(sandbox_id)))
        self.conn.commit()

    def get_sb_meta(self, key: str) -> Optional[str]:
        r = self.conn.execute(
            "SELECT value FROM sb_meta WHERE key=?", (key,)).fetchone()
        return r["value"] if r is not None else None

    def set_sb_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO sb_meta(key, value) VALUES (?, ?)",
            (key, value))
        self.conn.commit()

    def get_sb_tick(self) -> int:
        return int(self.get_sb_meta("tick") or 0)

    def set_sb_tick(self, tick: int) -> None:
        self.set_sb_meta("tick", str(tick))

    def insert_sb_schedule(self, op_id: int, issue_tick: int, due_tick: int,
                           result: str) -> None:
        self.conn.execute(
            "INSERT INTO sb_schedule(op_id, issue_tick, due_tick, result, "
            "delivered) VALUES (?, ?, ?, ?, 0)",
            (op_id, issue_tick, due_tick, result))
        self.conn.commit()

    def list_sb_schedule(self, delivered: Optional[bool] = None) -> list[dict]:
        sql = "SELECT * FROM sb_schedule"
        if delivered is not None:
            sql += f" WHERE delivered={1 if delivered else 0}"
        sql += " ORDER BY op_id"
        rows = self.conn.execute(sql).fetchall()
        return [dict(r) for r in rows]

    def due_sb_schedule(self, tick: int) -> list[dict]:
        """本拍应到的未送达回执，按指令下发先后（op_id 单调）排序。"""
        rows = self.conn.execute(
            "SELECT * FROM sb_schedule WHERE due_tick<=? AND delivered=0 "
            "ORDER BY op_id", (tick,)).fetchall()
        return [dict(r) for r in rows]

    def mark_sb_delivered(self, op_id: int) -> None:
        self.conn.execute(
            "UPDATE sb_schedule SET delivered=1 WHERE op_id=?", (op_id,))

    def insert_sb_receipt(self, op_id: int, tick: int, result: str,
                          effect: str, detail: dict) -> int:
        cur = self.conn.execute(
            "INSERT INTO sb_receipts(op_id, tick, result, effect, detail) "
            "VALUES (?, ?, ?, ?, ?)",
            (op_id, tick, result, effect, json.dumps(detail)))
        return int(cur.lastrowid)

    def list_sb_receipts(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM sb_receipts ORDER BY receipt_id").fetchall()
        out = []
        for r in rows:
            out.append({**dict(r), "detail": json.loads(r["detail"])})
        return out

    def record_advance_token(self, request_id: str, response: dict) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO sb_advance_tokens(request_id, response) "
            "VALUES (?, ?)", (request_id, json.dumps(response)))
        self.conn.commit()

    def get_advance_token(self, request_id: str) -> Optional[dict]:
        r = self.conn.execute(
            "SELECT response FROM sb_advance_tokens WHERE request_id=?",
            (request_id,)).fetchone()
        return json.loads(r["response"]) if r is not None else None

    def inc_sb_counter(self, counter_key: str) -> int:
        r = self.conn.execute(
            "SELECT n FROM sb_counters WHERE counter_key=?",
            (counter_key,)).fetchone()
        nxt = (int(r["n"]) + 1) if r is not None else 1
        self.conn.execute(
            "INSERT OR REPLACE INTO sb_counters(counter_key, n) VALUES "
            "(?, ?)", (counter_key, nxt))
        return nxt
