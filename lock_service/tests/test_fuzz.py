"""随机化压力测试：长时间随机操作下，系统不变量必须始终成立。

不变量：
1. 任何时刻 /status 中已接纳未到达船 <= 8；
2. 每次成功的接纳/下发之后，所有未决落定分支都仍可完成（服务自身保证，
   这里用独立的纯函数复核）；
3. 成功回执应用后的确认态，一定能从空操作序列之外被纯函数重新认可；
4. 未决操作之间闸室占用互不相交；
5. 水量始终在 [0, capacity]，水位只在 low/high。
"""
from __future__ import annotations

import random

from fastapi.testclient import TestClient

from app.main import create_app
from app.safety import (
    Config,
    all_branches_completable,
    make_snap,
    op_locks,
)


def _snap_from_status(client):
    st = client.get("/status").json()
    cfg = client.app.state.service.cfg_payload
    c = Config(n=cfg["chamber_count"], costs=tuple(cfg["costs"]),
               recovers=tuple(cfg["recovers"]), capacity=cfg["capacity"])
    active = [b for b in st["boats"] if b["admitted"] and not b["arrived"]]
    boats = [{"id": b["boat_id"], "direction": b["direction"],
              "rank": b["rank"], "location": b["location"]} for b in active]
    snap = make_snap(c, st["confirmed"]["levels"],
                     st["confirmed"]["water"], boats)
    pending = [{k: v for k, v in o.items() if k != "locks"}
               for o in st["pending_operations"]]
    return snap, pending, st


def test_randomized_invariants(tmp_path):
    app = create_app(str(tmp_path / "fuzz.db"))
    rnd = random.Random(20261130)
    with TestClient(app) as client:
        client.post("/shift/setup", json={
            "chamber_count": 4,
            "initial_levels": ["low", "high", "low", "high"],
            "costs": [3, 5, 7, 11],
            "recovers": [1, 2, 4, 6],
            "capacity": 40,
            "initial_water": 40,
        })
        for step in range(120):
            st = client.get("/status").json()

            # --- 轻量不变量检查（每步） ---
            active = [b for b in st["boats"]
                      if b["admitted"] and not b["arrived"]]
            assert len(active) <= 8
            assert 0 <= st["confirmed"]["water"] <= st["confirmed"]["capacity"]
            assert all(l in ("low", "high")
                       for l in st["confirmed"]["levels"])
            busy: set[int] = set()
            for op in st["pending_operations"]:
                locks = set(op_locks(op))
                assert not (locks & busy), f"lock overlap at step {step}"
                busy |= locks

            # 重量级可完成性复核：每 10 步及收尾时做
            if step % 10 == 0:
                snap, pending, _ = _snap_from_status(client)
                assert all_branches_completable(snap, pending), \
                    f"invariant broken at step {step}"

            roll = rnd.random()
            if roll < 0.25:
                # 登记
                client.post("/boats", json={
                    "endpoint": rnd.choice(["upstream", "downstream"])})
            elif roll < 0.45:
                # 尝试接纳两端队首
                for endpoint in ("upstream", "downstream"):
                    head = st["next_at_endpoint"].get(endpoint)
                    if head and rnd.random() < 0.6:
                        client.post("/admissions",
                                    json={"boat_id": head["boat_id"]})
            elif roll < 0.85 and st["issuable_operations"]:
                # 从服务自己宣布的可下发集合里随机下发（必应成功）
                op = rnd.choice(st["issuable_operations"])
                if op["type"] in ("raise", "drain"):
                    r = client.post("/operations/level", json={
                        "chamber": op["chamber"], "action": op["type"]})
                else:
                    r = client.post("/operations/move", json={
                        "src": op["src"], "dst": op["dst"],
                        "boat_id": op["boat_id"]})
                assert r.status_code == 200, (step, r.text)
            elif st["pending_operations"]:
                # 随机回执（偏向成功）
                op = rnd.choice(st["pending_operations"])
                result = "success" if rnd.random() < 0.8 else "failure"
                r = client.post(
                    f"/operations/{op['op_id']}/receipt",
                    json={"result": result})
                assert r.status_code == 200, (step, r.text)

        # 收尾：把所有未决回执掉，再确认系统仍可完成
        st = client.get("/status").json()
        for op in list(st["pending_operations"]):
            client.post(f"/operations/{op['op_id']}/receipt",
                        json={"result": rnd.choice(["success", "failure"])})
        snap, pending, st = _snap_from_status(client)
        assert not pending
        assert all_branches_completable(snap, [])
    app.state.store.close()
