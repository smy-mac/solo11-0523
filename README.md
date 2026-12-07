# pvshade 光伏训练交班簿

用 Python 3.11+、SQLite 和本地 JSON 记录虚构训练场的跟踪姿态、组串工作点与供能实绩。训练规则在 `pvshade/rules.py`，结果仅解释离散训练模型。实际工程设计、设备操作和法规合规判断超出其用途。

## 运行

在仓库根目录执行。用不同的空库运行初始化、夹具和演示。

```sh
scratch=$(mktemp -d /tmp/pvshade.XXXXXX)
python3 -B -m pvshade --help
python3 -B -m pvshade tracker --help
python3 -B -m pvshade circuit --help
python3 -B -m pvshade dispatch --help
python3 -B -m pvshade --db "$scratch/site.db" init
python3 -B -m pvshade --db "$scratch/demo.db" demo
python3 -B -m pvshade --db "$scratch/demo.db" audit
for system in tracker circuit dispatch; do
  for case in normal failure; do
    python3 -B -m pvshade --db "$scratch/$system-$case.db" "$system" fixture --case "$case"
  done
done
python3 -B -m unittest
```

演示的 A 库保存在指定路径，B 和 C 使用演示自动清理的临时库。输出保留每个场景的持久化查询和重放结论。独立电路的期初受光标为 `synthetic_light`。独立调度的期初工作点标为 `synthetic_array`，由相同的接线校验和工作点枚举生成。

## 请求与查询

日常写入命令通过 `--input 路径` 接收 UTF-8 JSON 对象。每个对象都须提供唯一非空字符串 `event_id`。以下表格中 `?` 表示可省略。`time`、`start`、`end`、`cut`、`cursor` 和版本号为非负整数，时长严格为正。`target` 和 `inventory` 接受整数或 `"分子/分母"` 字符串，也接受整数字符串。等值分数归一化。`init` 单独支持省略整个 `--input`，默认事件为 `init`。

| 命令 | 业务字段 | 前置条件和效果 |
| --- | --- | --- |
| `init` | `mode?`, `array?`, `time?`, `strings?`, `inventory?` | 空库。默认 `linked`、`training`、0 秒、一条 `S1:[R1,R2,R3]` 串、0 J。`mode` 还可为 `tracker`、`circuit`、`dispatch`。`strings` 是串编号到三个段名的对象，段名为 `F1` 至 `F3`、`R1` 至 `R3`，每段只接一串。调度期初库存可取 0 至 18000 J。 |
| `tracker sun` | `time`, `slot` | 记录 `east`、`noon` 或 `west` 的观察，档位变化发布双排受光。 |
| `tracker plan` | `time`, `row`, `move`, `target`, `version?` | `row` 为 `F` 或 `R`。`move` 是新计划号，`target` 是 -25、0 或 25 度。保存当前实位版本，给出按计划角度预览。 |
| `tracker begin` | `time`, `move` | 同一实位版本、非同角且相邻两排均未锁定、均无转位占用。 |
| `tracker lock` / `unlock` | `time`, `row` | 记录锁状态。相邻任一排转位在途时禁止新增锁。 |
| `tracker receipt` | `time`, `move`, `outcome`, `angle` | 在途计划的终态回执。`arrived` 实测角等于计划目标，`jammed` 接受任一合法实测角，`cancelled` 实测角等于开工角。事件 ID 标识回执。 |
| `circuit bypass` | `time`, `segment`, `revision`, `state` | 已接入段的当前预期旁路修订，期初为 1。`state` 为 `open` 或 `healthy`，后者也用于修复。 |
| `circuit solve` | 无额外字段 | 求解或复用当前输入签名的工作点。结果 `point.id` 用于调度，复用时沿用原点 ID。 |
| `dispatch plan` | `step`, `start`, `end`, `target` | 新业务步号和非空区间。可提前计划。 |
| `dispatch settle` | `step`, `point`, `cut?`, `outage?`, `array?` | 已计划步从前沿开工，引用当前签名中合格的最优工作点。如提交中断，`cut` 须在开工与原终点之间，并提供 `outage` 回执名。`array` 若提供须匹配本站阵列名。 |
| `dispatch offline` | `step`, `outage` | 从前沿结清已计划区间，`outage` 是停供回执名，库存保持原值，逆变回冷。 |
| `dispatch resume` | `step`, `cursor`, `time`, `point?`, `cut?`, `outage?`, `target?`, `array?` | 原步暂停且 `cursor` 与当前游标一致。恢复时刻在游标至原终点之间。恢复发电须提供当前点，恰好恢复到终点可省略。`target` 若提供须等于原目标。继续断电可提交新的 `cut` 和 `outage`。 |
| `dispatch stop` | `time`, `receipt` | 当前前沿无未完成步。`receipt` 为停机回执名。 |
| `backfill review` | `anchor`, `recorders`, `entries`, `policy?` | 只读离线核定，不写主账。在内存沙箱中按各记录器内部顺序重放，找出可整体接在交班事件号 `anchor` 之后的最大可入账动作链；跨记录器先后只由动作能否成立、回执能否复现决定。默认 `power_first`，可选 `trace_first`。 |
| `backfill confirm` | `event_id`, `plan` | 把核定结果作为一笔复合事务接到原交班位置；入账前重算指纹并在沙箱复算，主账已有新业务写入则返回 `stale_backfill`。同一 `event_id` 重送只取原回执。 |

联办库的太阳、转位和旁路动作都在当前前沿登记，同一时刻按事件 `seq` 排序。停电后先登记断点处修复，再恢复。需要跨过空白时先计划并记录停供。独立跟踪或电路库按非递减的事件时刻受理。跟踪实位版本仅随实测角变化，锁状态通过实时互锁和自己的事件历史保留。旁路状态不变时保留本次回执，沿用原实况版本。

以下命令在上方初始化的 `site.db` 上结清首个带电片段。

```sh
printf '%s\n' '{"event_id":"point-1"}' > "$scratch/solve.json"
python3 -B -m pvshade --db "$scratch/site.db" circuit solve --input "$scratch/solve.json"
printf '%s\n' '{"event_id":"plan-1","step":"shift-1","start":0,"end":10,"target":"160"}' > "$scratch/plan.json"
python3 -B -m pvshade --db "$scratch/site.db" dispatch plan --input "$scratch/plan.json"
printf '%s\n' '{"event_id":"settle-1","step":"shift-1","point":"point-1"}' > "$scratch/settle.json"
python3 -B -m pvshade --db "$scratch/site.db" dispatch settle --input "$scratch/settle.json"
python3 -B -m pvshade --db "$scratch/site.db" tracker inspect
python3 -B -m pvshade --db "$scratch/site.db" circuit inspect --point point-1 --voltage 23
python3 -B -m pvshade --db "$scratch/site.db" dispatch inspect --step shift-1
python3 -B -m pvshade --db "$scratch/site.db" audit
```

`inspect` 提供计划、实际状态、历史修订和相应子系统的拒绝记录。电路可选 `--point` 和 `--voltage 0..36`，调度可选 `--step`。电压、电流、功率、能量、时间和角度分别用 V、A、W、J、s 和度。能量和派生时长以精确分数字符串输出。`withdrawal` 是库存取量，`charge` 是输入缓冲的直流量，`curtailed` 是弃能，`shortfall` 是目标缺口。每段记录的 `inverter_end` 包含断电回冷后的状态。所有区间使用 `[start,end)`。

## 离线补账

两台记录器可能从同一交班位置继续记事，各自回执都自洽却互斥（例如一台记旁路开路前的送电，另一台记开路后靠缓冲补足的送电，两张都写交了 1000 J）。补账分核定与确认两步，代码在 `pvshade/backfill.py`。

补报包是一个 JSON 对象：`anchor` 是主账交班事件号，`recorders` 是记录器名列表，`entries` 是各记录器已确认的动作。每条 entry 含 `type`（`bypass`、`solve` 或 `settle`）、`recorder`、记录器内 `order`、原 `event_id` 及业务字段；`settle` 还带 `start`、`end`、点本地名、完整 `signature` 和原回执的 `ac`、`charge`、`withdrawal`、`inventory_end`、`direction`。只受理旁路报送、求工作点和既有业务步的**完整结算**（业务步须在交班前用原入口建好），不接受部分结算。

核定（`backfill review`）把主账复制进内存沙箱，用保存点做深度优先重放：每台记录器严格按 `order` 前进，跨记录器的先后只根据动作能否成立、回执能否复现确定。它返回一组可一起入账的动作及顺序、被搁置回执及原因，以及该选择的理由。

- `power_first`（默认）：优先保住无需引入有争议设备动作的送电回执，把旁路报送和依赖它的送电留待核查。
- `trace_first`：优先保住带具名旁路状态变化、且其后续求点和送电能随之复现的整条记录，把另一张送电回执留待核查。

点名按**完整签名**合并：同一点在两个文件中的本地名可以不同，但只有签名一致且能在对应位置复现的别名才合并到主账实际入账点；功率相同而签名不同不得认作同一点。结算回执的交流交付、充放量、末库存和方向都用 `pvshade/dispatch.py` 按实际点、当时库存和启动债重算，任一不符即判 `backfill_receipt`；事件序号和点名在正式入账时重新对应。

确认（`backfill.confirm`）把 `review` 的核定结果整体回送。入账前先比对业务指纹（前沿、库存与债、当前签名、旁路、点、步、片段），再在沙箱复算一遍；若其间主账发生新的业务写入，指纹变化即返回 `stale_backfill`，须重新核定。通过后所有动作作为一笔事务接到原交班位置，子事件以 `确认号/序号` 登记。同一确认号重放是幂等的，篡改请求返回 `event_conflict`；已确认动作可经现有 `audit` 在临时空库重放，补账确认的子事件由确认事件本身重建，不重复执行。


## 退出状态与错误码

| 状态 | 代码与含义 |
| --- | --- |
| 0 | 操作成功，或同一规范化请求返回原成功结果。 |
| 2 | 参数解析失败，或 `invalid_input`（缺字段、类型、范围等），`not_found`（对象不存在），`invalid_voltage`（查询母线超出枚举范围）。 |
| 3 | 业务拒绝或审计不一致。相同事件 ID 和请求重试返回原业务拒绝。 |
| 4 | `write_failure`，SQLite 或事务写入故障，动作整体回滚。 |

业务拒绝代码包括：

- `already_initialized`、`not_initialized`、`schema_version`、`event_conflict`、`audit_mismatch`。
- `not_frontier`、`time_regression`、`move_exists`、`move_status`、`same_angle`、`stale_tracker`、`locked`、`motion_occupied`、`receipt_angle`、`stale_bypass`。
- `step_exists`、`step_status`、`step_occupied`、`stale_point`、`wrong_array`、`no_positive_power`、`voltage_out_of_range`、`invalid_cut`、`stale_cursor`、`invalid_resume_time`、`target_changed`。
- `backfill_receipt`（沙箱中动作不成立或回执业务值无法复现）、`stale_backfill`（核定后原交班位置已被新业务写入改变）、`conflicting_choice`（回执本身可行但落在所选可入账链之外）。

有效动作和业务拒绝按提交顺序保存。审计在临时空库重放并核对动作结果、幂等结论及持久化实体。合成断电提交前缀实绩，事务故障回滚当前动作，可用原请求重试。
