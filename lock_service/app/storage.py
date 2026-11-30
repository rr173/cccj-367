"""SQLite 持久化。所有写操作在主服务的全局顺序锁内调用。

重启后用自增 op_id / boat_id 继续编号，已确认的回执可重复确认而不重复生效。
"""
from __future__ import annotations

import json
import os
import sqlite3
from typing import Optional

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
    location TEXT
);
CREATE TABLE IF NOT EXISTS operations (
    op_id INTEGER PRIMARY KEY AUTOINCREMENT,
    payload TEXT NOT NULL,
    status TEXT NOT NULL,
    result TEXT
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
        self.conn.commit()

    def close(self) -> None:
        self.conn.commit()
        self.conn.close()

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

    # ---------------- 船 ----------------
    def insert_boat(self, name: Optional[str], origin: str, direction: str,
                    end_rank: int) -> int:
        cur = self.conn.execute(
            "INSERT INTO boats(name, origin, direction, end_rank, admitted, "
            "arrived, location) VALUES (?, ?, ?, ?, 0, 0, ?)",
            (name, origin, direction, end_rank, json.dumps(None)),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def list_boats(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM boats ORDER BY boat_id"
        ).fetchall()
        out = []
        for r in rows:
            raw_loc = r["location"]
            out.append({
                "id": r["boat_id"],
                "name": r["name"],
                "origin": r["origin"],
                "direction": r["direction"],
                "rank": r["end_rank"],
                "admitted": bool(r["admitted"]),
                "arrived": bool(r["arrived"]),
                "location": json.loads(raw_loc) if raw_loc is not None else None,
            })
        return out

    def get_boat(self, boat_id: int) -> Optional[dict]:
        r = self.conn.execute(
            "SELECT * FROM boats WHERE boat_id=?", (boat_id,)
        ).fetchone()
        if r is None:
            return None
        raw = r["location"]
        return {
            "id": r["boat_id"],
            "name": r["name"],
            "origin": r["origin"],
            "direction": r["direction"],
            "rank": r["end_rank"],
            "admitted": bool(r["admitted"]),
            "arrived": bool(r["arrived"]),
            "location": json.loads(raw) if raw is not None else None,
        }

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

    def update_boat_location(self, boat_id: int, location: Optional[int]) -> None:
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
    def insert_operation(self, payload: dict) -> int:
        cur = self.conn.execute(
            "INSERT INTO operations(payload, status, result) VALUES (?, 'pending', NULL)",
            (json.dumps(payload),),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def list_operations(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM operations ORDER BY op_id"
        ).fetchall()
        return [{
            "op_id": r["op_id"],
            **json.loads(r["payload"]),
            "status": r["status"],
            "result": r["result"],
        } for r in rows]

    def get_operation(self, op_id: int) -> Optional[dict]:
        r = self.conn.execute(
            "SELECT * FROM operations WHERE op_id=?", (op_id,)
        ).fetchone()
        if r is None:
            return None
        return {"op_id": r["op_id"], **json.loads(r["payload"]),
                "status": r["status"], "result": r["result"]}

    def set_operation_result(self, op_id: int, result: str) -> None:
        self.conn.execute(
            "UPDATE operations SET status=?, result=? WHERE op_id=?",
            (result, result, op_id),
        )
        self.conn.commit()

    def reset(self) -> None:
        self.conn.executescript(
            "DELETE FROM config; DELETE FROM boats; "
            "DELETE FROM operations; "
            "DELETE FROM sqlite_sequence WHERE name IN ('boats','operations');"
        )
        self.conn.commit()
