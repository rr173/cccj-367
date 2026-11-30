"""安全判定纯逻辑测试（不经过 HTTP / SQLite）。"""
from __future__ import annotations

import pytest

from app.models import DOWN, DRAIN, HIGH, LOW, MOVE_IN, MOVE_OUT, MOVE_SHIFT, RAISE, UP
from app.safety import (
    Config,
    all_branches_completable,
    apply_op,
    completion_plan,
    completable,
    issuable_operations,
    legal_ops,
    make_snap,
    op_locks,
    reachable_snapshots,
    safe_to_admit,
    safe_to_issue,
    validate_issuance,
)


def cfg1(cost=10, recover=5, capacity=40) -> Config:
    return Config(n=1, costs=(cost,), recovers=(recover,), capacity=capacity)


def cfg2(costs=(10, 10), recovers=(5, 5), capacity=40) -> Config:
    return Config(n=2, costs=costs, recovers=recovers, capacity=capacity)


def make(cfg: Config, levels, water, boats):
    return make_snap(cfg, levels, water, boats)


def boat(bid, direction, rank, location):
    return {"id": bid, "direction": direction, "rank": rank, "location": location}


# --------------------------------------------------------------------------
# 基础可完成性
# --------------------------------------------------------------------------

def _is_subsequence(sub, seq):
    it = iter(seq)
    return all(x in it for x in sub)


def test_single_chamber_down_boat_completable():
    s = make(cfg1(), [LOW], 40, [boat(1, DOWN, 0, -1)])
    assert completable(s)
    plan = completion_plan(s)
    # 计划必须合法且最终清空在途船
    cur = s
    for op in plan:
        cur = apply_op(cur, op)
        assert cur is not None
    assert not cur.active_boat_ids()
    # 进闸（低）-> 升水 -> 出闸（高）以该相对次序出现
    assert _is_subsequence([MOVE_IN, RAISE, MOVE_OUT],
                           [op["type"] for op in plan])


def test_single_chamber_up_boat_completable():
    s = make(cfg1(), [HIGH], 40, [boat(1, UP, 0, 1)])
    assert completable(s)
    plan = completion_plan(s)
    cur = s
    for op in plan:
        cur = apply_op(cur, op)
        assert cur is not None
    assert not cur.active_boat_ids()
    # 初始高水位：计划中先出现排水，再入闸、出闸，结束时为低水位
    types = [op["type"] for op in plan]
    assert DRAIN in types
    assert _is_subsequence([MOVE_IN, MOVE_OUT], types)
    assert cur.levels == (LOW,)


def test_apply_raise_spends_and_drain_recovers_with_overflow():
    c = cfg1(cost=10, recover=5, capacity=12)
    s = make(c, [LOW], 10, [])
    s = apply_op(s, {"type": RAISE, "chamber": 0})
    assert s.levels == (HIGH,)
    assert s.water == 0
    s = apply_op(s, {"type": DRAIN, "chamber": 0})
    assert s.levels == (LOW,)
    assert s.water == 5
    # 上限固定，溢出不计入
    s2 = make(c, [HIGH], 10, [])
    s2 = apply_op(s2, {"type": DRAIN, "chamber": 0})
    assert s2.water == 12


def test_no_legal_raise_when_water_insufficient():
    s = make(cfg1(cost=10), [LOW], 9, [])
    assert not any(op["type"] == RAISE for op in legal_ops(s))


# --------------------------------------------------------------------------
# 移船前置条件
# --------------------------------------------------------------------------

def test_move_requires_level_rules():
    c = cfg1()
    # 高水位不能从上游进闸
    s = make(c, [HIGH], 40, [boat(1, DOWN, 0, -1)])
    op = {"type": MOVE_IN, "chamber": 0, "src": -1, "dst": 0, "boat_id": 1}
    assert apply_op(s, op) is None
    # 低水位可以
    s = make(c, [LOW], 40, [boat(1, DOWN, 0, -1)])
    assert apply_op(s, op) is not None


def test_shift_requires_upper_low_lower_high_and_empty_dst():
    c = cfg2()
    s = make(c, [LOW, HIGH], 40, [boat(1, DOWN, 0, 0)])
    op = {"type": MOVE_SHIFT, "chamber": 0, "src": 0, "dst": 1, "boat_id": 1}
    assert apply_op(s, op) is not None
    # 目的闸被占
    s = make(c, [LOW, HIGH], 40,
             [boat(1, DOWN, 0, 0), boat(2, DOWN, 1, 1)])
    assert apply_op(s, op) is None
    # 水位不满足（上方不是低）
    s = make(c, [HIGH, HIGH], 40, [boat(1, DOWN, 0, 0)])
    assert apply_op(s, op) is None


def test_same_direction_boats_keep_register_order_when_entering():
    c = cfg1()
    s = make(c, [LOW], 40,
             [boat(1, DOWN, 0, -1), boat(2, DOWN, 1, -1)])
    late = {"type": MOVE_IN, "chamber": 0, "src": -1, "dst": 0, "boat_id": 2}
    assert apply_op(s, late) is None
    first = {"type": MOVE_IN, "chamber": 0, "src": -1, "dst": 0, "boat_id": 1}
    s2 = apply_op(s, first)
    assert s2 is not None
    # 船1进闸后，船2成为队首，仍不能进（闸被占）
    assert apply_op(s2, late) is None


def test_boat_cannot_skip_cells_or_move_backward():
    c = cfg2()
    s = make(c, [LOW, LOW], 40, [boat(1, DOWN, 0, -1)])
    jump = {"type": MOVE_SHIFT, "chamber": 0, "src": -1, "dst": 1, "boat_id": 1}
    assert apply_op(s, jump) is None


# --------------------------------------------------------------------------
# 安全接纳
# --------------------------------------------------------------------------

def test_admit_second_boat_rejected_when_water_cannot_sustain_both():
    # 单闸：每船一次升水 10，降水只回收 5。
    # 一船可行（12 >= 10）；两船需 2*10-5=15 > 12，必被困住
    c = cfg1(cost=10, recover=5, capacity=12)
    s = make(c, [LOW], 12, [boat(1, DOWN, 0, -1)])
    assert completable(s)
    assert not safe_to_admit(s, [], 2, DOWN, 1)


def test_admit_second_boat_allowed_when_feasible():
    c = cfg2(capacity=40)
    s = make(c, [LOW, LOW], 40, [boat(1, DOWN, 0, -1)])
    assert safe_to_admit(s, [], 2, DOWN, 1)


def test_admit_with_pending_raise_considers_failure_branch():
    # 单闸、水量恰好够一次升水；升水未决时若其成功而船还在闸外，
    # 回收的水不足以再次升水 -> 接纳后存在不可完成分支
    c = cfg1(cost=10, recover=5, capacity=15)
    s = make(c, [LOW], 10, [boat(1, DOWN, 0, -1)])
    pending = [{"type": RAISE, "chamber": 0}]
    # 该升水本身就不应被允许：成功分支会困住船1
    assert not safe_to_issue(s, [], pending[0])
    # 接纳船2后，同样的未决升水也存在不可完成分支
    assert not safe_to_admit(s, pending, 2, DOWN, 1)


# --------------------------------------------------------------------------
# 未决操作枚举与安全下发
# --------------------------------------------------------------------------

def test_reachable_snapshots_enumerate_success_and_failure():
    c = cfg1()
    s = make(c, [LOW], 40, [boat(1, DOWN, 0, -1)])
    pending = [{"type": RAISE, "chamber": 0}]
    snaps = reachable_snapshots(s, pending)
    levels = {sn.levels for sn in snaps}
    assert (LOW,) in levels and (HIGH,) in levels
    waters = {sn.water for sn in snaps}
    assert 40 in waters and 30 in waters


def test_issue_raise_unsafe_when_success_branch_strands_future_boat():
    c = cfg1(cost=10, recover=5, capacity=15)
    s = make(c, [LOW], 10, [boat(1, DOWN, 0, -1)])
    op = {"type": RAISE, "chamber": 0}
    # 成功后：闸高、水 0；降水只能回 5，再也凑不齐 10 的升水
    assert not safe_to_issue(s, [], op)
    assert not any(o["type"] == RAISE for o in issuable_operations(s, []))


def test_issue_safe_when_water_ample():
    c = cfg1(cost=10, recover=5, capacity=40)
    s = make(c, [LOW], 40, [boat(1, DOWN, 0, -1)])
    op = {"type": RAISE, "chamber": 0}
    assert safe_to_issue(s, [], op)


def test_chamber_locks_exclusive():
    c = cfg2()
    s = make(c, [LOW, LOW], 40, [])
    pending = [{"type": RAISE, "chamber": 0}]
    same = {"type": RAISE, "chamber": 0}
    other = {"type": RAISE, "chamber": 1}
    assert validate_issuance(s, pending, same) is not None
    assert validate_issuance(s, pending, other) is None
    # 移船占用相邻两闸
    shift = {"type": MOVE_SHIFT, "chamber": 0, "src": 0, "dst": 1,
             "boat_id": 7}
    assert op_locks(shift) == [0, 1]


def test_raise_reservation_must_leave_enough_water():
    c = Config(n=2, costs=(10, 10), recovers=(5, 5), capacity=15)
    s = make(c, [LOW, LOW], 15, [])
    pending = [{"type": RAISE, "chamber": 0}]
    second = {"type": RAISE, "chamber": 1}
    reason = validate_issuance(s, pending, second)
    assert reason is not None and "water" in reason


def test_all_branches_completable_with_two_pending():
    c = cfg2(capacity=40)
    s = make(c, [LOW, LOW], 40, [boat(1, DOWN, 0, -1)])
    pending = [
        {"type": RAISE, "chamber": 0},
        {"type": RAISE, "chamber": 1},
    ]
    # 两条升水都成功时水剩 20，仍可完成船1（降水+升水循环可行）
    assert all_branches_completable(s, pending)


def test_dfs_never_produces_negative_water():
    """所有合法路径上水量必须始终非负。"""
    c = Config(n=3, costs=(3, 5, 7), recovers=(1, 2, 4), capacity=20)
    s = make(c, [LOW, LOW, LOW], 20,
             [boat(1, DOWN, 0, -1), boat(2, UP, 0, 3)])

    def walk(sn, seen):
        assert sn.water >= 0
        assert all(w is None or w == 1 or w == 2 for w in sn.occ)
        k = sn.key()
        if k in seen:
            return
        seen.add(k)
        for op in legal_ops(sn):
            nxt = apply_op(sn, op)
            assert nxt is not None
            walk(nxt, seen)

    walk(s, set())
