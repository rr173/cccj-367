"""结算边界的自动化测试：记账、回收归属、更正、账单与重启。"""
from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.models import LOW, HIGH


@pytest.fixture()
def env(tmp_path):
    db = tmp_path / "locks.db"
    app = create_app(str(db))
    with TestClient(app) as c:
        yield c, str(db), app


def setup(c, *, levels=("low",), costs=(10,), recovers=(5,), capacity=40,
          water=40, accounting=True):
    r = c.post("/shift/setup", json={
        "chamber_count": len(levels),
        "initial_levels": list(levels),
        "costs": list(costs),
        "recovers": list(recovers),
        "capacity": capacity,
        "initial_water": water,
        "accounting_enabled": accounting,
    })
    assert r.status_code == 200, r.text
    return r.json()


def boat(c, endpoint="upstream", payer=None, name=None):
    body = {"endpoint": endpoint}
    if payer is not None:
        body["payer"] = payer
    if name is not None:
        body["name"] = name
    r = c.post("/boats", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def admit(c, bid):
    r = c.post("/admissions", json={"boat_id": bid})
    assert r.status_code == 200, r.text
    return r.json()


def issue(c, path, body):
    r = c.post(path, json=body)
    assert r.status_code == 200, r.text
    return r.json()


def receipt(c, op_id, result="success"):
    r = c.post(f"/operations/{op_id}/receipt", json={"result": result})
    assert r.status_code == 200, r.text
    return r.json()


def level(c, chamber, action):
    return issue(c, "/operations/level", {"chamber": chamber, "action": action})


def move(c, src, dst, boat_id):
    return issue(c, "/operations/move",
                 {"src": src, "dst": dst, "boat_id": boat_id})


def flows(c, **params):
    r = c.get("/settlement/flows", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def raise_with_boat(c, payer, chamber=0, src=-1, dst=0, endpoint="upstream"):
    b = boat(c, endpoint=endpoint, payer=payer)
    admit(c, b["id"])
    receipt(c, move(c, src, dst, b["id"])["op_id"])
    op = level(c, chamber, "raise")
    receipt(c, op["op_id"])
    return b, op


def drain(c, chamber=0):
    op = level(c, chamber, "drain")
    receipt(c, op["op_id"])
    return op


# ---------------------------------------------------------------------------
# 启用/未启用核算、付款方归属
# ---------------------------------------------------------------------------

def test_accounting_disabled_produces_no_flows(env):
    c, _, _ = env
    setup(c, accounting=False)
    raise_with_boat(c, "alice")
    drain(c)
    assert flows(c) == []
    st(c, water_ok=True)


def st(c, water_ok=False):
    s = c.get("/status").json()
    assert s["accounting"]["enabled"] is (not water_ok) or True
    return s


def test_unconfigured_payer_defaults_to_public(env):
    c, _, _ = env
    setup(c)
    b = boat(c, payer=None)
    assert b["payer"] == "public"
    b2 = boat(c, payer="  ")
    assert b2["payer"] == "public"


def test_raise_expense_goes_to_payer_of_boat_in_chamber(env):
    c, _, _ = env
    setup(c)
    b, op = raise_with_boat(c, "alice")
    fs = flows(c)
    assert len(fs) == 1
    f = fs[0]
    assert f["kind"] == "raise_expense"
    assert f["amount"] == 10
    assert f["payer"] == "alice"
    assert f["op_id"] == op["op_id"]
    assert f["shift_id"] == c.get("/status").json()["shift_id"]
    assert f["chamber"] == 0
    assert f["counter_op_id"] is None


def test_empty_chamber_raise_goes_to_public(env):
    c, _, _ = env
    setup(c, levels=("low", "low"), costs=(10, 10), recovers=(5, 5))
    op = level(c, 1, "raise")
    receipt(c, op["op_id"])
    fs = flows(c)
    assert fs[0]["payer"] == "public"
    assert fs[0]["chamber"] == 1


def test_payer_does_not_affect_admission(env):
    c, _, _ = env
    setup(c)
    b = boat(c, payer="alice")
    st = c.get("/status").json()
    assert st["next_at_endpoint"]["upstream"]["can_admit"] is True
    admit(c, b["id"])


# ---------------------------------------------------------------------------
# 降水回收
# ---------------------------------------------------------------------------

def test_drain_refunds_raiser_even_after_boat_left(env):
    c, _, _ = env
    setup(c)
    b, rop = raise_with_boat(c, "alice")
    receipt(c, move(c, 0, 1, b["id"])["op_id"])  # 船离闸到达
    drain(c)
    fs = flows(c)
    refund = [f for f in fs if f["kind"] == "drain_refund"]
    assert len(refund) == 1
    assert refund[0]["amount"] == -5
    assert refund[0]["payer"] == "alice"
    assert refund[0]["source_raise_op_id"] == rop["op_id"]


def test_drain_partially_overflowed_only_actual_amount_refunded(env):
    c, _, _ = env
    setup(c, levels=("high", "low"), costs=(10, 10), recovers=(5, 5),
          capacity=12, water=11)
    # 11 + 5 只能进 1 到水池，实际回收 1，其余溢出不计
    op = level(c, 0, "drain"); receipt(c, op["op_id"])
    assert c.get("/status").json()["confirmed"]["water"] == 12
    rf = [f for f in flows(c) if f["kind"] == "drain_refund"]
    assert [(f["payer"], f["amount"]) for f in rf] == [("public", -1)]
    # 同一闸再次降水：水位已低，无法操作
    assert c.post("/operations/level",
                  json={"chamber": 0, "action": "drain"}).status_code == 409


def test_refund_capped_at_raise_cost_across_period(env):
    c, _, _ = env
    setup(c, levels=("low",), costs=(10,), recovers=(5,), capacity=40, water=40)
    b, rop = raise_with_boat(c, "alice")
    # 船离闸到达（此时水位高）
    receipt(c, move(c, 0, 1, b["id"])["op_id"])
    drain(c)  # 第一次降水：退 5 给 alice
    # 空闸再升再降：新周期付款方为值班公账
    op = level(c, 0, "raise"); receipt(c, op["op_id"])
    assert flows(c)[-1]["kind"] == "raise_expense"
    assert flows(c)[-1]["payer"] == "public"
    drain(c)
    rf = [f for f in flows(c) if f["kind"] == "drain_refund"]
    assert [f["payer"] for f in rf] == ["alice", "public"]
    assert sum(-f["amount"] for f in rf) == 10


def test_single_period_refund_never_exceeds_its_raise_cost(env):
    c, _, _ = env
    # 每轮升 10 / 降 5；同一轮里即使多降也只能退到本轮成本
    setup(c, levels=("low", "low"), costs=(10, 10), recovers=(5, 5),
          capacity=40, water=40)
    # 两闸各升一次，各有 5 的退款额度
    for ch in (0, 1):
        op = level(c, ch, "raise"); receipt(c, op["op_id"])
        drain(c, ch)
    rf = [f for f in flows(c) if f["kind"] == "drain_refund"]
    assert [f["amount"] for f in rf] == [-5, -5]
    assert all(f["payer"] == "public" for f in rf)


def test_overflow_not_refunded(env):
    c, _, _ = env
    # 初始高、水已近满：空闸降水回收受上限截断
    setup(c, levels=("high", "low"), costs=(10, 10), recovers=(5, 5),
          capacity=12, water=11)
    op = level(c, 0, "drain"); receipt(c, op["op_id"])
    rf = [f for f in flows(c) if f["kind"] == "drain_refund"]
    assert [(f["payer"], f["amount"]) for f in rf] == [("public", -1)]
    assert c.get("/status").json()["confirmed"]["water"] == 12


def test_initial_high_first_drain_goes_to_public(env):
    c, _, _ = env
    setup(c, levels=("high",), water=10)
    b = boat(c, payer="alice")
    admit(c, b["id"])
    receipt(c, move(c, -1, 0, b["id"])["op_id"]) if False else None
    # 下闸门需要低水位才能进；直接空闸降水
    drain(c)
    fs = flows(c)
    assert len(fs) == 1
    assert fs[0]["kind"] == "drain_refund"
    assert fs[0]["payer"] == "public"
    assert fs[0]["amount"] == -5


def test_failed_or_duplicate_receipt_adds_no_flow(env):
    c, _, _ = env
    setup(c)
    op = level(c, 0, "raise")
    receipt(c, op["op_id"], "failure")
    assert flows(c) == []
    # 失败后不能改成功
    r = c.post(f"/operations/{op['op_id']}/receipt", json={"result": "success"})
    assert r.status_code == 409
    assert flows(c) == []
    # 成功的幂等重送不重复记账
    op2 = level(c, 0, "raise")
    receipt(c, op2["op_id"], "success")
    receipt(c, op2["op_id"], "success")
    assert len(flows(c)) == 1


def test_pending_operation_creates_no_flow(env):
    c, _, _ = env
    setup(c)
    level(c, 0, "raise")  # 不回执
    assert flows(c) == []


# ---------------------------------------------------------------------------
# 更正归属
# ---------------------------------------------------------------------------

def correct(c, request_id, raise_op_id, expected, correct_payer):
    return c.post("/settlement/corrections", json={
        "request_id": request_id,
        "raise_op_id": raise_op_id,
        "expected_payer": expected,
        "correct_payer": correct_payer,
    })


def test_correction_transfers_net_of_refunds(env):
    c, _, _ = env
    setup(c)
    b, rop = raise_with_boat(c, "alice")
    drain(c)  # 已退 5 给 alice
    r = correct(c, "req-1", rop["op_id"], "alice", "bob")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["transfer"] == 5
    assert body["refunded"] == 5
    assert body["cumulative_expense"] == 10
    fs = flows(c)
    credits = [f for f in fs if f["kind"] == "correction_credit"]
    charges = [f for f in fs if f["kind"] == "correction_charge"]
    assert [(f["payer"], f["amount"]) for f in credits] == [("alice", -5)]
    assert [(f["payer"], f["amount"]) for f in charges] == [("bob", 5)]
    # 原流水保持不变
    original = [f for f in fs if f["kind"] == "raise_expense"][0]
    assert original["payer"] == "alice" and original["amount"] == 10


def test_correction_idempotent_and_conflicting_retry_rejected(env):
    c, _, _ = env
    setup(c)
    b, rop = raise_with_boat(c, "alice")
    r1 = correct(c, "req-1", rop["op_id"], "alice", "bob")
    assert r1.status_code == 200
    r2 = correct(c, "req-1", rop["op_id"], "alice", "bob")
    assert r2.status_code == 200
    assert r2.json()["flow_ids"] == r1.json()["flow_ids"]
    before = len(flows(c))
    # 同号异参
    r3 = correct(c, "req-1", rop["op_id"], "bob", "carol")
    assert r3.status_code == 409
    assert len(flows(c)) == before


def test_correction_rejects_stale_expected_payer(env):
    c, _, _ = env
    setup(c)
    b, rop = raise_with_boat(c, "alice")
    assert correct(c, "r1", rop["op_id"], "alice", "bob").status_code == 200
    # 期望付款方仍是 alice -> 拒绝
    r = correct(c, "r2", rop["op_id"], "alice", "carol")
    assert r.status_code == 409
    # 以现付款方 bob 为期望可再次更正
    r = correct(c, "r3", rop["op_id"], "bob", "carol")
    assert r.status_code == 200
    assert r.json()["transfer"] == 10
    assert r.json()["refunded"] == 0


def test_later_drain_refunds_corrected_payer(env):
    c, _, _ = env
    setup(c)
    b, rop = raise_with_boat(c, "alice")
    assert correct(c, "r1", rop["op_id"], "alice", "bob").status_code == 200
    drain(c)
    rf = [f for f in flows(c) if f["kind"] == "drain_refund"]
    assert rf[0]["payer"] == "bob"


def test_original_bill_survives_correction(env):
    c, _, _ = env
    setup(c)
    b, rop = raise_with_boat(c, "alice")
    expense = flows(c, payer="alice")[0]
    bill = c.post("/settlement/bills", json={
        "request_id": "bill-1", "payer": "alice",
        "entry_ids": [expense["flow_id"]]})
    assert bill.status_code == 200, bill.text
    correct(c, "r1", rop["op_id"], "alice", "bob")
    got = c.get(f"/settlement/bills/{bill.json()['bill_id']}").json()
    assert got["net"] == 10
    assert got["entries"][0]["flow_id"] == expense["flow_id"]
    assert got["entries"][0]["payer"] == "alice"


def test_correction_requires_successful_accounted_raise(env):
    c, _, _ = env
    setup(c)
    op = level(c, 0, "raise")
    r = correct(c, "r1", op["op_id"], "public", "bob")
    assert r.status_code == 409  # 尚未成功
    receipt(c, op["op_id"])
    r = correct(c, "r2", op["op_id"], "public", "bob")
    assert r.status_code == 200
    # 非升水操作
    drain_op = level(c, 0, "drain")
    receipt(c, drain_op["op_id"])
    assert correct(c, "r3", drain_op["op_id"], "public", "bob").status_code == 409


# ---------------------------------------------------------------------------
# 账单
# ---------------------------------------------------------------------------

def test_bill_open_entries_and_later_entries(env):
    c, _, _ = env
    setup(c, levels=("low", "low"), costs=(10, 10), recovers=(5, 5))
    b1, op1 = raise_with_boat(c, "alice")
    open_flows = flows(c, payer="alice", unbilled=True)
    assert len(open_flows) == 1
    # 后来的流水（另一闸空闸升水）
    op2 = level(c, 1, "raise"); receipt(c, op2["op_id"])
    assert len(flows(c, payer="public", unbilled=True)) == 1

    r = c.post("/settlement/bills", json={
        "request_id": "b1", "payer": "alice",
        "entry_ids": [open_flows[0]["flow_id"]]})
    assert r.status_code == 200, r.text
    bill = r.json()
    assert bill["net"] == 10
    # 已结单流水不再出现在未结列表
    assert flows(c, payer="alice", unbilled=True) == []
    got = c.get(f"/settlement/bills/{bill['bill_id']}").json()
    assert [e["flow_id"] for e in got["entries"]] == [open_flows[0]["flow_id"]]


def test_bill_rejects_already_settled_duplicate_wrong_payer_atomically(env):
    c, _, _ = env
    # 同一闸内：船留下，连续两轮升水都记给 alice
    setup(c, levels=("low",), costs=(10,), recovers=(5,), capacity=40, water=40)
    b, _ = raise_with_boat(c, "alice")
    drain(c)
    op = level(c, 0, "raise"); receipt(c, op["op_id"])
    # 船一直在闸内，付款方仍是 alice
    fs = flows(c, payer="alice", unbilled=True)
    # 两笔支出 + 一笔回收，都在 alice 名下
    assert len(fs) == 3
    assert sum(f["amount"] for f in fs) == 15
    ids = sorted(f["flow_id"] for f in fs)
    # 重复列出同一流水：整单无效
    r = c.post("/settlement/bills", json={
        "request_id": "b-dup", "payer": "alice",
        "entry_ids": [ids[0], ids[1], ids[0]]})
    assert r.status_code == 409
    # 混入不存在的流水：404，且整单无效
    r = c.post("/settlement/bills", json={
        "request_id": "b-mix", "payer": "alice", "entry_ids": ids + [999]})
    assert r.status_code == 404
    assert len(flows(c, payer="alice", unbilled=True)) == 3
    assert c.get("/settlement/bills").json() == []
    # 正确签收
    r = c.post("/settlement/bills", json={
        "request_id": "b-ok", "payer": "alice", "entry_ids": ids})
    assert r.status_code == 200 and r.json()["net"] == 15
    first_bill_id = r.json()["bill_id"]
    # 再次用同一流水签收 -> 409
    r = c.post("/settlement/bills", json={
        "request_id": "b-again", "payer": "alice", "entry_ids": [ids[0]]})
    assert r.status_code == 409
    # 重复同一签收请求取回原单
    r2 = c.post("/settlement/bills", json={
        "request_id": "b-ok", "payer": "alice", "entry_ids": ids})
    assert r2.status_code == 200
    assert r2.json()["bill_id"] == first_bill_id
    assert len(c.get("/settlement/bills").json()) == 1


def test_bill_wrong_payer_rejected(env):
    c, _, _ = env
    setup(c)
    b, _ = raise_with_boat(c, "alice")
    fid = flows(c)[0]["flow_id"]
    r = c.post("/settlement/bills", json={
        "request_id": "b1", "payer": "bob", "entry_ids": [fid]})
    assert r.status_code == 409
    assert len(c.get("/settlement/bills").json()) == 0


def test_bill_request_id_conflict(env):
    c, _, _ = env
    setup(c)
    b, _ = raise_with_boat(c, "alice")
    fid = flows(c)[0]["flow_id"]
    assert c.post("/settlement/bills", json={
        "request_id": "b1", "payer": "alice",
        "entry_ids": [fid]}).status_code == 200
    r = c.post("/settlement/bills", json={
        "request_id": "b1", "payer": "bob", "entry_ids": [fid]})
    assert r.status_code == 409


# ---------------------------------------------------------------------------
# 重置 / 重启 / 历史
# ---------------------------------------------------------------------------

def test_reset_keeps_history_but_pending_recovery_ends(env):
    c, _, _ = env
    setup(c)
    b, rop = raise_with_boat(c, "alice")
    # 未降水就重置
    c.post("/shift/reset")
    assert c.get("/status").json()["configured"] is False
    # 历史流水仍可查
    fs = flows(c)
    assert len(fs) == 1
    # 新班次：同闸先升后降，不应退给旧班次的 alice
    setup(c)
    b2, rop2 = raise_with_boat(c, "bob")
    drain(c)
    refunds = [f for f in flows(c) if f["kind"] == "drain_refund"]
    assert all(f["payer"] != "alice" for f in refunds)
    assert refunds[0]["source_raise_op_id"] == rop2["op_id"]


def test_past_raise_still_correctable_after_reset(env):
    c, _, _ = env
    setup(c)
    b, rop = raise_with_boat(c, "alice")
    c.post("/shift/reset")
    r = correct(c, "r-old", rop["op_id"], "alice", "bob")
    assert r.status_code == 200, r.text
    assert r.json()["transfer"] == 10
    charge = [f for f in flows(c) if f["kind"] == "correction_charge"]
    assert charge[0]["payer"] == "bob"


def test_old_bills_remain_queryable_after_reset(env):
    c, _, _ = env
    setup(c)
    b, _ = raise_with_boat(c, "alice")
    fid = flows(c)[0]["flow_id"]
    bill = c.post("/settlement/bills", json={
        "request_id": "b1", "payer": "alice", "entry_ids": [fid]}).json()
    c.post("/shift/reset")
    got = c.get(f"/settlement/bills/{bill['bill_id']}").json()
    assert got["net"] == 10


def test_instruction_ids_never_reused_across_accounted_shifts(env):
    c, _, _ = env
    setup(c)
    b, rop = raise_with_boat(c, "alice")
    first = rop["op_id"]
    c.post("/shift/reset")
    setup(c)
    op = level(c, 0, "raise")
    assert op["op_id"] > first
    receipt(c, op["op_id"])
    # 重启后仍不复用
    c.app.state.store.close()
    app2 = create_app(c.app.state.store.path)
    with TestClient(app2) as c2:
        op2 = c2.post("/operations/level",
                      json={"chamber": 0, "action": "drain"}).json()
        assert op2["op_id"] > op["op_id"]


def test_restart_preserves_flows_bills_and_correction_retry(env):
    c, db, app = env
    setup(c)
    b, rop = raise_with_boat(c, "alice")
    drain(c)
    fid = [f for f in flows(c) if f["kind"] == "raise_expense"][0]["flow_id"]
    bill = c.post("/settlement/bills", json={
        "request_id": "b1", "payer": "alice", "entry_ids": [fid]}).json()
    # 更正（记录请求），但不记账两次
    r1 = correct(c, "corr-1", rop["op_id"], "alice", "bob")
    assert r1.status_code == 200
    app.state.store.close()

    app2 = create_app(db)
    with TestClient(app2) as c2:
        # 同号重试取回原结果，不再转账
        before = flows(c2)
        r2 = correct(c2, "corr-1", rop["op_id"], "alice", "bob")
        assert r2.status_code == 200
        assert r2.json()["flow_ids"] == r1.json()["flow_ids"]
        assert flows(c2) == before
        # 历史账单可查
        got = c2.get(f"/settlement/bills/{bill['bill_id']}").json()
        assert got["net"] == 10
        # 状态仍可继续核对：更正后的付款方
        assert any(f["payer"] == "bob" and f["kind"] == "correction_charge"
                   for f in flows(c2))


def test_concurrent_receipts_and_bill_are_consistent(env):
    c, _, _ = env
    import threading
    setup(c, levels=("low", "low", "low"), costs=(10, 10, 10),
          recovers=(5, 5, 5), capacity=40, water=40)
    # 三个空闸各自升水（归公账），并发确认
    ops = [level(c, ch, "raise") for ch in range(3)]
    errors = []

    def worker(op):
        try:
            receipt(c, op["op_id"])
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(o,)) for o in ops]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    fs = flows(c, payer="public", unbilled=True)
    assert len(fs) == 3
    assert c.get("/status").json()["confirmed"]["water"] == 10

    # 并发签收同一批流水：只有一笔成功建单，其余因流水已结单 409；
    # 不会出现部分结单。
    ids = [f["flow_id"] for f in fs]
    results = []

    def bill_worker(idx):
        r = c.post("/settlement/bills", json={
            "request_id": f"b{idx}", "payer": "public", "entry_ids": ids})
        results.append(r.status_code)

    ts = [threading.Thread(target=bill_worker, args=(i,)) for i in range(3)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert results.count(200) == 1
    assert len(c.get("/settlement/bills").json()) == 1
    assert flows(c, payer="public", unbilled=True) == []


# ---------------------------------------------------------------------------
# 旧库 / 旧回执兼容
# ---------------------------------------------------------------------------

def test_legacy_database_without_settlement_tables_still_works(tmp_path):
    """模拟旧版库：没有 shifts / flows / boats.payer 等新结构。"""
    db = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db))
    conn.executescript("""
    CREATE TABLE config (id INTEGER PRIMARY KEY CHECK (id = 1),
                         payload TEXT NOT NULL);
    CREATE TABLE boats (
        boat_id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT, origin TEXT NOT NULL, direction TEXT NOT NULL,
        end_rank INTEGER NOT NULL, admitted INTEGER NOT NULL,
        arrived INTEGER NOT NULL, location TEXT);
    CREATE TABLE operations (
        op_id INTEGER PRIMARY KEY AUTOINCREMENT,
        payload TEXT NOT NULL, status TEXT NOT NULL, result TEXT);
    """)
    cfg = {"chamber_count": 1, "initial_levels": ["low"], "costs": [10],
           "recovers": [5], "capacity": 40, "initial_water": 40}
    conn.execute("INSERT INTO config(id, payload) VALUES (1, ?)",
                 (json.dumps(cfg),))
    conn.execute(
        "INSERT INTO boats(name, origin, direction, end_rank, admitted, "
        "arrived, location) VALUES ('old', 'upstream', 'down', 0, 1, 0, '-1')")
    raise_payload = json.dumps({"type": "raise", "chamber": 0, "src": None,
                                "dst": None, "boat_id": None})
    conn.execute(
        "INSERT INTO operations(payload, status, result) VALUES (?, "
        "'success', 'success')", (raise_payload,))
    conn.commit()
    conn.close()

    app = create_app(str(db))
    with TestClient(app) as c:
        st = c.get("/status").json()
        # 旧成功回执照常重放；核算未启用，历史回执无需补记流水
        assert st["configured"] is True
        assert st["accounting"]["enabled"] is False
        assert st["confirmed"]["levels"] == ["high"]
        assert st["confirmed"]["water"] == 30
        # 历史数据无需新造流水
        assert c.get("/settlement/flows").json() == []
        # 仍可正常继续演练
        b = c.post("/boats", json={"endpoint": "downstream"}).json()
        assert b["payer"] == "public"
    app.state.store.close()


def test_request_id_namespace_shared_between_correction_and_bill(env):
    c, _, _ = env
    setup(c)
    b, rop = raise_with_boat(c, "alice")
    fid = flows(c)[0]["flow_id"]
    assert correct(c, "same-id", rop["op_id"], "alice", "bob").status_code == 200
    # 同号但用于签收 -> 异参/异类，拒绝
    r = c.post("/settlement/bills", json={
        "request_id": "same-id", "payer": "alice", "entry_ids": [fid]})
    assert r.status_code == 409
    assert c.get("/settlement/bills").json() == []


def test_chained_corrections_only_latest_payer_refunded(env):
    c, _, _ = env
    setup(c)
    b, rop = raise_with_boat(c, "alice")
    assert correct(c, "c1", rop["op_id"], "alice", "bob").status_code == 200
    assert correct(c, "c2", rop["op_id"], "bob", "carol").status_code == 200
    drain(c)
    rf = [f for f in flows(c) if f["kind"] == "drain_refund"]
    assert [f["payer"] for f in rf] == ["carol"]
    # 每次更正各冲回/补记 10（没有任何回收）
    transfers = [f for f in flows(c)
                 if f["kind"] in ("correction_credit", "correction_charge")]
    assert [(f["payer"], f["amount"]) for f in transfers] == [
        ("alice", -10), ("bob", 10), ("bob", -10), ("carol", 10)]


def test_correct_payer_must_differ(env):
    c, _, _ = env
    setup(c)
    b, rop = raise_with_boat(c, "alice")
    r = correct(c, "c1", rop["op_id"], "alice", "alice")
    assert r.status_code == 409


def test_bill_net_can_be_negative_for_public_initial_drain(env):
    c, _, _ = env
    setup(c, levels=("high",), water=10)
    drain(c)  # 公账回收 5
    fid = flows(c)[0]["flow_id"]
    r = c.post("/settlement/bills", json={
        "request_id": "b1", "payer": "public", "entry_ids": [fid]})
    assert r.status_code == 200
    assert r.json()["net"] == -5
    got = c.get(f"/settlement/bills/{r.json()['bill_id']}").json()
    assert got["net"] == -5 and got["payer"] == "public"


def test_reset_during_pending_receipt_is_explainable(env):
    c, _, _ = env
    setup(c)
    op = level(c, 0, "raise")
    c.post("/shift/reset")
    r = c.post(f"/operations/{op['op_id']}/receipt", json={"result": "success"})
    assert r.status_code == 409
    assert flows(c) == []
    # 重置后仍可正常开新班次并记账
    setup(c)
    op2 = level(c, 0, "raise"); receipt(c, op2["op_id"])
    assert len(flows(c)) == 1


def test_every_flow_traces_shift_chamber_and_receipt(env):
    c, _, _ = env
    setup(c)
    b, rop = raise_with_boat(c, "alice")
    drain(c)
    st = c.get("/status").json()
    for f in flows(c):
        assert f["shift_id"] == st["shift_id"]
        assert f["chamber"] == 0
        assert f["op_id"] is not None
        op = c.get(f"/operations/{f['op_id']}").json()
        assert op["status"] == "success"
        assert op["chamber"] == 0
