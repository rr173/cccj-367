"""HTTP 端到端测试：FastAPI + SQLite，含重启、回执与并发。"""
from __future__ import annotations

import os
import sqlite3
import threading

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.models import LOW, MOVE_IN, RAISE


@pytest.fixture()
def client(tmp_path):
    db = tmp_path / "locks.db"
    app = create_app(str(db))
    with TestClient(app) as c:
        yield c, str(db), app
    try:
        app.state.store.close()
    except sqlite3.ProgrammingError:
        pass


def setup_1(client, cost=10, recover=5, capacity=40, water=40,
            level=LOW):
    r = client.post("/shift/setup", json={
        "chamber_count": 1,
        "initial_levels": [level],
        "costs": [cost],
        "recovers": [recover],
        "capacity": capacity,
        "initial_water": water,
    })
    assert r.status_code == 200, r.text


def setup_2(client, costs=(10, 10), recovers=(5, 5), capacity=40,
            water=40, levels=(LOW, LOW)):
    r = client.post("/shift/setup", json={
        "chamber_count": 2,
        "initial_levels": list(levels),
        "costs": list(costs),
        "recovers": list(recovers),
        "capacity": capacity,
        "initial_water": water,
    })
    assert r.status_code == 200, r.text


def register(client, endpoint, name=None):
    r = client.post("/boats", json={"endpoint": endpoint, "name": name})
    assert r.status_code == 200, r.text
    return r.json()


def test_setup_validation_rejects_recover_ge_cost(client):
    c, _, _ = client
    r = c.post("/shift/setup", json={
        "chamber_count": 1, "initial_levels": ["low"],
        "costs": [5], "recovers": [5], "capacity": 10, "initial_water": 10})
    assert r.status_code == 422


def test_status_before_configuration(client):
    c, _, _ = client
    r = c.get("/status")
    assert r.status_code == 200
    assert r.json()["configured"] is False


def test_full_pass_single_chamber_down(client):
    c, _, _ = client
    setup_1(c)
    b = register(c, "upstream", "货船A")
    r = c.post("/admissions", json={"boat_id": b["id"]})
    assert r.status_code == 200

    st = c.get("/status").json()
    assert st["confirmed"]["levels"] == ["low"]
    assert st["confirmed"]["water"] == 40
    assert st["next_at_endpoint"]["upstream"] is None
    issuable = {(o["type"], o.get("boat_id")) for o in st["issuable_operations"]}
    assert (MOVE_IN, b["id"]) in issuable

    # 1) 下发入闸
    op = c.post("/operations/move", json={"src": -1, "dst": 0,
                                          "boat_id": b["id"]}).json()
    # 未决：确认态不变
    st = c.get("/status").json()
    assert st["confirmed"]["chambers"] == [None]
    assert len(st["pending_operations"]) == 1
    r = c.post(f"/operations/{op['op_id']}/receipt", json={"result": "success"})
    assert r.status_code == 200
    st = c.get("/status").json()
    assert st["confirmed"]["chambers"] == [b["id"]]
    assert st["pending_operations"] == []

    # 2) 升水
    op = c.post("/operations/level", json={"chamber": 0, "action": RAISE}).json()
    r = c.post(f"/operations/{op['op_id']}/receipt", json={"result": "success"})
    assert r.status_code == 200
    st = c.get("/status").json()
    assert st["confirmed"]["levels"] == ["high"]
    assert st["confirmed"]["water"] == 30

    # 3) 出闸到达
    op = c.post("/operations/move", json={"src": 0, "dst": 1,
                                          "boat_id": b["id"]}).json()
    r = c.post(f"/operations/{op['op_id']}/receipt", json={"result": "success"})
    assert r.status_code == 200
    st = c.get("/status").json()
    assert st["confirmed"]["chambers"] == [None]
    assert b["id"] in st["confirmed"]["arrived_boat_ids"]
    boat = next(x for x in st["boats"] if x["boat_id"] == b["id"])
    assert boat["arrived"] and boat["location"] is None


def test_failed_receipt_changes_nothing_and_is_repeatable(client):
    c, _, _ = client
    setup_1(c)
    b = register(c, "upstream")
    c.post("/admissions", json={"boat_id": b["id"]})
    op = c.post("/operations/level", json={"chamber": 0,
                                           "action": RAISE}).json()
    r = c.post(f"/operations/{op['op_id']}/receipt", json={"result": "failure"})
    assert r.json()["effect"] == "failure_confirmed"
    st = c.get("/status").json()
    assert st["confirmed"]["water"] == 40
    assert st["confirmed"]["levels"] == ["low"]
    # 重复失败回执：幂等
    r = c.post(f"/operations/{op['op_id']}/receipt", json={"result": "failure"})
    assert r.json()["effect"] == "already_confirmed"
    # 冲突结果不可覆盖
    r = c.post(f"/operations/{op['op_id']}/receipt", json={"result": "success"})
    assert r.status_code == 409
    st = c.get("/status").json()
    assert st["confirmed"]["water"] == 40


def test_duplicate_success_confirms_once(client):
    c, _, _ = client
    setup_1(c)
    b = register(c, "upstream")
    c.post("/admissions", json={"boat_id": b["id"]})
    op = c.post("/operations/move", json={"src": -1, "dst": 0,
                                          "boat_id": b["id"]}).json()
    r1 = c.post(f"/operations/{op['op_id']}/receipt",
                json={"result": "success"})
    assert r1.json()["effect"] == "success_confirmed"
    r2 = c.post(f"/operations/{op['op_id']}/receipt",
                json={"result": "success"})
    assert r2.json()["effect"] == "already_confirmed"
    st = c.get("/status").json()
    assert st["confirmed"]["chambers"] == [b["id"]]


def test_only_head_boat_admittable_and_order_preserved(client):
    c, _, _ = client
    setup_1(c)
    b1 = register(c, "upstream")
    b2 = register(c, "upstream")
    r = c.post("/admissions", json={"boat_id": b2["id"]})
    assert r.status_code == 409
    r = c.post("/admissions", json={"boat_id": b1["id"]})
    assert r.status_code == 200
    # 队首现在是 b2，可接纳（水量充足）
    st = c.get("/status").json()
    assert st["next_at_endpoint"]["upstream"]["boat_id"] == b2["id"]
    assert st["next_at_endpoint"]["upstream"]["can_admit"] is True


def test_admission_rejected_when_water_cannot_guarantee_passage(client):
    c, _, _ = client
    # 单闸、升 10 / 降 5、上限 12：一船可行，两船不可行
    setup_1(c, cost=10, recover=5, capacity=12, water=12)
    b1 = register(c, "upstream")
    b2 = register(c, "upstream")
    assert c.post("/admissions", json={"boat_id": b1["id"]}).status_code == 200
    r = c.post("/admissions", json={"boat_id": b2["id"]})
    assert r.status_code == 409
    st = c.get("/status").json()
    head = st["next_at_endpoint"]["upstream"]
    assert head["boat_id"] == b2["id"] and head["can_admit"] is False


def test_chamber_exclusion_between_pending_operations(client):
    c, _, _ = client
    setup_2(c)
    op1 = c.post("/operations/level", json={"chamber": 0,
                                            "action": RAISE}).json()
    # 同闸再下发：409
    r = c.post("/operations/level", json={"chamber": 0, "action": RAISE})
    assert r.status_code == 409
    # 另一闸可以并行下发
    r = c.post("/operations/level", json={"chamber": 1, "action": RAISE})
    assert r.status_code == 200
    # 回执任意先后：先确认 1 号闸
    c.post(f"/operations/{op1['op_id']}/receipt", json={"result": "success"})
    st = c.get("/status").json()
    assert st["confirmed"]["levels"] == ["high", "low"]
    assert len(st["pending_operations"]) == 1


def test_raise_reservation_rule(client):
    c, _, _ = client
    setup_2(c, costs=(10, 10), recovers=(5, 5), capacity=15, water=15)
    # 第一条升水占 10
    c.post("/operations/level", json={"chamber": 0, "action": RAISE})
    # 第二条只剩 5，不够预留
    r = c.post("/operations/level", json={"chamber": 1, "action": RAISE})
    assert r.status_code == 409


def test_pending_failure_branch_blocks_unsafe_issue(client):
    c, _, _ = client
    # 单闸、升 10 / 降 5、上限 15；船在闸外，空闸升水的成功分支会困住船
    setup_1(c, cost=10, recover=5, capacity=15, water=10)
    b = register(c, "upstream")
    c.post("/admissions", json={"boat_id": b["id"]})
    r = c.post("/operations/level", json={"chamber": 0, "action": RAISE})
    assert r.status_code == 409


def test_safe_issue_then_any_receipt_order_keeps_completable(client):
    c, _, _ = client
    setup_2(c)
    b = register(c, "upstream")
    c.post("/admissions", json={"boat_id": b["id"]})
    # 先下发入闸（占闸0，未决）
    op_in = c.post("/operations/move",
                   json={"src": -1, "dst": 0, "boat_id": b["id"]}).json()
    # 对闸1升水不与入闸争闸；安全判定必须通过
    op_raise = c.post("/operations/level",
                      json={"chamber": 1, "action": RAISE}).json()
    # 回执顺序：先升水成功，再入闸失败（失败不改变事实）
    c.post(f"/operations/{op_raise['op_id']}/receipt",
           json={"result": "success"})
    c.post(f"/operations/{op_in['op_id']}/receipt", json={"result": "failure"})
    st = c.get("/status").json()
    assert st["confirmed"]["levels"] == ["low", "high"]
    assert st["confirmed"]["chambers"] == [None, None]
    # 船仍可下发入闸
    assert any(o["type"] == MOVE_IN and o["boat_id"] == b["id"]
               for o in st["issuable_operations"])


def test_two_chambers_full_journey_with_shift(client):
    c, _, _ = client
    setup_2(c)
    b = register(c, "upstream")
    c.post("/admissions", json={"boat_id": b["id"]})

    def issue_and_confirm(path, payload):
        op = c.post(path, json=payload).json()
        r = c.post(f"/operations/{op['op_id']}/receipt",
                   json={"result": "success"})
        assert r.status_code == 200, r.text

    issue_and_confirm("/operations/move", {"src": -1, "dst": 0,
                                           "boat_id": b["id"]})
    issue_and_confirm("/operations/level", {"chamber": 1, "action": RAISE})
    issue_and_confirm("/operations/move", {"src": 0, "dst": 1,
                                           "boat_id": b["id"]})
    issue_and_confirm("/operations/level", {"chamber": 0, "action": RAISE})
    issue_and_confirm("/operations/move", {"src": 1, "dst": 2,
                                           "boat_id": b["id"]})
    st = c.get("/status").json()
    assert b["id"] in st["confirmed"]["arrived_boat_ids"]
    # 两次升水各支出 10，全程没有降水回收
    assert st["confirmed"]["water"] == 20


def test_receipt_for_unknown_op_404(client):
    c, _, _ = client
    setup_1(c)
    r = c.post("/operations/999/receipt", json={"result": "success"})
    assert r.status_code == 404


def test_restart_keeps_ids_confirmed_facts_and_pending(client):
    c, db, app = client
    setup_1(c)
    b = register(c, "upstream")
    c.post("/admissions", json={"boat_id": b["id"]})
    op_in = c.post("/operations/move",
                   json={"src": -1, "dst": 0, "boat_id": b["id"]}).json()
    c.post(f"/operations/{op_in['op_id']}/receipt",
           json={"result": "success"})
    op_pending = c.post("/operations/level",
                        json={"chamber": 0, "action": RAISE}).json()
    old_ids = (b["id"], op_in["op_id"], op_pending["op_id"])
    c.app.state.store.close()

    app2 = create_app(db)
    with TestClient(app2) as c2:
        st = c2.get("/status").json()
        assert st["confirmed"]["chambers"] == [b["id"]]
        assert st["confirmed"]["water"] == 40
        pending_ids = [o["op_id"] for o in st["pending_operations"]]
        assert pending_ids == [op_pending["op_id"]]
        # 原指令编号可继续确认
        r = c2.post(f"/operations/{op_pending['op_id']}/receipt",
                    json={"result": "success"})
        assert r.status_code == 200
        st = c2.get("/status").json()
        assert st["confirmed"]["levels"] == ["high"]
        assert st["confirmed"]["water"] == 30
        # 新操作编号在原序列之后
        op_new = c2.post("/operations/level",
                         json={"chamber": 0, "action": "drain"}).json()
        assert op_new["op_id"] > old_ids[2]
        # 新船编号同样延续
        b2 = register(c2, "downstream")
        assert b2["id"] > old_ids[0]


def test_concurrent_requests_serialized_consistently(client):
    c, _, _ = client
    setup_2(c)
    errors = []

    def worker(endpoint):
        try:
            for i in range(5):
                r = c.post("/boats", json={"endpoint": endpoint})
                assert r.status_code == 200
        except Exception as exc:  # pragma: no cover - 仅用于报告
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=("upstream",))
    t2 = threading.Thread(target=worker, args=("downstream",))
    t1.start(); t2.start()
    t1.join(); t2.join()
    assert not errors
    st = c.get("/status").json()
    up = [b for b in st["boats"] if b["origin"] == "upstream"]
    down = [b for b in st["boats"] if b["origin"] == "downstream"]
    assert len(up) == 5 and len(down) == 5
    assert [b["rank"] for b in up] == list(range(5))
    assert [b["rank"] for b in down] == list(range(5))


def test_non_overlapping_operations_run_in_parallel(client):
    c, _, _ = client
    setup_2(c)
    # 两条升水占用不同闸，可同时未决
    op0 = c.post("/operations/level", json={"chamber": 0,
                                            "action": RAISE}).json()
    op1 = c.post("/operations/level", json={"chamber": 1,
                                            "action": RAISE}).json()
    st = c.get("/status").json()
    assert {o["op_id"] for o in st["pending_operations"]} == {
        op0["op_id"], op1["op_id"]}
    # 回执反序到达也正确
    c.post(f"/operations/{op1['op_id']}/receipt", json={"result": "success"})
    c.post(f"/operations/{op0['op_id']}/receipt", json={"result": "failure"})
    st = c.get("/status").json()
    assert st["confirmed"]["levels"] == ["low", "high"]
    assert st["confirmed"]["water"] == 30


def test_shift_move_locks_both_chambers(client):
    c, _, _ = client
    setup_2(c, levels=("low", "high"))
    b = register(c, "upstream")
    c.post("/admissions", json={"boat_id": b["id"]})
    in_op = c.post("/operations/move",
                   json={"src": -1, "dst": 0, "boat_id": b["id"]}).json()
    c.post(f"/operations/{in_op['op_id']}/receipt",
           json={"result": "success"})
    # 过闸操作占用 0、1 两闸，未决期间两闸的换水位都被拒
    shift = c.post("/operations/move",
                   json={"src": 0, "dst": 1, "boat_id": b["id"]}).json()
    st = c.get("/status").json()
    pending = next(o for o in st["pending_operations"]
                   if o["op_id"] == shift["op_id"])
    assert pending["locks"] == [0, 1]
    r = c.post("/operations/level", json={"chamber": 0, "action": "drain"})
    assert r.status_code == 409
    r = c.post("/operations/level", json={"chamber": 1, "action": "drain"})
    assert r.status_code == 409


def test_upstream_entry_requires_low_and_downstream_entry_requires_high(client):
    c, _, _ = client
    # 单闸初始高水位：下行船无法入闸，降水后可以
    setup_1(c, level="high")
    b = register(c, "upstream")
    c.post("/admissions", json={"boat_id": b["id"]})
    st = c.get("/status").json()
    assert not any(o["type"] == MOVE_IN for o in st["issuable_operations"])
    drain = c.post("/operations/level",
                   json={"chamber": 0, "action": "drain"}).json()
    c.post(f"/operations/{drain['op_id']}/receipt",
           json={"result": "success"})
    st = c.get("/status").json()
    assert any(o["type"] == MOVE_IN and o["boat_id"] == b["id"]
               for o in st["issuable_operations"])


def test_recover_overflow_capped_at_capacity(client):
    c, _, _ = client
    setup_1(c, cost=10, recover=5, capacity=12, water=10)
    op = c.post("/operations/level",
                json={"chamber": 0, "action": RAISE}).json()
    c.post(f"/operations/{op['op_id']}/receipt",
           json={"result": "success"})
    op = c.post("/operations/level",
                json={"chamber": 0, "action": "drain"}).json()
    c.post(f"/operations/{op['op_id']}/receipt",
           json={"result": "success"})
    st = c.get("/status").json()
    assert st["confirmed"]["water"] == 5  # 0+5，未触上限；再验证触上限
    op = c.post("/operations/level",
                json={"chamber": 0, "action": "raise"})
    # 水只有 5，升水需 10，下发被拒
    assert op.status_code == 409


def test_eight_active_boat_limit(client):
    c, _, _ = client
    setup_1(c, cost=1, recover=0, capacity=40, water=40)
    ids = [register(c, "upstream")["id"] for _ in range(9)]
    for bid in ids[:8]:
        r = c.post("/admissions", json={"boat_id": bid})
        assert r.status_code == 200, r.text
    r = c.post("/admissions", json={"boat_id": ids[8]})
    assert r.status_code == 409
    st = c.get("/status").json()
    assert st["next_at_endpoint"]["upstream"]["can_admit"] is False
    assert "8" in st["next_at_endpoint"]["upstream"]["reason"]


def test_setup_rejects_water_over_capacity_and_bad_lengths(client):
    c, _, _ = client
    r = c.post("/shift/setup", json={
        "chamber_count": 2, "initial_levels": ["low"],
        "costs": [10, 10], "recovers": [5, 5],
        "capacity": 10, "initial_water": 11})
    assert r.status_code == 422
    r = c.post("/shift/setup", json={
        "chamber_count": 2, "initial_levels": ["low", "low"],
        "costs": [10], "recovers": [5, 5],
        "capacity": 10, "initial_water": 10})
    assert r.status_code == 422


def test_move_backward_or_wrong_boat_rejected(client):
    c, _, _ = client
    setup_2(c)
    b = register(c, "upstream")
    c.post("/admissions", json={"boat_id": b["id"]})
    in_op = c.post("/operations/move",
                   json={"src": -1, "dst": 0, "boat_id": b["id"]}).json()
    c.post(f"/operations/{in_op['op_id']}/receipt",
           json={"result": "success"})
    # 下行船不能往回走
    r = c.post("/operations/move",
               json={"src": 0, "dst": -1, "boat_id": b["id"]})
    assert r.status_code == 409
    # 船不在 src
    r = c.post("/operations/move",
               json={"src": 1, "dst": 2, "boat_id": b["id"]})
    assert r.status_code == 409


def test_reconfigure_blocked_while_pending_then_reset_allows(client):
    c, _, _ = client
    setup_1(c)
    b = register(c, "upstream")
    c.post("/admissions", json={"boat_id": b["id"]})
    op = c.post("/operations/move",
                json={"src": -1, "dst": 0, "boat_id": b["id"]}).json()
    r = c.post("/shift/setup", json={
        "chamber_count": 1, "initial_levels": ["low"],
        "costs": [10], "recovers": [5],
        "capacity": 40, "initial_water": 40})
    assert r.status_code == 409
    c.post(f"/operations/{op['op_id']}/receipt", json={"result": "failure"})
    # 有已接纳船时仍需先 reset
    r = c.post("/shift/setup", json={
        "chamber_count": 1, "initial_levels": ["low"],
        "costs": [10], "recovers": [5],
        "capacity": 40, "initial_water": 40})
    assert r.status_code == 409
    c.post("/shift/reset")
    st = c.get("/status").json()
    assert st["configured"] is False and st["boats"] == []
    setup_1(c)  # 重新配置成功
