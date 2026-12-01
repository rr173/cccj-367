"""分闸值守流程的端到端测试。

覆盖：开班登记与校验、申请/签署/下发的闸室口径与失效规则、
下发幂等与回执负责人、交接单整单核对与漂移拒绝、重启持久化、
班次边界、旧班次兼容与并发串行化。
"""
from __future__ import annotations

import sqlite3
import threading

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def env(tmp_path):
    db = tmp_path / "duty.db"
    app = create_app(str(db))
    with TestClient(app) as c:
        yield c, str(db), app
    try:
        app.state.store.close()
    except sqlite3.ProgrammingError:
        pass


def H(operator: str) -> dict:
    return {"X-Operator": operator}


def setup_duty(c, n=2, operators=("alice", "bob"),
               chamber_operators=("alice", "bob"), levels=None,
               accounting=False):
    levels = levels or ["low"] * n
    r = c.post("/shift/setup", json={
        "chamber_count": n,
        "initial_levels": levels,
        "costs": [10] * n,
        "recovers": [5] * n,
        "capacity": 40,
        "initial_water": 40,
        "accounting_enabled": accounting,
        "duty_enabled": True,
        "operators": list(operators),
        "chamber_operators": list(chamber_operators),
    })
    assert r.status_code == 200, r.text
    return r.json()


def setup_legacy(c, n=1):
    r = c.post("/shift/setup", json={
        "chamber_count": n,
        "initial_levels": ["low"] * n,
        "costs": [10] * n,
        "recovers": [5] * n,
        "capacity": 40,
        "initial_water": 40,
    })
    assert r.status_code == 200, r.text


def boat_in(c, endpoint="upstream"):
    b = c.post("/boats", json={"endpoint": endpoint}).json()
    r = c.post("/admissions", json={"boat_id": b["id"]})
    assert r.status_code == 200, r.text
    return b


def create_req(c, operator, body):
    r = c.post("/duty/requests", headers=H(operator), json=body)
    assert r.status_code == 200, r.text
    return r.json()


def sign(c, req_id, operator):
    r = c.post(f"/duty/requests/{req_id}/signatures", headers=H(operator))
    assert r.status_code == 200, r.text
    return r.json()


def issue(c, req_id, operator, expect=200):
    r = c.post(f"/duty/requests/{req_id}/issue", headers=H(operator))
    assert r.status_code == expect, r.text
    return r


def receipt(c, op_id, operator, result="success", expect=200):
    r = c.post(f"/operations/{op_id}/receipt", headers=H(operator),
               json={"result": result})
    assert r.status_code == expect, r.text
    return r


def signed_request(c, creator, signers, body):
    """创建申请并由各签署人分别签署，返回申请视图。"""
    req = create_req(c, creator, body)
    for s in signers:
        sign(c, req["req_id"], s)
    view = c.get(f"/duty/requests/{req['req_id']}",
                 headers=H(creator)).json()
    assert view["all_signatures_valid"] is True
    return view


# ---------------------------------------------------------------------------
# 开班校验
# ---------------------------------------------------------------------------
def test_duty_setup_requires_operators(env):
    c, _, _ = env
    r = c.post("/shift/setup", json={
        "chamber_count": 1, "initial_levels": ["low"],
        "costs": [10], "recovers": [5], "capacity": 40, "initial_water": 40,
        "duty_enabled": True, "operators": [], "chamber_operators": ["alice"]})
    assert r.status_code == 422


def test_duty_setup_rejects_duplicate_and_unknown_operators(env):
    c, _, _ = env
    r = c.post("/shift/setup", json={
        "chamber_count": 2, "initial_levels": ["low", "low"],
        "costs": [10, 10], "recovers": [5, 5], "capacity": 40,
        "initial_water": 40, "duty_enabled": True,
        "operators": ["alice", "alice"],
        "chamber_operators": ["alice", "alice"]})
    assert r.status_code == 422
    r = c.post("/shift/setup", json={
        "chamber_count": 2, "initial_levels": ["low", "low"],
        "costs": [10, 10], "recovers": [5, 5], "capacity": 40,
        "initial_water": 40, "duty_enabled": True,
        "operators": ["alice"],
        "chamber_operators": ["alice", "bob"]})
    assert r.status_code == 422 and "unknown" in r.json()["error"]


def test_duty_setup_rejects_wrong_assignment_length(env):
    c, _, _ = env
    r = c.post("/shift/setup", json={
        "chamber_count": 2, "initial_levels": ["low", "low"],
        "costs": [10, 10], "recovers": [5, 5], "capacity": 40,
        "initial_water": 40, "duty_enabled": True,
        "operators": ["alice", "bob"], "chamber_operators": ["alice"]})
    assert r.status_code == 422


def test_operator_fields_rejected_when_duty_disabled(env):
    c, _, _ = env
    r = c.post("/shift/setup", json={
        "chamber_count": 1, "initial_levels": ["low"],
        "costs": [10], "recovers": [5], "capacity": 40, "initial_water": 40,
        "duty_enabled": False, "operators": ["alice"],
        "chamber_operators": ["alice"]})
    assert r.status_code == 422


def test_one_operator_may_guard_multiple_chambers(env):
    c, _, _ = env
    setup_duty(c, n=2, operators=("alice",),
               chamber_operators=("alice", "alice"))
    st = c.get("/duty/status", headers=H("alice")).json()
    assert st["my_chambers"] == [0, 1]
    assert st["assignments"] == [
        {"chamber": 0, "operator": "alice"},
        {"chamber": 1, "operator": "alice"}]


# ---------------------------------------------------------------------------
# 身份与旧接口限制
# ---------------------------------------------------------------------------
def test_duty_endpoints_require_identity(env):
    c, _, _ = env
    setup_duty(c, n=1, operators=("alice",),
               chamber_operators=("alice",))
    r = c.post("/duty/requests",
               json={"kind": "level", "chamber": 0, "action": "raise"})
    assert r.status_code == 401
    r = c.get("/duty/status")
    assert r.status_code == 401


def test_unregistered_operator_forbidden(env):
    c, _, _ = env
    setup_duty(c, n=1, operators=("alice",),
               chamber_operators=("alice",))
    r = c.post("/duty/requests", headers=H("mallory"),
               json={"kind": "level", "chamber": 0, "action": "raise"})
    assert r.status_code == 403


def test_legacy_issue_endpoints_blocked_in_duty_shift(env):
    c, _, _ = env
    setup_duty(c, n=1, operators=("alice",),
               chamber_operators=("alice",))
    r = c.post("/operations/level",
               json={"chamber": 0, "action": "raise"})
    assert r.status_code == 409
    b = boat_in(c)
    r = c.post("/operations/move",
               json={"src": -1, "dst": 0, "boat_id": b["id"]})
    assert r.status_code == 409


def test_legacy_shift_keeps_original_workflow(env):
    c, _, _ = env
    setup_legacy(c)
    # 值守接口在未启用班次不可用
    assert c.get("/duty/status", headers=H("alice")).status_code == 409
    # 直接下发、无身份回执照常
    op = c.post("/operations/level",
                json={"chamber": 0, "action": "raise"}).json()
    r = c.post(f"/operations/{op['op_id']}/receipt",
               json={"result": "success"})
    assert r.status_code == 200
    st = c.get("/status").json()
    assert st["duty"] == {"enabled": False}


# ---------------------------------------------------------------------------
# 申请、签署与下发
# ---------------------------------------------------------------------------
def test_single_chamber_request_full_flow(env):
    c, _, _ = env
    setup_duty(c, n=1, operators=("alice",),
               chamber_operators=("alice",))
    req = create_req(c, "alice",
                     {"kind": "level", "chamber": 0, "action": "raise"})
    assert req["affected_chambers"] == [0]
    assert req["status"] == "open" and req["created_by"] == "alice"
    assert req["all_signatures_valid"] is False
    view = sign(c, req["req_id"], "alice")
    assert view["signatures"] == [{"chamber": 0, "operator": "alice"}]
    r = issue(c, req["req_id"], "alice")
    op_id = r.json()["op_id"]
    st = c.get("/status").json()
    pending = st["pending_operations"]
    assert len(pending) == 1
    assert pending[0]["op_id"] == op_id
    assert pending[0]["receipt_owner"] == "alice"


def test_request_content_is_fixed_and_kind_fields_validated(env):
    c, _, _ = env
    setup_duty(c, n=1, operators=("alice",),
               chamber_operators=("alice",))
    r = c.post("/duty/requests", headers=H("alice"),
               json={"kind": "level", "chamber": 0})
    assert r.status_code == 409  # 缺 action
    r = c.post("/duty/requests", headers=H("alice"),
               json={"kind": "level", "chamber": 0, "action": "raise",
                     "boat_id": 3})
    assert r.status_code == 409  # level 夹带移船字段
    r = c.post("/duty/requests", headers=H("alice"),
               json={"kind": "move", "src": -1, "dst": 0})
    assert r.status_code == 409  # move 缺 boat_id


def test_move_in_only_looks_at_entry_chamber(env):
    c, _, _ = env
    setup_duty(c, n=2, chamber_operators=("alice", "bob"))
    b = boat_in(c)
    req = create_req(c, "alice",
                     {"kind": "move", "src": -1, "dst": 0,
                      "boat_id": b["id"]})
    # 进出端只看端闸：仅闸 0
    assert req["affected_chambers"] == [0]
    sign(c, req["req_id"], "alice")
    # bob 与本申请无关，签署被拒
    r = c.post(f"/duty/requests/{req['req_id']}/signatures",
               headers=H("bob"))
    assert r.status_code == 403
    issue(c, req["req_id"], "alice")


def test_cross_chamber_move_requires_both_guardians(env):
    c, _, _ = env
    setup_duty(c, n=2, levels=["low", "high"],
               chamber_operators=("alice", "bob"))
    b = boat_in(c)
    in_req = signed_request(
        c, "alice", ["alice"],
        {"kind": "move", "src": -1, "dst": 0, "boat_id": b["id"]})
    op_in = issue(c, in_req["req_id"], "alice").json()["op_id"]
    receipt(c, op_in, "alice")

    req = create_req(c, "alice",
                     {"kind": "move", "src": 0, "dst": 1,
                      "boat_id": b["id"]})
    assert req["affected_chambers"] == [0, 1]
    sign(c, req["req_id"], "alice")
    # 只签了闸 0：下发被拒并指出未签闸室
    r = issue(c, req["req_id"], "alice", expect=409)
    assert "unsigned=[1]" in r.json()["error"]
    sign(c, req["req_id"], "bob")
    # 任一当前负责人都可请求下发
    r = issue(c, req["req_id"], "bob")
    assert r.json()["operation"]["locks"] == [0, 1]


def test_signature_idempotent_and_not_re_signable_after_issue(env):
    c, _, _ = env
    setup_duty(c, n=1, operators=("alice",),
               chamber_operators=("alice",))
    req = create_req(c, "alice",
                     {"kind": "level", "chamber": 0, "action": "raise"})
    first = sign(c, req["req_id"], "alice")
    assert first["newly_signed_chambers"] == [0]
    second = sign(c, req["req_id"], "alice")
    assert second["newly_signed_chambers"] == []  # 重复签署幂等
    issue(c, req["req_id"], "alice")
    r = c.post(f"/duty/requests/{req['req_id']}/signatures",
               headers=H("alice"))
    assert r.status_code == 409  # 已下发不可再签


def test_issue_requires_current_guardian_of_affected_chamber(env):
    c, _, _ = env
    setup_duty(c, n=2, chamber_operators=("alice", "bob"))
    req = create_req(c, "alice",
                     {"kind": "level", "chamber": 0, "action": "raise"})
    sign(c, req["req_id"], "alice")
    # bob 不负责闸 0，不能请求下发
    issue(c, req["req_id"], "bob", expect=403)
    issue(c, req["req_id"], "alice")


def test_issue_still_obeys_original_safety_and_water_rules(env):
    c, _, _ = env
    # 水量只够一次升水预留：第二条升水仍按原准入条件拒绝
    r = c.post("/shift/setup", json={
        "chamber_count": 2, "initial_levels": ["low", "low"],
        "costs": [10, 10], "recovers": [5, 5], "capacity": 15,
        "initial_water": 15, "duty_enabled": True,
        "operators": ["alice", "bob"],
        "chamber_operators": ["alice", "bob"]})
    assert r.status_code == 200, r.text
    req1 = signed_request(c, "alice", ["alice"],
                          {"kind": "level", "chamber": 0, "action": "raise"})
    issue(c, req1["req_id"], "alice")
    req2 = signed_request(c, "bob", ["bob"],
                          {"kind": "level", "chamber": 1, "action": "raise"})
    # 签署齐全，但水量预留不足 -> 原有准入条件拒绝
    issue(c, req2["req_id"], "bob", expect=409)
    # 申请仍为 open，未产生指令
    view = c.get(f"/duty/requests/{req2['req_id']}",
                 headers=H("bob")).json()
    assert view["status"] == "open" and view["issued_op_id"] is None


def test_issue_still_obeys_completability_safety_judgement(env):
    c, _, _ = env
    # 单闸、升 10 / 降 5、上限 15；船在闸外，空闸升水的成功分支会困住船，
    # 与原直接接口一样，值守下发也必须被全分支安全判定拒绝
    r = c.post("/shift/setup", json={
        "chamber_count": 1, "initial_levels": ["low"],
        "costs": [10], "recovers": [5], "capacity": 15,
        "initial_water": 10, "duty_enabled": True,
        "operators": ["alice"], "chamber_operators": ["alice"]})
    assert r.status_code == 200, r.text
    boat_in(c)
    req = signed_request(
        c, "alice", ["alice"],
        {"kind": "level", "chamber": 0, "action": "raise"})
    # 签署齐全，但安全判定不通过
    issue(c, req["req_id"], "alice", expect=409)
    assert c.get("/status").json()["pending_operations"] == []


def test_one_request_produces_at_most_one_instruction(env):
    c, _, _ = env
    setup_duty(c, n=1, operators=("alice",),
               chamber_operators=("alice",))
    req = signed_request(
        c, "alice", ["alice"],
        {"kind": "level", "chamber": 0, "action": "raise"})
    r1 = issue(c, req["req_id"], "alice").json()
    r2 = issue(c, req["req_id"], "alice").json()
    r3 = issue(c, req["req_id"], "alice").json()
    assert r1["effect"] == "issued"
    assert r2["effect"] == r3["effect"] == "already_issued"
    assert r1["op_id"] == r2["op_id"] == r3["op_id"]
    assert len(c.get("/status").json()["pending_operations"]) == 1


def test_reissue_after_completion_returns_original_op_id(env):
    c, _, _ = env
    setup_duty(c, n=1, operators=("alice",),
               chamber_operators=("alice",))
    req = signed_request(
        c, "alice", ["alice"],
        {"kind": "level", "chamber": 0, "action": "raise"})
    op_id = issue(c, req["req_id"], "alice").json()["op_id"]
    receipt(c, op_id, "alice")
    # 指令已落定，原下发人重送仍拿回原指令编号
    r = issue(c, req["req_id"], "alice")
    assert r.json()["op_id"] == op_id
    assert r.json()["effect"] == "already_issued"


def test_other_operator_cannot_reissue_issued_request(env):
    c, _, _ = env
    setup_duty(c, n=1, operators=("alice", "bob"),
               chamber_operators=("alice",))
    req = signed_request(
        c, "alice", ["alice"],
        {"kind": "level", "chamber": 0, "action": "raise"})
    issue(c, req["req_id"], "alice")
    # bob 即使后来接管了闸室，也不能重送他人下发的申请
    h = c.post("/duty/handovers", headers=H("alice"),
               json={"to_operator": "bob", "chambers": [0],
                     "transfer_op_ids": []}).json()
    c.post(f"/duty/handovers/{h['handover_id']}/accept", headers=H("bob"))
    issue(c, req["req_id"], "bob", expect=403)


# ---------------------------------------------------------------------------
# 签署随交接失效 / 接回重签
# ---------------------------------------------------------------------------
def test_signature_invalidated_by_handover_and_re_sign_required(env):
    c, _, _ = env
    setup_duty(c, n=1, operators=("alice", "bob"),
               chamber_operators=("alice",))
    req = create_req(c, "alice",
                     {"kind": "level", "chamber": 0, "action": "raise"})
    sign(c, req["req_id"], "alice")
    # 交接闸室（无未决指令）
    h = c.post("/duty/handovers", headers=H("alice"),
               json={"to_operator": "bob", "chambers": [0],
                     "transfer_op_ids": []}).json()
    c.post(f"/duty/handovers/{h['handover_id']}/accept", headers=H("bob"))
    view = c.get(f"/duty/requests/{req['req_id']}",
                 headers=H("bob")).json()
    assert view["all_signatures_valid"] is False
    validity = view["signature_validity"][0]
    assert validity == {"chamber": 0, "current_guardian": "bob",
                        "signed_by": "alice", "valid": False}
    # 旧签署无法支撑下发
    issue(c, req["req_id"], "bob", expect=409)
    # bob 重签后生效
    sign(c, req["req_id"], "bob")
    issue(c, req["req_id"], "bob")


def test_handback_requires_fresh_signature(env):
    c, _, _ = env
    setup_duty(c, n=1, operators=("alice", "bob"),
               chamber_operators=("alice",))
    req = create_req(c, "alice",
                     {"kind": "level", "chamber": 0, "action": "raise"})
    sign(c, req["req_id"], "alice")
    # alice -> bob
    h = c.post("/duty/handovers", headers=H("alice"),
               json={"to_operator": "bob", "chambers": [0],
                     "transfer_op_ids": []}).json()
    c.post(f"/duty/handovers/{h['handover_id']}/accept", headers=H("bob"))
    sign(c, req["req_id"], "bob")
    # bob -> alice（接回）：bob 的签署也失效，alice 必须重签
    h2 = c.post("/duty/handovers", headers=H("bob"),
                json={"to_operator": "alice", "chambers": [0],
                      "transfer_op_ids": []}).json()
    c.post(f"/duty/handovers/{h2['handover_id']}/accept", headers=H("alice"))
    view = c.get(f"/duty/requests/{req['req_id']}",
                 headers=H("alice")).json()
    assert view["all_signatures_valid"] is False
    issue(c, req["req_id"], "alice", expect=409)
    sign(c, req["req_id"], "alice")
    issue(c, req["req_id"], "alice")


def test_signature_on_unhanded_chamber_keeps_valid(env):
    c, _, _ = env
    setup_duty(c, n=2, levels=["low", "high"],
               chamber_operators=("alice", "bob"))
    b = boat_in(c)
    in_req = signed_request(
        c, "alice", ["alice"],
        {"kind": "move", "src": -1, "dst": 0, "boat_id": b["id"]})
    receipt(c, issue(c, in_req["req_id"], "alice").json()["op_id"], "alice")
    # 跨闸申请，两闸都签
    req = signed_request(
        c, "alice", ["alice", "bob"],
        {"kind": "move", "src": 0, "dst": 1, "boat_id": b["id"]})
    # bob 把闸 1 交给 alice（一人可守多闸）；闸 0 不动
    h = c.post("/duty/handovers", headers=H("bob"),
               json={"to_operator": "alice", "chambers": [1],
                     "transfer_op_ids": []}).json()
    c.post(f"/duty/handovers/{h['handover_id']}/accept", headers=H("alice"))
    view = c.get(f"/duty/requests/{req['req_id']}",
                 headers=H("alice")).json()
    validity = {v["chamber"]: v for v in view["signature_validity"]}
    # 闸 0 未交接：alice 的签署继续有效；闸 1 换了人：bob 的签署失效
    assert validity[0]["valid"] is True
    assert validity[1]["valid"] is False
    issue(c, req["req_id"], "alice", expect=409)
    # alice 现在守闸 1，补签即可
    sign(c, req["req_id"], "alice")
    issue(c, req["req_id"], "alice")


# ---------------------------------------------------------------------------
# 回执负责人
# ---------------------------------------------------------------------------
def test_only_receipt_owner_may_confirm(env):
    c, _, _ = env
    setup_duty(c, n=2, chamber_operators=("alice", "bob"))
    req = signed_request(
        c, "alice", ["alice"],
        {"kind": "level", "chamber": 0, "action": "raise"})
    op_id = issue(c, req["req_id"], "alice").json()["op_id"]
    # 无身份 401；他人 403
    r = c.post(f"/operations/{op_id}/receipt", json={"result": "success"})
    assert r.status_code == 401
    receipt(c, op_id, "bob", expect=403)
    receipt(c, op_id, "alice")
    # 负责人重发回执：幂等
    r = receipt(c, op_id, "alice")
    assert r.json()["effect"] == "already_confirmed"


def test_handover_does_not_change_owner_unless_transferred(env):
    c, _, _ = env
    setup_duty(c, n=2, chamber_operators=("alice", "bob"))
    req0 = signed_request(
        c, "alice", ["alice"],
        {"kind": "level", "chamber": 0, "action": "raise"})
    op0 = issue(c, req0["req_id"], "alice").json()["op_id"]
    req1 = signed_request(
        c, "bob", ["bob"],
        {"kind": "level", "chamber": 1, "action": "raise"})
    op1 = issue(c, req1["req_id"], "bob").json()["op_id"]
    # alice 交闸 0 给 bob，但不转 op0：op0 仍由 alice 收尾
    h = c.post("/duty/handovers", headers=H("alice"),
               json={"to_operator": "bob", "chambers": [0],
                     "transfer_op_ids": []}).json()
    assert [p["op_id"] for p in h["pending"]] == [op0]
    assert h["pending"][0]["receipt_owner"] == "alice"
    c.post(f"/duty/handovers/{h['handover_id']}/accept", headers=H("bob"))
    # alice 已不负责闸 0，仍是 op0 的回执负责人
    receipt(c, op0, "alice")
    # bob 自己的 op1 照常
    receipt(c, op1, "bob")


def test_transferred_operation_owner_moves_with_handover(env):
    c, _, _ = env
    setup_duty(c, n=1, operators=("alice", "bob"),
               chamber_operators=("alice",))
    req = signed_request(
        c, "alice", ["alice"],
        {"kind": "level", "chamber": 0, "action": "raise"})
    op_id = issue(c, req["req_id"], "alice").json()["op_id"]
    h = c.post("/duty/handovers", headers=H("alice"),
               json={"to_operator": "bob", "chambers": [0],
                     "transfer_op_ids": [op_id]}).json()
    assert h["transfer_op_ids"] == [op_id]
    c.post(f"/duty/handovers/{h['handover_id']}/accept", headers=H("bob"))
    # 交接生效后值守视图里的负责人缓存也已同步刷新（回执落定前仍未决）
    st = c.get("/duty/status", headers=H("bob")).json()
    pending = next(o for o in st["pending_operations"]
                   if o["op_id"] == op_id)
    assert pending["receipt_owner"] == "bob"
    # 负责人已转：alice 被拒，bob 可回执
    receipt(c, op_id, "alice", expect=403)
    receipt(c, op_id, "bob")


def test_cross_chamber_pending_listed_once_with_single_owner(env):
    c, _, _ = env
    setup_duty(c, n=2, levels=["low", "high"],
               chamber_operators=("alice", "bob"))
    b = boat_in(c)
    in_req = signed_request(
        c, "alice", ["alice"],
        {"kind": "move", "src": -1, "dst": 0, "boat_id": b["id"]})
    receipt(c, issue(c, in_req["req_id"], "alice").json()["op_id"], "alice")
    shift_req = signed_request(
        c, "alice", ["alice", "bob"],
        {"kind": "move", "src": 0, "dst": 1, "boat_id": b["id"]})
    op_id = issue(c, shift_req["req_id"], "alice").json()["op_id"]
    # alice 交闸 0：跨闸指令只列一次，负责人是 alice
    h = c.post("/duty/handovers", headers=H("alice"),
               json={"to_operator": "bob", "chambers": [0],
                     "transfer_op_ids": []}).json()
    assert len(h["pending"]) == 1
    assert h["pending"][0]["op_id"] == op_id
    assert h["pending"][0]["locks"] == [0, 1]
    assert h["pending"][0]["receipt_owner"] == "alice"


# ---------------------------------------------------------------------------
# 交接单校验与漂移拒绝
# ---------------------------------------------------------------------------
def test_handover_requires_guardian_and_registered_target(env):
    c, _, _ = env
    setup_duty(c, n=2, chamber_operators=("alice", "bob"))
    # bob 不负责闸 0
    r = c.post("/duty/handovers", headers=H("bob"),
               json={"to_operator": "alice", "chambers": [0],
                     "transfer_op_ids": []})
    assert r.status_code == 409
    # 不能交给自己
    r = c.post("/duty/handovers", headers=H("alice"),
               json={"to_operator": "alice", "chambers": [0],
                     "transfer_op_ids": []})
    assert r.status_code == 409
    # 未登记人员
    r = c.post("/duty/handovers", headers=H("alice"),
               json={"to_operator": "mallory", "chambers": [0],
                     "transfer_op_ids": []})
    assert r.status_code == 409


def test_handover_transfer_must_be_own_related_pending(env):
    c, _, _ = env
    setup_duty(c, n=2, chamber_operators=("alice", "bob"))
    req_b = signed_request(
        c, "bob", ["bob"],
        {"kind": "level", "chamber": 1, "action": "raise"})
    op_b = issue(c, req_b["req_id"], "bob").json()["op_id"]
    # alice 不能把 bob 负责的指令放进自己的交接单
    r = c.post("/duty/handovers", headers=H("alice"),
               json={"to_operator": "bob", "chambers": [0],
                     "transfer_op_ids": [op_b]})
    assert r.status_code == 409
    # 不存在的指令同样拒绝
    r = c.post("/duty/handovers", headers=H("alice"),
               json={"to_operator": "bob", "chambers": [0],
                     "transfer_op_ids": [9999]})
    assert r.status_code == 409


def test_handover_rejected_when_pending_set_changes_before_accept(env):
    c, _, _ = env
    setup_duty(c, n=1, operators=("alice", "bob"),
               chamber_operators=("alice",))
    req = signed_request(
        c, "alice", ["alice"],
        {"kind": "level", "chamber": 0, "action": "raise"})
    op_id = issue(c, req["req_id"], "alice").json()["op_id"]
    h = c.post("/duty/handovers", headers=H("alice"),
               json={"to_operator": "bob", "chambers": [0],
                     "transfer_op_ids": [op_id]}).json()
    # 接收前指令落定：未决清单与快照不符
    receipt(c, op_id, "alice", "failure")
    r = c.post(f"/duty/handovers/{h['handover_id']}/accept",
               headers=H("bob"))
    assert r.status_code == 409 and "whole order is rejected" in r.json()["error"]
    view = c.get(f"/duty/handovers/{h['handover_id']}",
                 headers=H("bob")).json()
    assert view["status"] == "rejected"
    # 整单未生效：闸室仍归 alice
    assert c.get("/duty/status", headers=H("alice")).json()["my_chambers"] == [0]


def test_handover_rejected_when_chamber_guardian_drifted(env):
    c, _, _ = env
    setup_duty(c, n=2, operators=("alice", "bob", "carol"),
               chamber_operators=("alice", "bob"))
    h = c.post("/duty/handovers", headers=H("alice"),
               json={"to_operator": "bob", "chambers": [0],
                     "transfer_op_ids": []}).json()
    # 接收前闸 0 已通过另一份交接换了值守（alice -> carol）
    h2 = c.post("/duty/handovers", headers=H("alice"),
                json={"to_operator": "carol", "chambers": [0],
                      "transfer_op_ids": []}).json()
    c.post(f"/duty/handovers/{h2['handover_id']}/accept", headers=H("carol"))
    r = c.post(f"/duty/handovers/{h['handover_id']}/accept",
               headers=H("bob"))
    assert r.status_code == 409
    assert "drifted_chambers=[0]" in r.json()["error"]
    # 闸 0 归 carol，未被旧单覆盖
    st = c.get("/duty/status", headers=H("carol")).json()
    assert st["my_chambers"] == [0]


def test_only_designated_incoming_operator_may_accept(env):
    c, _, _ = env
    setup_duty(c, n=1, operators=("alice", "bob", "carol"),
               chamber_operators=("alice",))
    h = c.post("/duty/handovers", headers=H("alice"),
               json={"to_operator": "bob", "chambers": [0],
                     "transfer_op_ids": []}).json()
    r = c.post(f"/duty/handovers/{h['handover_id']}/accept",
               headers=H("carol"))
    assert r.status_code == 403
    c.post(f"/duty/handovers/{h['handover_id']}/accept", headers=H("bob"))
    # 已接收的单不能再接收
    r = c.post(f"/duty/handovers/{h['handover_id']}/accept",
               headers=H("bob"))
    assert r.status_code == 409


def test_incoming_handover_listing(env):
    c, _, _ = env
    setup_duty(c, n=1, operators=("alice", "bob"),
               chamber_operators=("alice",))
    h = c.post("/duty/handovers", headers=H("alice"),
               json={"to_operator": "bob", "chambers": [0],
                     "transfer_op_ids": []}).json()
    bob = c.get("/duty/handovers", headers=H("bob")).json()
    assert [x["handover_id"] for x in bob["incoming"]] == [h["handover_id"]]
    alice = c.get("/duty/handovers", headers=H("alice")).json()
    assert alice["incoming"] == []
    assert [x["handover_id"] for x in alice["outgoing"]] == [h["handover_id"]]


# ---------------------------------------------------------------------------
# 查询接口
# ---------------------------------------------------------------------------
def test_duty_status_reports_assignments_and_pending_owners(env):
    c, _, _ = env
    setup_duty(c, n=2, chamber_operators=("alice", "bob"))
    req = signed_request(
        c, "alice", ["alice"],
        {"kind": "level", "chamber": 0, "action": "raise"})
    op_id = issue(c, req["req_id"], "alice").json()["op_id"]
    st = c.get("/duty/status", headers=H("alice")).json()
    assert st["operator"] == "alice"
    assert st["my_chambers"] == [0]
    assert st["pending_operations"][0]["receipt_owner"] == "alice"
    assert st["pending_operations"][0]["op_id"] == op_id


def test_request_listing_and_404_across_shifts(env):
    c, _, _ = env
    setup_duty(c, n=1, operators=("alice",),
               chamber_operators=("alice",))
    req = signed_request(
        c, "alice", ["alice"],
        {"kind": "level", "chamber": 0, "action": "raise"})
    listing = c.get("/duty/requests", headers=H("alice")).json()
    assert [x["req_id"] for x in listing] == [req["req_id"]]
    assert c.get(f"/duty/requests/{req['req_id']}",
                 headers=H("alice")).status_code == 200
    assert c.get("/duty/requests/9999", headers=H("alice")).status_code == 404


# ---------------------------------------------------------------------------
# 重启持久化与班次边界
# ---------------------------------------------------------------------------
def test_restart_preserves_duty_state_and_continues(env):
    c, db, app = env
    setup_duty(c, n=1, operators=("alice", "bob"),
               chamber_operators=("alice",))
    req = signed_request(
        c, "alice", ["alice"],
        {"kind": "level", "chamber": 0, "action": "raise"})
    op_id = issue(c, req["req_id"], "alice").json()["op_id"]
    h = c.post("/duty/handovers", headers=H("alice"),
               json={"to_operator": "bob", "chambers": [0],
                     "transfer_op_ids": [op_id]}).json()
    app.state.store.close()

    app2 = create_app(db)
    with TestClient(app2) as c2:
        st = c2.get("/duty/status", headers=H("alice")).json()
        assert st["my_chambers"] == [0]
        view = c2.get(f"/duty/requests/{req['req_id']}",
                      headers=H("alice")).json()
        assert view["issued_op_id"] == op_id
        incoming = c2.get("/duty/handovers",
                          headers=H("bob")).json()["incoming"]
        assert [x["handover_id"] for x in incoming] == [h["handover_id"]]
        # 重启后接收交接，负责人转走，bob 凭原指令编号回执
        r = c2.post(f"/duty/handovers/{h['handover_id']}/accept",
                    headers=H("bob"))
        assert r.status_code == 200
        r = c2.post(f"/operations/{op_id}/receipt", headers=H("bob"),
                    json={"result": "success"})
        assert r.status_code == 200
    app2.state.store.close()


def test_closed_shift_requests_and_handovers_not_effective(env):
    c, db, app = env
    setup_duty(c, n=1, operators=("alice", "bob"),
               chamber_operators=("alice",))
    req = create_req(c, "alice",
                     {"kind": "level", "chamber": 0, "action": "raise"})
    sign(c, req["req_id"], "alice")
    h = c.post("/duty/handovers", headers=H("alice"),
               json={"to_operator": "bob", "chambers": [0],
                     "transfer_op_ids": []}).json()

    c.post("/shift/reset")
    # 新值守班次：旧申请与交接单均不可见、不生效
    setup_duty(c, n=1, operators=("zoe",),
               chamber_operators=("zoe",))
    assert c.get(f"/duty/requests/{req['req_id']}",
                 headers=H("zoe")).status_code == 404
    assert c.get(f"/duty/handovers/{h['handover_id']}",
                 headers=H("zoe")).status_code == 404
    assert c.get("/duty/handovers", headers=H("zoe")).json() == {
        "operator": "zoe", "incoming": [], "outgoing": []}
    assert c.get("/duty/requests", headers=H("zoe")).json() == []


def test_reset_abandons_pending_and_blocks_owner_receipt(env):
    c, _, _ = env
    setup_duty(c, n=1, operators=("alice",),
               chamber_operators=("alice",))
    req = signed_request(
        c, "alice", ["alice"],
        {"kind": "level", "chamber": 0, "action": "raise"})
    op_id = issue(c, req["req_id"], "alice").json()["op_id"]
    c.post("/shift/reset")
    r = c.post(f"/operations/{op_id}/receipt", headers=H("alice"),
               json={"result": "success"})
    assert r.status_code == 409


# ---------------------------------------------------------------------------
# 并发：签署 / 下发 / 交接 / 回执的生效顺序一致
# ---------------------------------------------------------------------------
def test_concurrent_sign_issue_handover_serialized(env):
    c, _, _ = env
    setup_duty(c, n=1, operators=("alice", "bob"),
               chamber_operators=("alice",))
    errors = []

    def make_requests():
        for i in range(10):
            try:
                r = c.post("/duty/requests", headers=H("alice"), json={
                    "kind": "level", "chamber": 0, "action": "raise"})
                assert r.status_code == 200, r.text
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

    t = threading.Thread(target=make_requests)
    t.start()
    t.join()
    assert not errors
    reqs = c.get("/duty/requests", headers=H("alice")).json()
    assert len(reqs) == 10
    # 并发签署同一申请：恰好一条闸室签署，重复签署幂等
    target = reqs[0]["req_id"]
    signed = []

    def signer():
        r = c.post(f"/duty/requests/{target}/signatures",
                   headers=H("alice"))
        signed.append(r.status_code)

    threads = [threading.Thread(target=signer) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(code == 200 for code in signed)
    view = c.get(f"/duty/requests/{target}", headers=H("alice")).json()
    assert view["signatures"] == [{"chamber": 0, "operator": "alice"}]

    # 交接与回执并发针对同一未决指令：锁内按到达次序串行，只有两种结局：
    #   A. 交接先生效 -> 负责人转 bob，alice 回执 403；
    #   B. 回执先落定 -> 交接提案/接收因清单漂移 409，整单不生效。
    # 绝不会出现部分生效。
    op_id = issue(c, target, "alice").json()["op_id"]
    outcomes = {}

    def handover():
        h = c.post("/duty/handovers", headers=H("alice"),
                   json={"to_operator": "bob", "chambers": [0],
                         "transfer_op_ids": [op_id]})
        if h.status_code != 200:
            # 结局 B：回执已先落定，op 不再是未决指令
            outcomes["handover_create"] = h.status_code
            return
        hid = h.json()["handover_id"]
        r = c.post(f"/duty/handovers/{hid}/accept", headers=H("bob"))
        outcomes["handover_accept"] = r.status_code
        if r.status_code != 200:
            outcomes["handover_error"] = r.json()["error"]

    def confirm():
        r = c.post(f"/operations/{op_id}/receipt", headers=H("alice"),
                   json={"result": "success"})
        outcomes["receipt"] = r.status_code

    t1 = threading.Thread(target=handover)
    t2 = threading.Thread(target=confirm)
    t1.start(); t2.start()
    t1.join(); t2.join()

    op = c.get(f"/operations/{op_id}").json()
    if outcomes.get("handover_accept") == 200:
        # 结局 A：交接先生效，alice 已不是负责人，其回执必须被拒
        assert outcomes["receipt"] == 403
        assert op["status"] == "pending"
        receipt(c, op_id, "bob")  # 新负责人可收尾
    else:
        # 结局 B：回执先成功，交接整单被拒，闸室值守未变
        assert outcomes["receipt"] == 200
        assert (outcomes.get("handover_create") == 409
                or outcomes.get("handover_accept") == 409)
        if "handover_error" in outcomes:
            assert "whole order is rejected" in outcomes["handover_error"]
        assert c.get("/duty/status", headers=H("alice")).json()[
            "my_chambers"] == [0]
        assert op["status"] == "success"


def test_requests_and_signatures_neither_lock_nor_reserve(env):
    c, _, _ = env
    setup_duty(c, n=2, chamber_operators=("alice", "bob"))
    req = create_req(c, "alice",
                     {"kind": "level", "chamber": 0, "action": "raise"})
    sign(c, req["req_id"], "alice")
    st = c.get("/status").json()
    # 申请与签署阶段不产生未决指令、不占闸、不预留水
    assert st["pending_operations"] == []
    assert st["confirmed"]["water"] == 40
    assert st["confirmed"]["levels"] == ["low", "low"]


def test_unknown_request_returns_404_for_all_actions(env):
    c, _, _ = env
    setup_duty(c, n=1, operators=("alice",),
               chamber_operators=("alice",))
    assert c.get("/duty/requests/999", headers=H("alice")).status_code == 404
    assert c.post("/duty/requests/999/signatures",
                  headers=H("alice")).status_code == 404
    assert c.post("/duty/requests/999/issue",
                  headers=H("alice")).status_code == 404


def test_move_request_validated_against_boat_state_at_creation(env):
    c, _, _ = env
    setup_duty(c, n=2, chamber_operators=("alice", "bob"))
    b = boat_in(c)
    # 船在闸外，申请从闸1出端：船位不符，创建即拒绝
    r = c.post("/duty/requests", headers=H("bob"),
               json={"kind": "move", "src": 1, "dst": 2,
                     "boat_id": b["id"]})
    assert r.status_code == 409


def test_signature_history_keeps_all_guardians(env):
    c, _, _ = env
    setup_duty(c, n=1, operators=("alice", "bob"),
               chamber_operators=("alice",))
    req = create_req(c, "alice",
                     {"kind": "level", "chamber": 0, "action": "raise"})
    sign(c, req["req_id"], "alice")
    h = c.post("/duty/handovers", headers=H("alice"),
               json={"to_operator": "bob", "chambers": [0],
                     "transfer_op_ids": []}).json()
    c.post(f"/duty/handovers/{h['handover_id']}/accept", headers=H("bob"))
    sign(c, req["req_id"], "bob")
    view = c.get(f"/duty/requests/{req['req_id']}",
                 headers=H("bob")).json()
    # 最新签署用于判定，完整历史保留两人的签署
    assert view["signatures"] == [{"chamber": 0, "operator": "bob"}]
    history = [(x["chamber"], x["operator"])
               for x in view["signature_history"]]
    assert history == [(0, "alice"), (0, "bob")]
    assert view["all_signatures_valid"] is True


def test_repeated_signature_by_current_guardian_is_idempotent(env):
    c, _, _ = env
    setup_duty(c, n=1, operators=("alice",),
               chamber_operators=("alice",))
    req = create_req(c, "alice",
                     {"kind": "level", "chamber": 0, "action": "raise"})
    first = sign(c, req["req_id"], "alice")
    second = sign(c, req["req_id"], "alice")
    assert first["newly_signed_chambers"] == [0]
    assert second["newly_signed_chambers"] == []
    view = c.get(f"/duty/requests/{req['req_id']}",
                 headers=H("alice")).json()
    assert len(view["signature_history"]) == 1


def test_duplicate_chambers_in_handover_are_deduplicated(env):
    c, _, _ = env
    setup_duty(c, n=1, operators=("alice", "bob"),
               chamber_operators=("alice",))
    h = c.post("/duty/handovers", headers=H("alice"),
               json={"to_operator": "bob", "chambers": [0, 0],
                     "transfer_op_ids": []}).json()
    assert h["chambers"] == [0]
    r = c.post(f"/duty/handovers/{h['handover_id']}/accept",
               headers=H("bob"))
    assert r.status_code == 200


def test_untransferred_pending_still_owned_after_chamber_handover(env):
    c, _, _ = env
    setup_duty(c, n=2, chamber_operators=("alice", "bob"), accounting=True)
    req = signed_request(
        c, "alice", ["alice"],
        {"kind": "level", "chamber": 0, "action": "raise"})
    op_id = issue(c, req["req_id"], "alice").json()["op_id"]
    # 交闸但不转指令
    h = c.post("/duty/handovers", headers=H("alice"),
               json={"to_operator": "bob", "chambers": [0],
                     "transfer_op_ids": []}).json()
    c.post(f"/duty/handovers/{h['handover_id']}/accept", headers=H("bob"))
    # 新值守员不能回执；原负责人虽已交出闸室仍可收尾
    receipt(c, op_id, "bob", expect=403)
    receipt(c, op_id, "alice")
    # 换班不改变结算：升水支出照常记账
    flows = c.get("/settlement/flows").json()
    assert any(f["kind"] == "raise_expense" and f["op_id"] == op_id
               for f in flows)
    st = c.get("/status").json()
    assert st["confirmed"]["water"] == 30


def test_duty_works_together_with_accounting(env):
    c, _, _ = env
    setup_duty(c, n=1, operators=("alice",),
               chamber_operators=("alice",), accounting=True)
    b = boat_in(c)
    in_req = signed_request(
        c, "alice", ["alice"],
        {"kind": "move", "src": -1, "dst": 0, "boat_id": b["id"]})
    receipt(c, issue(c, in_req["req_id"], "alice").json()["op_id"], "alice")
    raise_req = signed_request(
        c, "alice", ["alice"],
        {"kind": "level", "chamber": 0, "action": "raise"})
    op_id = issue(c, raise_req["req_id"], "alice").json()["op_id"]
    receipt(c, op_id, "alice")
    flows = c.get("/settlement/flows").json()
    assert any(f["kind"] == "raise_expense" and f["op_id"] == op_id
               for f in flows)
    # 用水预留与确认态规则不变
    st = c.get("/status").json()
    assert st["confirmed"]["water"] == 30
