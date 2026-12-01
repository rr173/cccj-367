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

共 150 个测试：`tests/test_safety.py` 覆盖纯领域判定，`tests/test_api.py`
覆盖 HTTP 全流程、回执幂等/冲突、重启持久化与并发串行化，
`tests/test_settlement.py` 覆盖点数结算的记账、回收、更正、签收、
重置与重启边界，`tests/test_duty.py` 覆盖分闸值守的申请/签署/下发、
签署失效与重签、交接单整单核对、回执负责人、重启与班次边界，
`tests/test_sandbox.py` 覆盖盲演沙盘的冻结校验、沙盘隔离、回执顺序、
动态计次、推进幂等、并发串行、分闸值守沙盘与重启恢复。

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
| POST | `/operations/{op_id}/receipt` | 人工回执 `{result}`，`result` 为 `success`/`failure`；值守班次须带 `X-Operator` 且为指令负责人 |
| GET | `/duty/status` | 值守班次：当前值守、各闸值守员、未决指令及回执负责人 |
| POST | `/duty/requests` | 值守班次：提交操作申请（固定内容，不占闸不预留水） |
| GET | `/duty/requests`、`/duty/requests/{id}` | 核对申请与逐闸有效签署 |
| POST | `/duty/requests/{id}/signatures` | 所涉闸当前值守员分别签署 |
| POST | `/duty/requests/{id}/issue` | 请求下发；原下发人重发取回原指令编号 |
| GET | `/duty/handovers`、`/duty/handovers/{id}` | 核对待接收/已提出的交接单 |
| POST | `/duty/handovers`、`/duty/handovers/{id}/accept` | 提出/确认交接单，整单核对、整单生效 |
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

## 分闸值守（中途换人）

演练环境直接提供**已确认的调用人身份**：所有值守接口与启用班次的回执都
通过请求头 `X-Operator: <值守员标识>` 传入，服务不新建账号系统，只核对该
标识是否为本班次开班登记的值守员。

### 启用与开班登记

`/shift/setup` 增加三个字段（`duty_enabled` 缺省 `false`，原有班次不受
影响，继续走直接下发接口）：

```jsonc
{
  // ...原有班次配置...,
  "duty_enabled": true,
  "operators": ["alice", "bob", "carol"],   // 本班次登记的值守员，不可为空/重复
  "chamber_operators": ["alice", "bob"]      // 每闸指定一人；一人可值守多闸
}
```

- 未启用值守的班次：值守接口返回 409，`/operations/level`、`/operations/move`
  与无身份回执完全按原方式工作。
- 启用值守的班次：原直接下发接口返回 409，必须走「申请 → 签署 → 下发」。

### 申请、签署与下发

所涉闸室口径与操作占闸口径一致（`safety.op_locks`）：换水位/入闸/出闸
只看端闸，跨闸移船看源、目的两闸。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/duty/requests` | 提交固定内容申请 `{kind, ...}`，见下 |
| GET | `/duty/requests` | 本班次全部申请及有效签署核对 |
| GET | `/duty/requests/{req_id}` | 单份申请（含逐闸签署有效性） |
| POST | `/duty/requests/{req_id}/signatures` | 当前值守员对自己负责的所涉闸签署 |
| POST | `/duty/requests/{req_id}/issue` | 当前负责任一所涉闸的值守员请求下发 |
| GET | `/duty/status` | 当前值守、各闸值守员、未决指令及回执负责人 |
| GET | `/duty/handovers` | 本人待接收（`incoming`）与提出（`outgoing`）的交接单 |
| POST | `/duty/handovers` | 交班员提出交接单 |
| GET | `/duty/handovers/{id}` | 核对单份交接单 |
| POST | `/duty/handovers/{id}/accept` | 指定接班员确认，整单生效 |

申请体（提交后内容固定，两类字段不可混带）：

```jsonc
// 换水位
{"kind": "level", "chamber": 0, "action": "raise"}   // action: raise/drain
// 移船（位置约定同 /operations/move）
{"kind": "move", "src": -1, "dst": 0, "boat_id": 1}
```

规则要点：

- **分别签署**：所涉各闸当前值守员各自调用签署接口；一次调用签署该人
  当前负责的全部所涉闸。不负责任何所涉闸返回 403；重复签署幂等。
- **签署只代表签署人当时负责的闸室**：服务按「每闸最新签署人 == 该闸
  当前值守员」逐闸判定有效性。闸室交接后旧签署自动失效、接回也需重签；
  未交接闸室的签署继续有效。申请视图的 `signature_validity` 逐闸给出
  `signed_by`、`current_guardian` 与 `valid`，`signature_history` 保留
  全部历史签署可追溯。
- **申请和签署不占闸、不预留水**：未下发前确认态与未决集合都不变化。
- **下发决定**：请求人当前须负责至少一所涉闸（403）；每所涉闸都有当时
  仍有效的签署（否则 409 并列出 `unsigned` 与 `re_sign_needed`）；再叠加
  原有全部准入条件（本地前置、闸室独占、水量预留、全分支可完成性）。
- **一个申请最多一条实际指令**：下发后申请转为 `issued`。本班次内**原
  下发人**重送同一申请的下发请求，取回原 `op_id`（`effect=already_issued`，
  指令已落定也适用）；其他人重送返回 403。
- **下发人是该指令最初的回执负责人**，记录在指令的 `receipt_owner`。

### 交接单

```
POST /duty/handovers
{"to_operator": "bob", "chambers": [0], "transfer_op_ids": [12]}
```

- 交班员只能交出**自己当前负责**的闸室；接班员必须是本班次登记值守员，
  且不能是自己。
- 服务在提案时快照整份清单：所交闸室、**涉及这些闸的全部未决指令及各自
  回执负责人**（同一条跨闸指令只列一次、始终只有一名负责人），以及交班员
  选出的随单转交子集。转交项必须是交班员**自己负责**的相关未决指令。
- 接收时由**指定接班员**确认，服务重新核对整份清单：闸室值守未漂移、
  未决指令集合及负责人与快照完全一致、转交子集仍合法。任一不符即**整单
  拒绝**（交接单标记 `rejected`，错误信息列出漂移项），双方重新核对后
  重新提案。
- 整单在一个事务内生效：闸室值守归接班员，选中指令的回执负责人一并转走；
  **未选入转交的指令仍由原负责人处理，即使此人已交出所涉闸室**。
- 换班不改变已下发指令的占闸、用水预留或结算规则。

### 回执限制

启用值守的班次，`POST /operations/{op_id}/receipt` 必须携带 `X-Operator`，
且只接受该指令 `receipt_owner` 的回执：缺身份 401、非负责人 403。
未启用值守的班次回执无需身份，行为与原版一致。

### 状态码约定

| 码 | 含义 |
| --- | --- |
| 401 | 启用值守但缺少 `X-Operator` 身份 |
| 403 | 身份未在本班次登记，或无权对该闸签署/下发/接收/回执 |
| 404 | 申请/交接单/指令在当前班次不存在 |
| 409 | 规则冲突（签署失效、准入不满足、交接清单漂移、旧接口被禁等） |
| 422 | 开班参数或申请体结构不合法 |

### 并发、持久化与班次边界

- 签署、下发、交接、回执与原所有写请求共用服务内同一把 `RLock`，按到达
  次序串行生效；交接的值守改写与负责人转写在同一 SQLite 事务提交。
- 值守登记、申请、签署（含历史）、交接单与指令负责人全部落盘，重启后
  可继续核对、接收交接、用原指令编号回执。
- 所有值守数据带 `shift_id`：班次重置或重配后，旧班次的申请与交接单在
  新班次查询为 404，不得在新班次生效；旧班次未决指令随班次结束标记
  `abandoned`，不可再回执。

## 盲演沙盘（同一现场、多组独立推演）

教练可以把一次船闸演练的**当前局面冻结成考题**，再从同一考题反复开设
互相独立的沙盘，让多组值班员在不知道故障安排的情况下分别操作。

### 角色与部署配置

- **教练**由部署方通过环境变量 `LOCK_INSTRUCTORS` 配置（逗号分隔的多个
  身份标识），所有教练接口都要求 `X-Operator` 为其中之一，否则 403。
- **参演身份**沿用演练环境已确认的 `X-Operator`；开设沙盘时由教练指定
  允许进入该沙盘的身份清单，不在清单内的身份访问该沙盘一律 403。
- 沙盘回执由**系统按剧本送达**：参演组没有任何手工回执入口，也读不到
  尚未送达的安排。对正式班次的调用全部照常，不受沙盘影响。
- 沙盘库默认放在主库同级的 `sandboxes/` 目录，可用环境变量
  `LOCK_SANDBOX_DIR` 覆盖。

### 冻结考题

`POST /exams`，请求头带教练身份，请求体为考题名称与回执剧本：

```jsonc
{
  "name": "周四盲演-甲",
  "script": {
    "pending_receipts": [
      // 冻结时已存在的未决指令：指定第几个拍次回执及结果
      {"op_id": 7, "receipt_tick": 2, "result": "failure"}
    ],
    "dynamic_receipts": [
      // 开场后才下发的指令：某种动作第几次实际下发时，隔几拍回执
      {"kind": "level", "action": "raise", "chamber": 0,
       "occurrence": 1, "delay": 1, "result": "failure"},
      {"kind": "move", "src": -1, "dst": 0,
       "occurrence": 2, "delay": 3, "result": "success"}
    ]
  }
}
```

冻结在正式班次服务的同一把全局锁内读取全部事实，因此考题快照中的
闸室配置、已确认水位与水量、船位与两端队列、未决指令（含占闸与升水
预留）、以及启用分闸值守时的当前分工和未决指令回执负责人，必然属于
**同一个现场**。

剧本校验规则：

- `receipt_tick` 与 `delay`、`occurrence` 都必须是**正整数**；
- `pending_receipts` 引用的 `op_id` 必须是冻结时刻确实未决的指令，
  引用不存在/非未决指令、或给同一指令重复安排都以 409 拒绝；
- 动态安排中，换水位按**升降种类 + 闸号**区分
  （`level:raise:0`、`level:drain:1`），移船按**起止位置**区分
  （`move:-1:0`）；同一动作键的同一 `occurrence` 重复安排以 409 拒绝；
- 每次**真正生成新指令**才推进对应动作的计次（申请下发重发取回原指令
  不计次），计次在各沙盘内独立保存；
- 没有任何安排匹配的指令，在**下一拍**收到成功回执。

### 开设与推进沙盘

```bash
# 教练从考题开设独立沙盘，指定可进入的参演身份
curl -X POST localhost:8000/sandboxes -H 'X-Operator: coach' \
  -H 'content-type: application/json' \
  -d '{"exam_id": 1, "name": "一组", "operators": ["team1"]}'

# 教练每次请求推进一拍（同沙盘同 request_id 重送返回原推进结果）
curl -X POST localhost:8000/sandboxes/1/advance -H 'X-Operator: coach' \
  -H 'content-type: application/json' -d '{"request_id": "adv-001"}'
```

- 每个沙盘从**第 0 拍**开始，继承冻结未决指令的占闸与升水预留；
  沙盘内新增的登记、申请、交接单与指令编号都只属于本沙盘。
- 推进时，本拍应到的回执按**指令下发先后**（`op_id` 单调）逐条生效，
  沿用原有的成功确认效果与失败处理（失败不改变事实）。
- 派发与推进在同一把锁内按到达次序串行：指令的下发拍次按其取得锁的
  位置计算；任何查询只能看到推进前或整拍完成后的现场。
- 推进是幂等的：同一沙盘带相同 `request_id` 重送，返回首次推进的完整
  结果，已送达回执不会再次生效。
- 沙盘强制关闭点数核算：**点数结算只在正式班次发生**，沙盘动作不产生
  任何结算流水。
- 正式班次继续演进或重置都不影响已冻结的考题；任何时候都能从同一考题
  再开新沙盘，新沙盘仍从第 0 拍的冻结现场开始。

### 参演组接口

所有参演接口路径都以 `/sandboxes/{sandbox_id}` 前缀，规则与正式班次
完全一致（登记/接纳/安全下发/分闸值守/交接），只是数据互相隔离：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/sandboxes/{id}/status` | 本组现场（含当前 `tick`、确认态、未决、可下发、队首） |
| GET | `/sandboxes/{id}/receipts` | 已经送达的回执（未送达安排不可见） |
| GET | `/sandboxes/{id}/operations/{op_id}` | 查询本组单条指令 |
| POST | `/sandboxes/{id}/boats` | 登记候船 |
| POST | `/sandboxes/{id}/admissions` | 接纳队首船 |
| POST | `/sandboxes/{id}/operations/level` | 换水位下发（启用值守时 409，须走申请流程） |
| POST | `/sandboxes/{id}/operations/move` | 移船下发（同上） |
| GET/POST | `/sandboxes/{id}/duty/...` | 分闸值守的状态、申请、签署、下发、交接全套接口 |

### 教练接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/exams` | 冻结当前现场为考题并绑定回执剧本 |
| GET | `/exams`、`/exams/{id}` | 查看考题与剧本 |
| POST | `/sandboxes` | 从考题开设独立沙盘，指定参演身份 |
| GET | `/sandboxes`、`/sandboxes/{id}` | 沙盘清单与进度（含全部回执排期，含未送达） |
| POST | `/sandboxes/{id}/advance` | 推进一拍，体里带调用方编号 `request_id` |

### 持久化与重启

考题与沙盘目录保存在主库，每个沙盘的现场、回执排期、动作计次、已送达
回执与推进令牌保存在各自独立的 SQLite 文件中，全部即时落盘。服务重启
后可凭原沙盘编号继续查询与推进：拍次、确认态与已送达回执完整恢复，
同号推进请求取回原结果，任何已送达回执都不会重复生效；若重启前一拍
推进中途中断，重启后调用恢复流程会补完该拍而不重复记账。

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
