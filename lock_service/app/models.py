"""请求 / 响应数据模型与领域常量。"""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

# 闸室水位
LOW = "low"
HIGH = "high"
LEVELS = (LOW, HIGH)

# 端点
UPSTREAM = "upstream"
DOWNSTREAM = "downstream"
ENDS = (UPSTREAM, DOWNSTREAM)

# 方向（按目的端命名）
DOWN = "down"   # 上游 -> 下游
UP = "up"       # 下游 -> 上游

# 操作类型
RAISE = "raise"      # 升水（低 -> 高），支出 cost
DRAIN = "drain"      # 降水（高 -> 低），回收 recover
MOVE_IN = "move_in"      # 端点 -> 首闸
MOVE_SHIFT = "move_shift"  # 相邻闸之间
MOVE_OUT = "move_out"    # 末闸 -> 端点

# 结算流水类型（amount 带符号：正数为向付款方记支出，负数为向付款方退补）
RAISE_EXPENSE = "raise_expense"
DRAIN_REFUND = "drain_refund"
CORRECTION_CREDIT = "correction_credit"
CORRECTION_CHARGE = "correction_charge"

# 未指定付款方的船、空闸操作与初始高位闸的首次回收都归值班公账
PUBLIC_ACCOUNT = "public"

# 操作在库内状态：pending / success / failure / abandoned（直接以字符串存储）

# 值守流程
DUTY_HEADER = "X-Operator"  # 演练环境直接提供的已确认调用人身份
HANDOVER_PROPOSED = "proposed"
HANDOVER_ACCEPTED = "accepted"
HANDOVER_REJECTED = "rejected"

MAX_CHAMBERS = 4
MAX_ACTIVE_BOATS = 8
MAX_CAPACITY = 40
MAX_NAME_LEN = 200

Endpoint = Literal["upstream", "downstream"]
Level = Literal["low", "high"]
ReceiptResult = Literal["success", "failure"]


class ShiftSetupRequest(BaseModel):
    chamber_count: int = Field(ge=1, le=MAX_CHAMBERS)
    initial_levels: list[Level] = Field(description="各闸初始水位，长度等于 chamber_count")
    costs: list[int] = Field(description="各闸升水支出（正整数）")
    recovers: list[int] = Field(description="各闸降水回收（非负，且少于同闸升水支出）")
    capacity: int = Field(gt=0, le=MAX_CAPACITY, description="水池上限（固定）")
    initial_water: int = Field(ge=0, description="班次起始水量（不超过上限）")
    accounting_enabled: bool = Field(
        default=False,
        description="是否启用点数核算；关闭时行为与原版一致，不产生任何结算流水",
    )
    duty_enabled: bool = Field(
        default=False,
        description="是否启用分闸值守；关闭时班次完全按原方式操作",
    )
    operators: list[str] = Field(
        default_factory=list,
        description="duty_enabled=true 时开班登记的值守员标识，不可为空、不可重复",
    )
    chamber_operators: list[str] = Field(
        default_factory=list,
        description="duty_enabled=true 时各闸指定值守员，长度等于 chamber_count，"
                    "值必须来自 operators；一人可值守多闸",
    )


class RegisterRequest(BaseModel):
    endpoint: Endpoint
    name: Optional[str] = None
    payer: Optional[str] = Field(
        default=None, min_length=1, max_length=200,
        description="付款方标识；省略或为空表示值班公账（public）",
    )


class AdmitRequest(BaseModel):
    boat_id: int


class LevelOpRequest(BaseModel):
    chamber: int = Field(ge=0, description="闸室下标，0 为最上游闸")
    action: Literal["raise", "drain"]


class MoveOpRequest(BaseModel):
    src: int = Field(description="源位置：-1=上游端，N=下游端，0..N-1=闸室下标")
    dst: int = Field(description="目的位置：-1=上游端，N=下游端，0..N-1=闸室下标")
    boat_id: int


class ReceiptRequest(BaseModel):
    result: ReceiptResult


class CorrectionRequest(BaseModel):
    request_id: str = Field(min_length=1, max_length=200,
                            description="调用方请求编号；同号异参拒绝")
    raise_op_id: int = Field(description="要更正归属的那次成功升水操作号")
    expected_payer: str = Field(min_length=1, max_length=200,
                                description="预期的当前付款方，用于乐观并发校验")
    correct_payer: str = Field(min_length=1, max_length=200,
                               description="更正后的付款方")


class BillCreateRequest(BaseModel):
    request_id: str = Field(min_length=1, max_length=200,
                            description="调用方请求编号；同号异参拒绝，同参重送取回原单")
    payer: str = Field(min_length=1, max_length=200)
    entry_ids: list[int] = Field(min_length=1,
                                 description="本次签收的未结流水编号；重复列出整单无效")


# ---------------------------------------------------------------------------
# 分闸值守流程
# ---------------------------------------------------------------------------
class DutyRequestCreate(BaseModel):
    kind: Literal["level", "move"] = Field(
        description="申请类型：level=换水位，move=移船；提交后内容固定不可变")
    chamber: Optional[int] = Field(default=None, ge=0,
                                   description="换水位申请的目标闸室")
    action: Optional[Literal["raise", "drain"]] = Field(
        default=None, description="换水位动作")
    src: Optional[int] = Field(default=None, description="移船源位置")
    dst: Optional[int] = Field(default=None, description="移船目的位置")
    boat_id: Optional[int] = Field(default=None, description="移船涉及的船号")


class HandoverCreateRequest(BaseModel):
    to_operator: str = Field(min_length=1, max_length=MAX_NAME_LEN,
                             description="指定接班员，必须是本班次登记的值守员")
    chambers: list[int] = Field(
        min_length=1, description="本次要交出的闸室；提交时全部须由交班员负责")
    transfer_op_ids: list[int] = Field(
        default_factory=list,
        description="从自己负责的相关未决指令中选出、随本次交接转给对方的指令；"
                    "未选入的仍由原负责人收尾")


# ---------------------------------------------------------------------------
# 盲演沙盘
# ---------------------------------------------------------------------------
class PendingReceiptRule(BaseModel):
    """冻结时未决指令的回执安排：第几拍回执及结果。"""
    op_id: int
    receipt_tick: int = Field(gt=0, description="回执拍次，正整数")
    result: ReceiptResult


class DynamicLevelRule(BaseModel):
    """开场后下发的换水位指令安排，按升降种类与闸号区分。"""
    kind: Literal["level"]
    action: Literal["raise", "drain"]
    chamber: int = Field(ge=0)
    occurrence: int = Field(gt=0, description="该动作第几次实际下发，正整数")
    delay: int = Field(gt=0, description="隔几拍回执，正整数")
    result: ReceiptResult


class DynamicMoveRule(BaseModel):
    """开场后下发的移船指令安排，按起止位置区分。"""
    kind: Literal["move"]
    src: int
    dst: int
    occurrence: int = Field(gt=0)
    delay: int = Field(gt=0)
    result: ReceiptResult


class FreezeScript(BaseModel):
    pending_receipts: list[PendingReceiptRule] = Field(default_factory=list)
    dynamic_receipts: list[dict] = Field(
        default_factory=list,
        description="动态回执安排；kind=level/move，具体字段由服务端按 kind 校验")


class FreezeExamRequest(BaseModel):
    name: Optional[str] = Field(default=None, max_length=MAX_NAME_LEN)
    script: FreezeScript = Field(default_factory=FreezeScript)


class OpenSandboxRequest(BaseModel):
    exam_id: int
    name: Optional[str] = Field(default=None, max_length=MAX_NAME_LEN)
    operators: list[str] = Field(
        min_length=1,
        description="允许进入本沙盘的参演身份；启用值守时须来自冻结的登记值守员")


class AdvanceRequest(BaseModel):
    request_id: str = Field(min_length=1, max_length=200,
                            description="调用方推进编号；同沙盘同号重送返回原结果")
