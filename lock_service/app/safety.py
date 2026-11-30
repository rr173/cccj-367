"""船闸通行的纯领域逻辑与安全判定。

位置编码：
  -1       上游端外（闸外等待 / 上行船的目的端）
  0..n-1   闸室下标，0 为最上游闸
  n        下游端外（闸外等待 / 下行船的目的端）

所有判定只基于“已确认事实”。未决操作通过枚举其成功/失败的全部
落定组合来考虑；未来操作在可完成性判定中一律假定成功。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Optional

from .models import (
    DOWN,
    DRAIN,
    HIGH,
    LOW,
    MOVE_IN,
    MOVE_OUT,
    MOVE_SHIFT,
    RAISE,
    UP,
)


@dataclass(frozen=True)
class Config:
    n: int
    costs: tuple[int, ...]
    recovers: tuple[int, ...]
    capacity: int


@dataclass
class Snap:
    """某一时刻的完整确认状态（到达的船不在快照内）。"""

    cfg: Config
    levels: tuple[str, ...]
    occ: tuple[Optional[int], ...]   # 各闸承载的船号，None 为空闸
    water: int
    waiting: dict[int, int]          # 闸外等待船号 -> 端位置(-1 或 n)
    bdir: dict[int, str]             # 船号 -> 方向
    brank: dict[int, int]            # 船号 -> 同端登记序号

    def key(self) -> tuple:
        return (
            self.levels,
            self.occ,
            self.water,
            tuple(sorted(self.waiting.items())),
        )

    def struct_key(self) -> tuple:
        """不含水量的结构键：同结构下水量越多越优（支配关系）。"""
        return (
            self.levels,
            self.occ,
            tuple(sorted(self.waiting.items())),
        )

    def active_boat_ids(self) -> list[int]:
        ids = [b for b in self.occ if b is not None]
        ids.extend(self.waiting.keys())
        return ids


def pos_of(snap: Snap, boat_id: int) -> Optional[int]:
    if boat_id in snap.waiting:
        return snap.waiting[boat_id]
    for i, b in enumerate(snap.occ):
        if b == boat_id:
            return i
    return None


def make_snap(cfg: Config, levels, water, boats) -> Snap:
    """boats: 仅含已接纳且未到达的船 [{id, direction, rank, location}]。"""
    waiting: dict[int, int] = {}
    bdir: dict[int, str] = {}
    brank: dict[int, int] = {}
    occ_list: list[Optional[int]] = [None] * cfg.n
    for b in boats:
        bid = b["id"]
        bdir[bid] = b["direction"]
        brank[bid] = b["rank"]
        loc = b["location"]
        if loc == -1 or loc == cfg.n:
            waiting[bid] = loc
        else:
            occ_list[loc] = bid
    return Snap(
        cfg=cfg,
        levels=tuple(levels),
        occ=tuple(occ_list),
        water=water,
        waiting=waiting,
        bdir=bdir,
        brank=brank,
    )


# ---------------------------------------------------------------------------
# 操作应用（成功语义）；不满足前置条件返回 None
# ---------------------------------------------------------------------------

def apply_op(snap: Snap, op: dict) -> Optional[Snap]:
    t = op["type"]
    cfg = snap.cfg

    if t == RAISE:
        i = op["chamber"]
        if snap.levels[i] != LOW or snap.water < cfg.costs[i]:
            return None
        levels = list(snap.levels)
        levels[i] = HIGH
        return replace(snap, levels=tuple(levels), water=snap.water - cfg.costs[i])

    if t == DRAIN:
        i = op["chamber"]
        if snap.levels[i] != HIGH:
            return None
        levels = list(snap.levels)
        levels[i] = LOW
        new_water = min(cfg.capacity, snap.water + cfg.recovers[i])
        return replace(snap, levels=tuple(levels), water=new_water)

    # ---- 移船 ----
    bid = op["boat_id"]
    src = op["src"]
    dst = op["dst"]
    if bid not in snap.bdir:
        return None
    if pos_of(snap, bid) != src:
        return None
    direction = snap.bdir[bid]
    if direction == DOWN and dst != src + 1:
        return None
    if direction == UP and dst != src - 1:
        return None

    n = cfg.n
    if t == MOVE_IN:
        if snap.occ[dst] is not None:
            return None
        # 同向船按登记顺序进闸：同端等待者中序号必须最小
        for other, end_pos in snap.waiting.items():
            if end_pos == src and snap.brank[other] < snap.brank[bid]:
                return None
        need = LOW if dst == 0 else HIGH
        if snap.levels[dst] != need:
            return None
        waiting = dict(snap.waiting)
        del waiting[bid]
        occ = list(snap.occ)
        occ[dst] = bid
        return replace(snap, occ=tuple(occ), waiting=waiting)

    if t == MOVE_OUT:
        need = HIGH if dst == n else LOW
        if snap.levels[src] != need:
            return None
        occ = list(snap.occ)
        occ[src] = None
        # 到达目的端：船离开快照
        return replace(snap, occ=tuple(occ))

    # MOVE_SHIFT：上方闸低、下方闸高，目的闸空闲
    upper, lower = min(src, dst), max(src, dst)
    if snap.levels[upper] != LOW or snap.levels[lower] != HIGH:
        return None
    if snap.occ[dst] is not None:
        return None
    occ = list(snap.occ)
    occ[src] = None
    occ[dst] = bid
    return replace(snap, occ=tuple(occ))


# ---------------------------------------------------------------------------
# 合法操作枚举（用于可完成性搜索与“可下发操作”展示）
# ---------------------------------------------------------------------------

def legal_ops(snap: Snap) -> list[dict]:
    """合法操作；移船优先，便于搜索快速命中可行解。"""
    cfg = snap.cfg
    n = cfg.n
    moves: list[dict] = []
    levels: list[dict] = []

    for bid in snap.active_boat_ids():
        p = pos_of(snap, bid)
        direction = snap.bdir[bid]
        if direction == DOWN:
            if p == -1:
                op = {"type": MOVE_IN, "chamber": 0, "src": -1, "dst": 0,
                      "boat_id": bid}
            elif p == n - 1:
                op = {"type": MOVE_OUT, "chamber": n - 1, "src": n - 1,
                      "dst": n, "boat_id": bid}
            else:
                op = {"type": MOVE_SHIFT, "chamber": p, "src": p,
                      "dst": p + 1, "boat_id": bid}
        else:
            if p == n:
                op = {"type": MOVE_IN, "chamber": n - 1, "src": n,
                      "dst": n - 1, "boat_id": bid}
            elif p == 0:
                op = {"type": MOVE_OUT, "chamber": 0, "src": 0, "dst": -1,
                      "boat_id": bid}
            else:
                op = {"type": MOVE_SHIFT, "chamber": p, "src": p,
                      "dst": p - 1, "boat_id": bid}
        if apply_op(snap, op) is not None:
            moves.append(op)

    for i in range(n):
        if snap.levels[i] == LOW and snap.water >= cfg.costs[i]:
            levels.append({"type": RAISE, "chamber": i, "src": None,
                           "dst": None, "boat_id": None})
        if snap.levels[i] == HIGH:
            levels.append({"type": DRAIN, "chamber": i, "src": None,
                           "dst": None, "boat_id": None})
    return moves + levels


# ---------------------------------------------------------------------------
# 可完成性：是否存在一条全部成功的操作序列，使所有在途船到达
# ---------------------------------------------------------------------------

def completable(snap: Snap, memo: Optional[dict] = None,
                on_stack: Optional[set] = None) -> bool:
    """是否存在全成功序列使所有在途船到达。

    水量单调性（同结构：水位/船位/等待队列相同）：
      * 水量越多，合法后继只增不减（升水门槛更宽松，降水回收只取决于
        闸与上限），故 w 下可行则任意 w' >= w 下也可行；
      * 反之 w 下不可行，则任意 w' <= w 下也不可行。
    memo 因而分别记录每个结构“已证明可行的最低水量” true_min 与
    “已证明不可行的最高水量” false_max，并可在同一确认态出发的多次
    搜索之间共享；on_stack 仅在单次 DFS 内用于斩断循环。
    """
    memo = {} if memo is None else memo
    on_stack = set() if on_stack is None else on_stack
    true_min: dict[tuple, int] = memo.setdefault("true_min", {})
    false_max: dict[tuple, int] = memo.setdefault("false_max", {})

    def dfs(s: Snap) -> bool:
        if not s.active_boat_ids():
            return True
        k = s.struct_key()
        if k in true_min and true_min[k] <= s.water:
            return True
        if k in false_max and false_max[k] >= s.water:
            return False
        if k in on_stack:
            return False  # 回到祖先结构：该路径是循环，不带来进展
        on_stack.add(k)
        for op in legal_ops(s):
            nxt = apply_op(s, op)
            if nxt is not None and dfs(nxt):
                on_stack.discard(k)
                if k not in true_min or s.water < true_min[k]:
                    true_min[k] = s.water
                return True
        on_stack.discard(k)
        if k not in false_max or s.water > false_max[k]:
            false_max[k] = s.water
        return False

    return dfs(snap)


def completion_plan(snap: Snap) -> Optional[list[dict]]:
    """返回一条可完成的操作序列（调试/测试用），不可完成返回 None。"""
    true_min: dict[tuple, int] = {}
    false_max: dict[tuple, int] = {}
    on_stack: set[tuple] = set()
    path: list[dict] = []

    def dfs(s: Snap) -> bool:
        if not s.active_boat_ids():
            return True
        k = s.struct_key()
        if k in true_min and true_min[k] <= s.water:
            return True
        if k in false_max and false_max[k] >= s.water:
            return False
        if k in on_stack:
            return False
        on_stack.add(k)
        for op in legal_ops(s):
            nxt = apply_op(s, op)
            if nxt is None:
                continue
            path.append(op)
            if dfs(nxt):
                on_stack.discard(k)
                if k not in true_min or s.water < true_min[k]:
                    true_min[k] = s.water
                return True
            path.pop()
        on_stack.discard(k)
        if k not in false_max or s.water > false_max[k]:
            false_max[k] = s.water
        return False

    return path if dfs(snap) else None


# ---------------------------------------------------------------------------
# 未决操作的全部落定组合
# ---------------------------------------------------------------------------

def reachable_snapshots(snap: Snap, pending: list[dict]) -> list[Snap]:
    """枚举 pending 中每条操作成功/失败的任意组合所形成的确认状态。

    已下发操作之间闸室占用互不相交，其成功在任何落定顺序下都可应用；
    失败等价于跳过。
    """
    found: dict[tuple, Snap] = {}

    def rec(i: int, s: Snap) -> None:
        if i == len(pending):
            found.setdefault(s.key(), s)
            return
        rec(i + 1, s)  # 该回执失败
        ok = apply_op(s, pending[i])
        if ok is not None:
            rec(i + 1, ok)

    rec(0, snap)
    return list(found.values())


def all_branches_completable(snap: Snap, pending: list[dict],
                             memo: Optional[dict] = None) -> bool:
    memo = {} if memo is None else memo
    return all(completable(s, memo, set())
               for s in reachable_snapshots(snap, pending))


# ---------------------------------------------------------------------------
# 下发 / 接纳的本地前置条件与安全判定
# ---------------------------------------------------------------------------

def op_locks(op: dict) -> list[int]:
    t = op["type"]
    if t in (RAISE, DRAIN, MOVE_IN, MOVE_OUT):
        return [op["chamber"]]
    return sorted({op["src"], op["dst"]})  # MOVE_SHIFT


def validate_issuance(snap: Snap, pending: list[dict], op: dict) -> Optional[str]:
    """返回 None 表示本地前置条件满足，否则返回拒绝原因。"""
    cfg = snap.cfg
    n = cfg.n

    # 结构合法性
    t = op["type"]
    if t in (RAISE, DRAIN):
        i = op["chamber"]
        if not (0 <= i < n):
            return "chamber out of range"
    else:
        src, dst, bid = op["src"], op["dst"], op["boat_id"]
        if src is None or dst is None or bid is None:
            return "move requires src, dst and boat_id"
        if not (-1 <= src <= n and -1 <= dst <= n) or src == dst:
            return "src/dst out of range or equal"
        direction = snap.bdir.get(bid)
        if direction is None:
            return "boat not active"
        if direction == DOWN and dst != src + 1:
            return "boat can only move one cell toward its destination"
        if direction == UP and dst != src - 1:
            return "boat can only move one cell toward its destination"
        expected = {MOVE_IN, MOVE_SHIFT, MOVE_OUT}
        if t not in expected:
            return "bad move type"

    # 闸室独占
    busy: set[int] = set()
    for p in pending:
        busy.update(op_locks(p))
    locks = op_locks(op)
    if any(i in busy for i in locks):
        return "a pending operation already locks one of the chambers"

    # 确认态前置条件（水位、空位、船位、顺序、当前水量）
    if apply_op(snap, op) is None:
        return "operation preconditions not met on confirmed state"

    # 升水指令下发时必须留足支出（含所有未决升水）
    if t == RAISE:
        reserved = sum(cfg.costs[p["chamber"]] for p in pending if p["type"] == RAISE)
        if snap.water < reserved + cfg.costs[op["chamber"]]:
            return "not enough water reserved for this raise"
    return None


def safe_to_issue(snap: Snap, pending: list[dict], op: dict,
                  memo: Optional[dict] = None) -> bool:
    """下发后，无论未决操作（含本条）如何落定，在途船都必须仍可全部到达。"""
    memo = {} if memo is None else memo
    s2 = apply_op(snap, op)
    if s2 is None:
        return False
    # 本条失败：旧未决的全部落定
    if not all_branches_completable(snap, pending, memo):
        return False
    # 本条成功：在新确认态上旧未决的全部落定
    if not all_branches_completable(s2, pending, memo):
        return False
    return True


def safe_to_admit(snap: Snap, pending: list[dict], boat_id: int,
                  direction: str, rank: int,
                  memo: Optional[dict] = None) -> bool:
    """接纳后（船在出发端等待），全部未决落定组合下仍可完成通行。"""
    memo = {} if memo is None else memo
    loc = -1 if direction == DOWN else snap.cfg.n
    s2 = replace(
        snap,
        waiting={**snap.waiting, boat_id: loc},
        bdir={**snap.bdir, boat_id: direction},
        brank={**snap.brank, boat_id: rank},
    )
    return all_branches_completable(s2, pending, memo)


def issuable_operations(snap: Snap, pending: list[dict]) -> list[dict]:
    """当前确认态上所有本地合法且通过安全判定的可下发操作。"""
    out: list[dict] = []
    memo: dict = {}  # 同一次状态查询内的所有搜索共享支配记忆
    # 与具体候选无关的基线检查：本条失败时旧未决的全部落定
    if not all_branches_completable(snap, pending, memo):
        return out
    for op in legal_ops(snap):
        if validate_issuance(snap, pending, op) is not None:
            continue
        s2 = apply_op(snap, op)
        if s2 is not None and all_branches_completable(s2, pending, memo):
            out.append(op)
    return out
