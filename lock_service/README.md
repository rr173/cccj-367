# 梯级船闸值班后端

面向船闸演练的 FastAPI + SQLite 后端。值班员通过它确认两件事：

1. **下一条候船能否接纳**——保证接纳后，新船与所有已接纳但尚未到达的船，
   在任何未决操作的落定结果下，都仍能全部到达目的端；
2. **此刻可下发哪些操作**——换水位（升水/降水）与移船（入闸/过闸/出闸），
   每条可下发操作都通过同样的安全判定。

只接受人工模拟回执，不连接真实设备。启用核算的班次还按实际用水记点数
流水，由参演方核对签收（见「点数结算」）。

## 运行

依赖 Python 3.11+：

```bash
pip install -r requirements.txt
# 数据库路径可用环境变量 LOCK_DB_PATH 覆盖，默认 data/locks.db
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

交互式文档：<http://127.0.0.1:8000/docs>。

## 测试

```bash
pytest
```

共 78 个测试：`tests/test_safety.py` 覆盖纯领域判定，`tests/test_api.py`
覆盖 HTTP 全流程、回执幂等/冲突、重启持久化与并发串行化，
`tests/test_settlement.py` 覆盖点数结算的记账、回收、更正、签收、
重置与重启边界。

## 规则摘要

- 闸室 1–4 个，水位只有低/高；每闸至多一条船，允许带船或空闸换水位。
- 相邻闸通道仅在**上低下高**时可用；上游端入闸要求低水位，
  下游端入闸要求高水位；出端要求与之相反的端闸水位。
- 船只能朝目的端逐格移动，移入的闸须空闲，离开末闸即到达。
- 两端分别按登记顺序排队，只接纳队首；已接纳的同向船仍按登记顺序进闸。
- 升水支出该闸配置的正整数 `cost`；降水回收非负且严格小于 `cost` 的
  `recover`；水池有固定 `capacity`，溢出部分不计入可用水量，班次内无补水。
- 两端合计至多 8 条未到达船，水量上限 ≤ 40。
- 操作下发后、回执前处于**未决**，期间不改变任何已确认事实；互不占用同一
  闸室的操作允许并行，占用同一闸室的操作拒绝下发。
- 升水指令下发时必须按确认水量留足其支出（含其他未决升水的预留）；
  降水只有在成功回执确认后才回补水量。
- 回执可任意先后到达；失败不改变事实；结果未知则保持未决。

## 安全判定（核心）

每次接纳或下发时，枚举所有未决操作 **成功/失败的任意组合**（失败等价于
跳过），对每个落定后的确认状态做一次“可完成性”搜索：是否存在一条全部
成功的操作序列，使当前所有在途船到达。只要有一个落定分支不可完成，
请求就以 409 拒绝。判定“以后可以完成”时，后续操作一律假定成功。

搜索位于 `app/safety.py`，使用两条剪枝保证规模可控（4 闸 8 船最坏约 2 秒）：

- **结构状态记忆化**：状态键为（水位、各闸船位、闸外等待队列），船的身份
  不进键，只保留相对次序信息；
- **水量支配**：同结构下水量越多合法后继只增不减，因此分别记忆“已证明
  可行的最低水量”和“已证明不可行的最高水量”，单调判重。

## 并发与持久化

- 所有写请求在服务内的同一把 `RLock` 中按到达次序串行生效，SQLite 为
  每个状态变更即时提交；
- 配置、船、操作（含 `pending/success/failure`）均落盘，重启后重放全部
  成功回执重建确认水位与水量，船位直接读表；
- `boat_id`、`op_id` 由 SQLite AUTOINCREMENT 延续，重启后可用原指令编号
  回执；重复回执只确认一次（返回 `already_confirmed`），冲突结果返回 409，
  已确认事实不可覆盖。

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/shift/setup` | 班次配置：闸数、初始水位、各闸升水支出/降水回收、水池上限、起始水量 |
| POST | `/shift/reset` | 清空全部数据（演练重置） |
| GET | `/status` | 确认态、未决操作、可下发操作、两端队首及可接纳性 |
| POST | `/boats` | 登记候船 `{endpoint, name?}`，`endpoint` 为 `upstream`/`downstream` |
| POST | `/admissions` | 接纳 `{boat_id}`，仅允许端队列队首 |
| POST | `/operations/level` | 换水位 `{chamber, action}`，`action` 为 `raise`/`drain` |
| POST | `/operations/move` | 移船 `{src, dst, boat_id}`，位置 `-1`=上游端、`N`=下游端、`0..N-1`=闸 |
| GET | `/operations/{op_id}` | 查询单条操作（含状态与占用闸室） |
| POST | `/operations/{op_id}/receipt` | 人工回执 `{result}`，`result` 为 `success`/`failure` |
| GET | `/settlement/flows` | 查流水，可选 `payer`、`unbilled=true`、`shift_id` |
| POST | `/settlement/corrections` | 更正某次升水的付款方 `{request_id, raise_op_id, expected_payer, correct_payer}` |
| GET | `/settlement/bills` | 查账单，可选 `payer` |
| POST | `/settlement/bills` | 签收账单 `{request_id, payer, entry_ids}` |
| GET | `/settlement/bills/{bill_id}` | 按单号取回原明细与净额 |

### `/status` 关键字段

```jsonc
{
  "configured": true,
  "chamber_count": 2,
  "confirmed": {
    "water": 30, "capacity": 40,
    "levels": ["high", "low"],
    "chambers": [null, 3],          // 各闸确认承载的船号
    "arrived_boat_ids": [1]
  },
  "boats": [
    {"boat_id": 3, "origin": "downstream", "direction": "up", "rank": 0,
     "admitted": true, "arrived": false, "location": 1}
  ],
  "pending_operations": [
    {"op_id": 7, "type": "raise", "chamber": 0, "src": null, "dst": null,
     "boat_id": null, "locks": [0]}
  ],
  "issuable_operations": [ /* 结构同上，当前可安全下发的操作 */ ],
  "next_at_endpoint": {
    "upstream": {"boat_id": 2, "name": "B", "can_admit": true, "reason": null},
    "downstream": null
  }
}
```

`location` 约定：`-1` 上游端外、`N` 下游端外、`0..N-1` 所在闸、
到达后为 `null`。

## 典型演练流程

```bash
# 1. 配置 2 闸班次
curl -X POST localhost:8000/shift/setup -H 'content-type: application/json' -d '{
  "chamber_count": 2, "initial_levels": ["low","low"],
  "costs": [10,10], "recovers": [5,5],
  "capacity": 40, "initial_water": 40}'

# 2. 登记并接纳
curl -X POST localhost:8000/boats -H 'content-type: application/json' \
  -d '{"endpoint":"upstream","name":"A"}'
curl -X POST localhost:8000/admissions -H 'content-type: application/json' \
  -d '{"boat_id":1}'

# 3. 下发入闸，再人工回执
OP=$(curl -s -X POST localhost:8000/operations/move \
  -H 'content-type: application/json' \
  -d '{"src":-1,"dst":0,"boat_id":1}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["op_id"])')
curl -X POST localhost:8000/operations/$OP/receipt \
  -H 'content-type: application/json' -d '{"result":"success"}'

# 4. 任何时候查看确认态/未决/可下发/可否接纳
curl -s localhost:8000/status | python3 -m json.tool
```

## 目录

```
app/
  models.py    请求模型与领域常量
  safety.py    纯领域逻辑：操作语义、可完成性搜索、安全判定（无 IO）
  storage.py   SQLite 持久化
  service.py   串行化、确认态缓存、接纳/下发/回执业务
  main.py      FastAPI 路由
tests/         单元与端到端测试
```

## 点数结算

启用核算的班次（`/shift/setup` 时 `accounting_enabled: true`）在回执生效的
同一事务里记账，每单位水一个点数。未启用核算的班次与旧班次不产生任何流水，
历史回执也不补记。

### 付款方

- 登记船时用 `payer` 指定付款方；省略、为空或空白则归值班公账 `"public"`。
- 空闸操作（闸内无船）归 `"public"`。
- 付款方只影响记账，**不参与**原有的通行准入与安全判定。

### 流水

每条流水含 `flow_id`、`shift_id`、`chamber`、`op_id`（对应回执）、
`source_raise_op_id`、`counter_op_id`、`payer` 与带符号 `amount`
（正数支出、负数退补）。

| kind | 触发 | amount | payer |
| --- | --- | --- | --- |
| `raise_expense` | 升水**首次**确认成功 | `+cost` | 当时闸内船的付款方，空闸为 `public` |
| `drain_refund` | 该闸**首次**成功降水 | `-实际回收量` | 上次升水的付款方（即使船已离开） |
| `correction_credit` | 更正 | `-应转移额` | 旧付款方 |
| `correction_charge` | 更正 | `+应转移额` | 新付款方 |

- **满池溢出不计**：实际回收量 = `min(recover, capacity - 降水前水量)`。
- **初始高位闸**：班次初始就是高位的闸，首次降水回收归 `public`。
- **一次升水对应一次回收**：升水打开该闸的回收周期，其后第一次成功降水
  按上述规则退补；该次升水累计回收不超过其 `cost`。
- 未决、失败或重送的回执都不新增流水；成功回执重送返回
  `already_confirmed` 且不重复记账。

### 更正归属

```
POST /settlement/corrections
{"request_id": "corr-1", "raise_op_id": 7,
 "expected_payer": "alice", "correct_payer": "bob"}
```

- `expected_payer` 必须等于该次升水**当前**的付款方，否则 409；
  这用于防止覆盖他人的并发更正。
- 应转移额 = `max(0, cost - 已记回收)`。分别向旧方记 `-transfer`、
  向新方记 `+transfer`；`transfer` 为 0 时只改归属、不转账。
- 原流水与已签收账单**保持原样**；之后才发生的降水回收归更正后的付款方。
- 同一 `request_id` 重试返回原结果且不再转账；同号异参 409。
- 班次重置后仍可更正过去的升水，只要该升水在核算下已记流水。

### 账单签收

```
GET  /settlement/flows?payer=alice&unbilled=true
POST /settlement/bills
{"request_id": "bill-1", "payer": "alice", "entry_ids": [3, 5]}
GET  /settlement/bills/1
```

- 只签收付款方**自己的**未结流水；净额 = 所提交流水 `amount` 之和。
- 提交范围里若有一条已结单、重复列出或不属于该付款方，**整张账单不生效**
  （分别 409/409/409，未知流水 404），不会出现部分结单。
- 签收后这些流水不再出现在 `unbilled=true` 结果中，后来到的流水留给下次
  结算。
- 重复发送同一签收请求（同 `request_id` 同参数）取回**原单**；同号异参 409。

### 并发、重置与重启

- 回执、更正、签收与重置都在服务内同一把锁中按到达次序串行生效；
  回执生效与对应流水、账单写入 SQLite 的同一事务提交，因此每张账单与
  流水都对应一个可解释的生效顺序。
- 服务重启后从库中重建确认态；已记流水、账单与请求编号均可继续查询与
  幂等重试。
- 班次重置会结束旧班次：清空配置/船与未决操作，但**保留历史流水与账单**，
  过去的升水仍可更正；旧班次未发生的降水回收随班次结束，不会记到新班次。
- 核算班次的操作编号（`op_id`）跨班次、跨重启都不复用。
