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

# 操作在库内状态：pending / success / failure（直接以字符串存储）

MAX_CHAMBERS = 4
MAX_ACTIVE_BOATS = 8
MAX_CAPACITY = 40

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


class RegisterRequest(BaseModel):
    endpoint: Endpoint
    name: Optional[str] = None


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
