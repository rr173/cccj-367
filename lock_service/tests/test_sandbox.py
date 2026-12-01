"""盲演沙盘的端到端测试。

覆盖：冻结原子性与剧本校验、同一考题反复开设独立沙盘、沙盘隔离
（操作/值守/回执互不影响、正式班次不受影响、点数结算只在正式班次）、
回执按指令下发先后在整拍内顺序生效、默认成功回执、动态计次、推进
幂等与并发串行、重启后接着操作且已送达回执不重复生效、分闸值守沙盘。
"""
from __future__ import annotations

import sqlite3
import threading

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


COACH = {"X-Operator": "coach"}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCK_INSTRUCTORS", "coach")
    db = tmp_path / "locks.db"
    app = create_app(str(db))
    with TestClient(app) as c:
        yield c, str(db), app
    try:
        app.state.sandbox_manager.close()
        app.state.store.close()
    except sqlite3.ProgrammingError:
        pass


def setup_live(c, n=1, *, duty=False, operators=None, chamber_operators=None,
               levels=None, accounting=False):
    body = {
        "chamber_count": n,
        "initial_levels": list(levels or ["low"] * n),
        "costs": [10] * n,
        "recovers": [5] * n,
        "capacity": 40,
        "initial_water": 40,
        "accounting_enabled": accounting,
    }
    if duty:
        body["duty_enabled"] = True
        body["operators"] = list(operators or ("alice", "bob"))
        body["chamber_operators"] = list(
            chamber_operators or ("alice", "bob"))
    r = c.post("/shift/setup", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def boat_admit(c, endpoint="upstream"):
    b = c.post("/boats", json={"endpoint": endpoint}).json()
    r = c.post("/admissions", json={"boat_id": b["id"]})
    assert r.status_code == 200, r.text
    return b


def freeze(c, script=None, name=None):
    body = {"script": script or {}}
    if name is not None:
        body["name"] = name
    r = c.post("/exams", headers=COACH, json=body)
    assert r.status_code == 200, r.text
    return r.json()


def open_sb(c, exam_id, operators=("team1",), name=None):
    body = {"exam_id": exam_id, "operators": list(operators)}
    if name is not None:
        body["name"] = name
    r = c.post("/sandboxes", headers=COACH, json=body)
    assert r.status_code == 200, r.text
    return r.json()


def advance(c, sid, request_id, expect=200):
    r = c.post(f"/sandboxes/{sid}/advance", headers=COACH,
               json={"request_id": request_id})
    assert r.status_code == expect, r.text
    return r.json()


def H(who):
    return {"X-Operator": who}


# ---------------------------------------------------------------------------
# 教练身份与冻结校验
# ---------------------------------------------------------------------------
def test_instructor_configured_by_deployment(env):
    c, _, _ = env
    # 无身份 / 非教练均被拒
    r = c.get("/exams")
    assert r.status_code == 403
    r = c.get("/exams", headers=H("nobody"))
    assert r.status_code == 403
    setup_live(c)
    assert c.post("/exams", headers=H("nobody"), json={}).status_code == 403
    assert c.get("/exams", headers=COACH).status_code == 200


def test_freeze_requires_configured_shift(env):
    c, _, _ = env
    r = c.post("/exams", headers=COACH, json={})
    assert r.status_code == 409


def test_freeze_captures_one_consistent_scene(env):
    c, _, _ = env
    setup_live(c, n=2)
    b = boat_admit(c)
    op = c.post("/operations/move",
                json={"src": -1, "dst": 0, "boat_id": b["id"]}).json()
    exam = freeze(c, name="考题甲")
    fr = exam["frozen"]
    assert fr["config"]["chamber_count"] == 2
    assert fr["confirmed"]["levels"] == ["low", "low"]
    assert fr["confirmed"]["water"] == 40
    assert fr["pending_op_ids"] == [op["op_id"]]
    pending = fr["pending_operations"]
    assert [p["op_id"] for p in pending] == [op["op_id"]]
    assert pending[0]["boat_id"] == b["id"]
    frozen_boat = next(x for x in fr["boats"] if x["id"] == b["id"])
    assert frozen_boat["admitted"] is True and frozen_boat["arrived"] is False


def test_freeze_rejects_unknown_pending_op(env):
    c, _, _ = env
    setup_live(c)
    r = c.post("/exams", headers=COACH, json={"script": {"pending_receipts": [
        {"op_id": 999, "receipt_tick": 1, "result": "success"}]}})
    assert r.status_code == 409 and "not a pending" in r.json()["error"]


def test_freeze_rejects_duplicate_pending_arrangement(env):
    c, _, _ = env
    setup_live(c)
    b = boat_admit(c)
    op = c.post("/operations/move",
                json={"src": -1, "dst": 0, "boat_id": b["id"]}).json()
    r = c.post("/exams", headers=COACH, json={"script": {
        "pending_receipts": [
            {"op_id": op["op_id"], "receipt_tick": 1, "result": "success"},
            {"op_id": op["op_id"], "receipt_tick": 2, "result": "failure"}]}})
    assert r.status_code == 409 and "duplicate" in r.json()["error"]


def test_freeze_rejects_non_positive_tick(env):
    c, _, _ = env
    setup_live(c)
    b = boat_admit(c)
    op = c.post("/operations/move",
                json={"src": -1, "dst": 0, "boat_id": b["id"]}).json()
    r = c.post("/exams", headers=COACH, json={"script": {"pending_receipts": [
        {"op_id": op["op_id"], "receipt_tick": 0, "result": "success"}]}})
    assert r.status_code == 422


def test_freeze_rejects_duplicate_dynamic_arrangement(env):
    c, _, _ = env
    setup_live(c)
    r = c.post("/exams", headers=COACH, json={"script": {
        "dynamic_receipts": [
            {"kind": "level", "action": "raise", "chamber": 0,
             "occurrence": 1, "delay": 1, "result": "success"},
            {"kind": "level", "action": "raise", "chamber": 0,
             "occurrence": 1, "delay": 2, "result": "failure"}]}})
    assert r.status_code == 409 and "duplicate" in r.json()["error"]


def test_freeze_rejects_bad_dynamic_rule_shape(env):
    c, _, _ = env
    setup_live(c)
    # delay 必须为正整数（dict 不做结构校验，由服务端统一 409 拒绝）
    r = c.post("/exams", headers=COACH, json={"script": {
        "dynamic_receipts": [
            {"kind": "move", "src": 0, "dst": 1, "occurrence": 1,
             "delay": 0, "result": "success"}]}})
    assert r.status_code == 409 and "positive integer" in r.json()["error"]
    # 缺 delay 字段同样 409
    r = c.post("/exams", headers=COACH, json={"script": {
        "dynamic_receipts": [
            {"kind": "move", "src": 0, "dst": 1, "occurrence": 1,
             "result": "success"}]}})
    assert r.status_code == 409
    # 未知 kind（结构通过后由服务端按 kind 校验，409）
    r = c.post("/exams", headers=COACH, json={"script": {
        "dynamic_receipts": [
            {"kind": "teleport", "occurrence": 1, "delay": 1,
             "result": "success"}]}})
    assert r.status_code == 409
    # move 的 src==dst
    r = c.post("/exams", headers=COACH, json={"script": {
        "dynamic_receipts": [
            {"kind": "move", "src": 0, "dst": 0, "occurrence": 1,
             "delay": 1, "result": "success"}]}})
    assert r.status_code == 409


# ---------------------------------------------------------------------------
# 同一考题反复开设独立沙盘，且不依赖正式班次继续/重置
# ---------------------------------------------------------------------------
def test_reopen_same_exam_after_live_shift_reset(env):
    c, _, _ = env
    setup_live(c)
    b = boat_admit(c)
    op = c.post("/operations/move",
                json={"src": -1, "dst": 0, "boat_id": b["id"]}).json()
    exam = freeze(c, {"pending_receipts": [
        {"op_id": op["op_id"], "receipt_tick": 1, "result": "failure"}]})
    s1 = open_sb(c, exam["exam_id"], ("team1",), "沙盘一")
    # 正式班次继续：把未决指令回执掉，然后重置
    c.post(f"/operations/{op['op_id']}/receipt", json={"result": "success"})
    c.post("/shift/reset")
    # 考题仍可继续开设新沙盘，且从第 0 拍、冻结现场开始
    s2 = open_sb(c, exam["exam_id"], ("team2",), "沙盘二")
    assert s2["sandbox_id"] != s1["sandbox_id"]
    assert s2["tick"] == 0
    st = c.get(f"/sandboxes/{s2['sandbox_id']}/status",
               headers=H("team2")).json()
    assert st["tick"] == 0
    assert [o["op_id"] for o in st["pending_operations"]] == [op["op_id"]]
    # 船位、队列随冻结现场恢复
    assert st["confirmed"]["chambers"] == [None]
    assert st["next_at_endpoint"]["upstream"] is None


def test_sandboxes_are_isolated(env):
    c, _, _ = env
    setup_live(c, n=2)
    b = boat_admit(c)
    op = c.post("/operations/move",
                json={"src": -1, "dst": 0, "boat_id": b["id"]}).json()
    exam = freeze(c, {"pending_receipts": [
        {"op_id": op["op_id"], "receipt_tick": 1, "result": "failure"}]})
    s1 = open_sb(c, exam["exam_id"], ("team1",))["sandbox_id"]
    s2 = open_sb(c, exam["exam_id"], ("team2",))["sandbox_id"]

    # 沙盘1：先推进让失败落定，再登记/接纳新船
    advance(c, s1, "t1-1")
    nb = c.post(f"/sandboxes/{s1}/boats", headers=H("team1"),
                json={"endpoint": "downstream"}).json()
    r = c.post(f"/sandboxes/{s1}/admissions", headers=H("team1"),
               json={"boat_id": nb["id"]})
    assert r.status_code == 200
    st1 = c.get(f"/sandboxes/{s1}/status", headers=H("team1")).json()
    assert st1["tick"] == 1
    assert any(x["boat_id"] == nb["id"] for x in st1["boats"])

    # 沙盘2：完全独立，仍在第 0 拍，没有那条新船，未决指令仍未决
    st2 = c.get(f"/sandboxes/{s2}/status", headers=H("team2")).json()
    assert st2["tick"] == 0
    assert all(x["boat_id"] != nb["id"] for x in st2["boats"])
    assert len(st2["pending_operations"]) == 1

    # 参演身份互不可进入对方沙盘
    assert c.get(f"/sandboxes/{s1}/status",
                 headers=H("team2")).status_code == 403
    assert c.get(f"/sandboxes/{s2}/status",
                 headers=H("team1")).status_code == 403

    # 正式班次没有沙盘里登记的船，未决指令仍未决
    live = c.get("/status").json()
    assert all(x["boat_id"] != nb["id"] for x in live["boats"])
    assert [o["op_id"] for o in live["pending_operations"]] == [op["op_id"]]


def test_sandbox_operations_do_not_touch_live_settlement(env):
    c, _, _ = env
    # 正式班次启用核算（2 闸，避免沙盘动作占住唯一闸室挡住正式班次下发）
    setup_live(c, n=2, accounting=True)
    b = boat_admit(c)
    op = c.post("/operations/move",
                json={"src": -1, "dst": 0, "boat_id": b["id"]}).json()
    exam = freeze(c, {"pending_receipts": [
        {"op_id": op["op_id"], "receipt_tick": 1, "result": "success"}]})
    sid = open_sb(c, exam["exam_id"], ("team1",))["sandbox_id"]
    advance(c, sid, "g1")
    # 沙盘里再升水并成功（默认下一拍成功）
    rop = c.post(f"/sandboxes/{sid}/operations/level", headers=H("team1"),
                 json={"chamber": 0, "action": "raise"}).json()
    advance(c, sid, "g2")
    st = c.get(f"/sandboxes/{sid}/status", headers=H("team1")).json()
    assert st["accounting"]["enabled"] is False
    # 正式班次没有任何结算流水（沙盘动作不记账）
    assert c.get("/settlement/flows").json() == []
    # 正式班次自己在闸1升水仍正常记账（不与沙盘共享任何状态）
    live_raise = c.post("/operations/level",
                        json={"chamber": 1, "action": "raise"}).json()
    assert live_raise.get("op_id"), live_raise
    c.post(f"/operations/{live_raise['op_id']}/receipt",
           json={"result": "success"})
    flows = c.get("/settlement/flows").json()
    assert len(flows) == 1 and flows[0]["op_id"] == live_raise["op_id"]
    # 沙盘与正式班次是独立库：沙盘升水指令在沙盘内已成功，但正式班次的
    # 结算流水里只有正式班次自己那一条，沙盘动作不产生任何点数流水
    sb_op = c.get(f"/sandboxes/{sid}/operations/{rop['op_id']}",
                  headers=H("team1")).json()
    assert sb_op["status"] == "success"
    assert {f["op_id"] for f in flows} == {live_raise["op_id"]}


# ---------------------------------------------------------------------------
# 回执：默认成功、动态规则、计次与顺序
# ---------------------------------------------------------------------------
def test_unarranged_instruction_succeeds_next_tick(env):
    c, _, _ = env
    setup_live(c)
    exam = freeze(c)
    sid = open_sb(c, exam["exam_id"], ("team1",))["sandbox_id"]
    rop = c.post(f"/sandboxes/{sid}/operations/level", headers=H("team1"),
                 json={"chamber": 0, "action": "raise"}).json()
    # 下发当拍不送达
    assert c.get(f"/sandboxes/{sid}/receipts",
                 headers=H("team1")).json() == []
    adv = advance(c, sid, "g1")
    assert [r["op_id"] for r in adv["receipts"]] == [rop["op_id"]]
    assert adv["receipts"][0]["result"] == "success"
    st = c.get(f"/sandboxes/{sid}/status", headers=H("team1")).json()
    assert st["confirmed"]["levels"] == ["high"]
    assert st["confirmed"]["water"] == 30


def test_dynamic_rule_counter_per_sandbox_and_occurrence(env):
    c, _, _ = env
    setup_live(c)
    exam = freeze(c, {"dynamic_receipts": [
        {"kind": "level", "action": "raise", "chamber": 0,
         "occurrence": 1, "delay": 1, "result": "failure"},
        {"kind": "level", "action": "raise", "chamber": 0,
         "occurrence": 2, "delay": 1, "result": "success"}]})
    s1 = open_sb(c, exam["exam_id"], ("team1",))["sandbox_id"]
    s2 = open_sb(c, exam["exam_id"], ("team2",))["sandbox_id"]

    def first_raise(sandbox, who):
        op = c.post(f"/sandboxes/{sandbox}/operations/level",
                    headers=H(who),
                    json={"chamber": 0, "action": "raise"}).json()
        adv = advance(c, sandbox, f"{who}-1")
        return op, adv

    op1, adv1 = first_raise(s1, "team1")
    assert adv1["receipts"][0]["result"] == "failure"
    # 第二次实际下发才命中 occurrence=2
    op2 = c.post(f"/sandboxes/{s1}/operations/level", headers=H("team1"),
                 json={"chamber": 0, "action": "raise"}).json()
    adv2 = advance(c, s1, "team1-2")
    assert adv2["receipts"][0]["op_id"] == op2["op_id"]
    assert adv2["receipts"][0]["result"] == "success"

    # 沙盘2独立计次：它的第一次升水同样命中 occurrence=1（失败）
    _, adv_b = first_raise(s2, "team2")
    assert adv_b["receipts"][0]["result"] == "failure"


def test_level_rules_distinguish_action_and_chamber(env):
    c, _, _ = env
    setup_live(c, n=2, levels=("high", "low"))
    exam = freeze(c, {"dynamic_receipts": [
        {"kind": "level", "action": "drain", "chamber": 0,
         "occurrence": 1, "delay": 1, "result": "failure"},
        {"kind": "level", "action": "raise", "chamber": 1,
         "occurrence": 1, "delay": 1, "result": "failure"}]})
    sid = open_sb(c, exam["exam_id"], ("team1",))["sandbox_id"]
    # 闸0降水：命中失败
    drain = c.post(f"/sandboxes/{sid}/operations/level", headers=H("team1"),
                   json={"chamber": 0, "action": "drain"}).json()
    # 闸1升水：命中失败
    raise1 = c.post(f"/sandboxes/{sid}/operations/level", headers=H("team1"),
                    json={"chamber": 1, "action": "raise"}).json()
    adv = advance(c, sid, "g1")
    results = {r["op_id"]: r["result"] for r in adv["receipts"]}
    assert results == {drain["op_id"]: "failure", raise1["op_id"]: "failure"}
    # 闸0升水没有安排：默认成功。闸0仍为高位（降水失败），先补一次降水
    # （第 2 次该动作，无安排，默认成功）把闸0降回低位
    drain2 = c.post(f"/sandboxes/{sid}/operations/level", headers=H("team1"),
                    json={"chamber": 0, "action": "drain"}).json()
    adv = advance(c, sid, "g2")
    assert adv["receipts"][0]["op_id"] == drain2["op_id"]
    assert adv["receipts"][0]["result"] == "success"
    raise0 = c.post(f"/sandboxes/{sid}/operations/level", headers=H("team1"),
                    json={"chamber": 0, "action": "raise"}).json()
    adv = advance(c, sid, "g3")
    assert adv["receipts"][0]["op_id"] == raise0["op_id"]
    assert adv["receipts"][0]["result"] == "success"


def test_move_rules_distinguish_src_dst(env):
    c, _, _ = env
    setup_live(c, n=2)
    b = boat_admit(c)
    # 入闸（-1->0）第一次失败
    exam = freeze(c, {"dynamic_receipts": [
        {"kind": "move", "src": -1, "dst": 0, "occurrence": 1,
         "delay": 1, "result": "failure"}]})
    sid = open_sb(c, exam["exam_id"], ("team1",))["sandbox_id"]
    m1 = c.post(f"/sandboxes/{sid}/operations/move", headers=H("team1"),
                json={"src": -1, "dst": 0, "boat_id": b["id"]}).json()
    adv = advance(c, sid, "g1")
    assert adv["receipts"][0]["op_id"] == m1["op_id"]
    assert adv["receipts"][0]["result"] == "failure"
    # 重发同动作：第 2 次实际下发，无安排 -> 默认成功
    m2 = c.post(f"/sandboxes/{sid}/operations/move", headers=H("team1"),
                json={"src": -1, "dst": 0, "boat_id": b["id"]}).json()
    adv = advance(c, sid, "g2")
    assert adv["receipts"][0]["op_id"] == m2["op_id"]
    assert adv["receipts"][0]["result"] == "success"
    st = c.get(f"/sandboxes/{sid}/status", headers=H("team1")).json()
    assert st["confirmed"]["chambers"][0] == b["id"]


def test_receipts_within_a_tick_apply_in_issue_order(env):
    c, _, _ = env
    setup_live(c, n=2)
    b = boat_admit(c)
    # 冻结两条互不占同闸的未决指令：入闸占闸0、闸1升水
    move_in = c.post("/operations/move",
                     json={"src": -1, "dst": 0,
                           "boat_id": b["id"]}).json()
    raise1 = c.post("/operations/level",
                    json={"chamber": 1, "action": "raise"}).json()
    # 两条都安排在第 1 拍回执；下发先后为 move_in(op 号小) -> raise1
    exam = freeze(c, {"pending_receipts": [
        {"op_id": move_in["op_id"], "receipt_tick": 1, "result": "success"},
        {"op_id": raise1["op_id"], "receipt_tick": 1, "result": "success"}]})
    sid = open_sb(c, exam["exam_id"], ("team1",))["sandbox_id"]
    adv = advance(c, sid, "g1")
    ids = [r["op_id"] for r in adv["receipts"]]
    # 同一拍内按指令下发先后（op_id 单调）生效
    assert ids == sorted(ids)
    assert ids == [move_in["op_id"], raise1["op_id"]]
    st = c.get(f"/sandboxes/{sid}/status", headers=H("team1")).json()
    assert st["confirmed"]["chambers"][0] == b["id"]
    assert st["confirmed"]["levels"][1] == "high"
    assert st["confirmed"]["water"] == 30
    # 已送达回执列表同样按送达顺序
    receipts = c.get(f"/sandboxes/{sid}/receipts",
                     headers=H("team1")).json()
    assert [r["op_id"] for r in receipts] == ids


def test_failure_receipt_changes_nothing(env):
    c, _, _ = env
    setup_live(c)
    b = boat_admit(c)
    op = c.post("/operations/move",
                json={"src": -1, "dst": 0, "boat_id": b["id"]}).json()
    exam = freeze(c, {"pending_receipts": [
        {"op_id": op["op_id"], "receipt_tick": 1, "result": "failure"}]})
    sid = open_sb(c, exam["exam_id"], ("team1",))["sandbox_id"]
    advance(c, sid, "g1")
    st = c.get(f"/sandboxes/{sid}/status", headers=H("team1")).json()
    assert st["confirmed"]["chambers"] == [None]
    assert st["pending_operations"] == []
    # 失败后可以重新下发同一入闸动作
    again = c.post(f"/sandboxes/{sid}/operations/move", headers=H("team1"),
                   json={"src": -1, "dst": 0, "boat_id": b["id"]})
    assert again.status_code == 200


def test_participant_cannot_see_undelivered_schedule(env):
    c, _, _ = env
    setup_live(c)
    exam = freeze(c, {"dynamic_receipts": [
        {"kind": "level", "action": "raise", "chamber": 0,
         "occurrence": 1, "delay": 3, "result": "failure"}]})
    sid = open_sb(c, exam["exam_id"], ("team1",))["sandbox_id"]
    c.post(f"/sandboxes/{sid}/operations/level", headers=H("team1"),
           json={"chamber": 0, "action": "raise"})
    # 参演视图：只有状态与（空的）已送达回执，读不到排期
    assert c.get(f"/sandboxes/{sid}/receipts",
                 headers=H("team1")).json() == []
    # 教练视图能看到未送达排期
    coach = c.get(f"/sandboxes/{sid}", headers=COACH).json()
    assert any(row["delivered"] == 0 for row in coach["schedule"])
    # 延迟 3 拍：第 1、2 拍都不送达
    advance(c, sid, "g1")
    advance(c, sid, "g2")
    assert c.get(f"/sandboxes/{sid}/receipts",
                 headers=H("team1")).json() == []
    adv = advance(c, sid, "g3")
    assert adv["receipts"][0]["result"] == "failure"


# ---------------------------------------------------------------------------
# 推进幂等、并发与查询原子性
# ---------------------------------------------------------------------------
def test_advance_idempotent_with_same_request_id(env):
    c, _, _ = env
    setup_live(c)
    b = boat_admit(c)
    op = c.post("/operations/move",
                json={"src": -1, "dst": 0, "boat_id": b["id"]}).json()
    exam = freeze(c, {"pending_receipts": [
        {"op_id": op["op_id"], "receipt_tick": 1, "result": "success"}]})
    sid = open_sb(c, exam["exam_id"], ("team1",))["sandbox_id"]
    first = advance(c, sid, "dup-1")
    second = advance(c, sid, "dup-1")
    assert first == second
    # 已送达回执只生效一次：回执列表只有 1 条，拍次仍为 1
    receipts = c.get(f"/sandboxes/{sid}/receipts",
                     headers=H("team1")).json()
    assert len(receipts) == 1
    assert c.get(f"/sandboxes/{sid}/status",
                 headers=H("team1")).json()["tick"] == 1
    # 不同编号才推进下一拍
    third = advance(c, sid, "dup-2")
    assert third["tick"] == 2 and third["receipts"] == []


def test_concurrent_advance_and_issue_are_serialized(env):
    c, _, _ = env
    setup_live(c)
    exam = freeze(c)
    sid = open_sb(c, exam["exam_id"], ("team1",))["sandbox_id"]
    errors = []

    def do_advance(i):
        try:
            r = c.post(f"/sandboxes/{sid}/advance", headers=COACH,
                       json={"request_id": f"adv-{i}"})
            assert r.status_code == 200
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def do_issue(i):
        try:
            r = c.post(f"/sandboxes/{sid}/operations/level",
                       headers=H("team1"),
                       json={"chamber": 0, "action": "raise"})
            # 占闸冲突是合法串行结果，只记录非冲突错误
            if r.status_code not in (200, 409):
                errors.append(AssertionError(r.text))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = []
    for i in range(4):
        threads.append(threading.Thread(target=do_advance, args=(i,)))
        threads.append(threading.Thread(target=do_issue, args=(i,)))
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    st = c.get(f"/sandboxes/{sid}/status", headers=H("team1")).json()
    # 4 次推进必然把拍次带到 4；派发按其在锁内的位置归入相应拍次
    assert st["tick"] == 4
    # 每条已下发指令的回执拍次严格晚于其下发拍次（派发与推进串行生效）
    schedule = c.get(f"/sandboxes/{sid}", headers=COACH).json()["schedule"]
    for row in schedule:
        assert row["due_tick"] > row["issue_tick"]
    # 再补一拍，任何在第 4 拍前下发的默认回执都已送达，无残留未决
    advance(c, sid, "adv-flush")
    st = c.get(f"/sandboxes/{sid}/status", headers=H("team1")).json()
    assert st["pending_operations"] == []


# ---------------------------------------------------------------------------
# 重启持久化
# ---------------------------------------------------------------------------
def test_restart_resumes_sandbox_and_keeps_receipts_effective_once(env):
    c, db, app = env
    setup_live(c, n=2)
    b = boat_admit(c)
    move_in = c.post("/operations/move",
                     json={"src": -1, "dst": 0,
                           "boat_id": b["id"]}).json()
    raise1 = c.post("/operations/level",
                    json={"chamber": 1, "action": "raise"}).json()
    exam = freeze(c, {"pending_receipts": [
        {"op_id": move_in["op_id"], "receipt_tick": 1, "result": "success"},
        {"op_id": raise1["op_id"], "receipt_tick": 2, "result": "success"}]})
    sid = open_sb(c, exam["exam_id"], ("team1",))["sandbox_id"]
    advance(c, sid, "g1")
    app.state.sandbox_manager.close()
    app.state.store.close()

    app2 = create_app(db)
    with TestClient(app2) as c2:
        st = c2.get(f"/sandboxes/{sid}/status",
                    headers=H("team1")).json()
        assert st["tick"] == 1
        assert st["confirmed"]["chambers"][0] == b["id"]
        assert st["confirmed"]["levels"][1] == "low"  # 闸1升水尚未送达
        # 同号重送：取回原推进结果，已送达回执不再次生效
        replay = c2.post(f"/sandboxes/{sid}/advance", headers=COACH,
                         json={"request_id": "g1"}).json()
        assert replay["tick"] == 1 and len(replay["receipts"]) == 1
        assert len(c2.get(f"/sandboxes/{sid}/receipts",
                          headers=H("team1")).json()) == 1
        # 接着推进：第 2 拍送达闸1升水
        adv = c2.post(f"/sandboxes/{sid}/advance", headers=COACH,
                      json={"request_id": "g2"}).json()
        assert [r["op_id"] for r in adv["receipts"]] == [raise1["op_id"]]
        st = c2.get(f"/sandboxes/{sid}/status",
                    headers=H("team1")).json()
        assert st["confirmed"]["levels"][1] == "high"
        assert st["confirmed"]["water"] == 30
        # 新指令编号在沙盘原序列之后延续
        rop = c2.post(f"/sandboxes/{sid}/operations/level",
                      headers=H("team1"),
                      json={"chamber": 1, "action": "drain"}).json()
        assert rop["op_id"] > raise1["op_id"]
    app2.state.sandbox_manager.close()
    app2.state.store.close()


def test_restart_recovers_in_progress_advance(env, monkeypatch):
    c, db, app = env
    setup_live(c)
    b = boat_admit(c)
    op = c.post("/operations/move",
                json={"src": -1, "dst": 0, "boat_id": b["id"]}).json()
    exam = freeze(c, {"pending_receipts": [
        {"op_id": op["op_id"], "receipt_tick": 1, "result": "success"}]})
    sid = open_sb(c, exam["exam_id"], ("team1",))["sandbox_id"]
    rt = app.state.sandbox_manager._runtime(sid)
    # 直接构造一个停在 in_progress 的推进令牌（模拟推进中途崩溃）
    rt.store.record_advance_token("crashed", {
        "request_id": "crashed", "sandbox_id": sid, "from_tick": 0,
        "tick": 1, "receipts": [], "status": "in_progress"})
    app.state.sandbox_manager.close()
    app.state.store.close()

    app2 = create_app(db)
    with TestClient(app2) as c2:
        rt2 = app2.state.sandbox_manager._runtime(sid)
        rt2.recover_pending_advances()
        # 崩溃推进被补完：回执送达且只送达一次
        receipts = c2.get(f"/sandboxes/{sid}/receipts",
                          headers=H("team1")).json()
        assert len(receipts) == 1 and receipts[0]["op_id"] == op["op_id"]
        assert c2.get(f"/sandboxes/{sid}/status",
                      headers=H("team1")).json()["tick"] == 1
        # 同号再取，拿到补完后的完整结果
        again = c2.post(f"/sandboxes/{sid}/advance", headers=COACH,
                        json={"request_id": "crashed"}).json()
        assert again["status"] == "complete" and again["tick"] == 1
    app2.state.sandbox_manager.close()
    app2.state.store.close()


# ---------------------------------------------------------------------------
# 分闸值守沙盘：申请/签署/下发/交接与负责人随冻结进入沙盘
# ---------------------------------------------------------------------------
def test_duty_sandbox_freeze_and_full_flow(env):
    c, _, _ = env
    setup_live(c, n=2, duty=True,
               operators=("alice", "bob"),
               chamber_operators=("alice", "bob"))
    b = boat_admit(c)
    # 正式班次走值守流程下发一条未决入闸（alice 负责闸0）
    req = c.post("/duty/requests", headers=H("alice"),
                 json={"kind": "move", "src": -1, "dst": 0,
                       "boat_id": b["id"]}).json()
    c.post(f"/duty/requests/{req['req_id']}/signatures", headers=H("alice"))
    issued = c.post(f"/duty/requests/{req['req_id']}/issue",
                    headers=H("alice")).json()
    op_id = issued["op_id"]
    exam = freeze(c, {"pending_receipts": [
        {"op_id": op_id, "receipt_tick": 1, "result": "success"}]})
    # 冻结内容包含当前分工与未决指令回执负责人
    fr = exam["frozen"]
    assert fr["duty"]["enabled"] is True
    assert {a["chamber"]: a["operator"]
            for a in fr["duty"]["assignments"]} == {0: "alice", 1: "bob"}
    assert fr["pending_operations"][0]["receipt_owner"] == "alice"

    # 只允许冻结的登记值守员进入
    r = c.post("/sandboxes", headers=COACH,
               json={"exam_id": exam["exam_id"], "operators": ["carol"]})
    assert r.status_code == 409
    sid = open_sb(c, exam["exam_id"], ("alice", "bob"))["sandbox_id"]
    # 沙盘里直接下发接口被禁，必须走申请/签署/下发
    r = c.post(f"/sandboxes/{sid}/operations/level", headers=H("alice"),
               json={"chamber": 1, "action": "raise"})
    assert r.status_code == 409
    # 冻结未决指令的负责人仍是 alice，系统回执不要求手工操作
    advance(c, sid, "g1")
    st = c.get(f"/sandboxes/{sid}/status", headers=H("alice")).json()
    assert st["confirmed"]["chambers"][0] == b["id"]

    # 沙盘内新建申请并走完签署下发，回执由系统按默认规则送达
    req2 = c.post(f"/sandboxes/{sid}/duty/requests", headers=H("bob"),
                  json={"kind": "level", "chamber": 1,
                        "action": "raise"}).json()
    c.post(f"/sandboxes/{sid}/duty/requests/{req2['req_id']}/signatures",
           headers=H("bob"))
    issued2 = c.post(f"/sandboxes/{sid}/duty/requests/{req2['req_id']}/issue",
                     headers=H("bob")).json()
    assert issued2["effect"] == "issued"
    # 原下发人重发取回原指令，不产生新指令、不推进计次
    again = c.post(f"/sandboxes/{sid}/duty/requests/{req2['req_id']}/issue",
                   headers=H("bob")).json()
    assert again["effect"] == "already_issued"
    assert again["op_id"] == issued2["op_id"]
    adv = advance(c, sid, "g2")
    assert adv["receipts"][0]["op_id"] == issued2["op_id"]
    # 非负责人/非参演身份不能操作
    assert c.get(f"/sandboxes/{sid}/duty/status",
                 headers=H("carol")).status_code == 403


def test_duty_sandbox_handover_and_receipt_owner(env):
    c, _, _ = env
    setup_live(c, n=2, duty=True,
               operators=("alice", "bob"),
               chamber_operators=("alice", "bob"))
    exam = freeze(c)
    sid = open_sb(c, exam["exam_id"], ("alice", "bob"))["sandbox_id"]
    # 闸1升水申请/签署/下发，负责人 bob
    req = c.post(f"/sandboxes/{sid}/duty/requests", headers=H("bob"),
                 json={"kind": "level", "chamber": 1,
                       "action": "raise"}).json()
    c.post(f"/sandboxes/{sid}/duty/requests/{req['req_id']}/signatures",
           headers=H("bob"))
    issued = c.post(f"/sandboxes/{sid}/duty/requests/{req['req_id']}/issue",
                    headers=H("bob")).json()
    op_id = issued["op_id"]
    # bob 把闸1交接给 alice，并随单转交该未决指令
    h = c.post(f"/sandboxes/{sid}/duty/handovers", headers=H("bob"),
               json={"to_operator": "alice", "chambers": [1],
                     "transfer_op_ids": [op_id]}).json()
    r = c.post(f"/sandboxes/{sid}/duty/handovers/{h['handover_id']}/accept",
               headers=H("alice"))
    assert r.status_code == 200, r.text
    duty = c.get(f"/sandboxes/{sid}/duty/status",
                 headers=H("alice")).json()
    assert {a["chamber"]: a["operator"]
            for a in duty["assignments"]}[1] == "alice"
    pending = next(o for o in duty["pending_operations"]
                   if o["op_id"] == op_id)
    assert pending["receipt_owner"] == "alice"
    # 交接不影响占闸与预留，系统回执照常按剧本送达
    adv = advance(c, sid, "g1")
    assert adv["receipts"][0]["op_id"] == op_id
    st = c.get(f"/sandboxes/{sid}/status", headers=H("alice")).json()
    assert st["confirmed"]["levels"][1] == "high"


# ---------------------------------------------------------------------------
# 冻结原子性：冻结读取与正式班次写入串行，属于同一个现场
# ---------------------------------------------------------------------------
def test_freeze_is_atomic_under_concurrency(env):
    c, _, _ = env
    setup_live(c, n=2)
    errors = []
    frozen_states = []

    def worker_register():
        try:
            for i in range(5):
                r = c.post("/boats", json={"endpoint": "upstream"})
                assert r.status_code == 200
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def worker_freeze():
        try:
            for i in range(5):
                exam = c.post("/exams", headers=COACH, json={}).json()
                frozen_states.append(len(exam["frozen"]["boats"]))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker_register),
               threading.Thread(target=worker_freeze)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    # 每次冻结看到的船数都是当时的完整提交值（0..5），不存在半截现场
    assert all(isinstance(n, int) and 0 <= n <= 5 for n in frozen_states)
    # 5 次登记与 5 次冻结交替串行，冻结船数单调不减
    assert frozen_states == sorted(frozen_states)
