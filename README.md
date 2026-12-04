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
| `init` | `mode?`, `array?`, `time?`, `strings?`, `inventory?`, `quotas?` | 空库。默认 `linked`、`training`、0 秒、一条 `S1:[R1,R2,R3]` 串、0 J。`mode` 还可为 `tracker`、`circuit`、`dispatch`。`strings` 是串编号到三个段名的对象，段名为 `F1` 至 `F3`、`R1` 至 `R3`，每段只接一串。调度期初库存可取 0 至 18000 J。`quotas` 为开账时登记的导通训练限额，形如 `["R1"]` 或 `[{"segment":"R1","window":10,"max":5}]`；登记段必须已在 `strings` 中接线。规则固定为任意连续 `window`（默认 10）个整秒内，该段旁路二极管实际导通不超过 `max`（默认 5）秒。 |
| `tracker sun` | `time`, `slot` | 记录 `east`、`noon` 或 `west` 的观察，档位变化发布双排受光。 |
| `tracker plan` | `time`, `row`, `move`, `target`, `version?` | `row` 为 `F` 或 `R`。`move` 是新计划号，`target` 是 -25、0 或 25 度。保存当前实位版本，给出按计划角度预览。 |
| `tracker begin` | `time`, `move` | 同一实位版本、非同角且相邻两排均未锁定、均无转位占用。 |
| `tracker lock` / `unlock` | `time`, `row` | 记录锁状态。相邻任一排转位在途时禁止新增锁。 |
| `tracker receipt` | `time`, `move`, `outcome`, `angle` | 在途计划的终态回执。`arrived` 实测角等于计划目标，`jammed` 接受任一合法实测角，`cancelled` 实测角等于开工角。事件 ID 标识回执。 |
| `circuit bypass` | `time`, `segment`, `revision`, `state` | 已接入段的当前预期旁路修订，期初为 1。`state` 为 `open` 或 `healthy`，后者也用于修复。 |
| `circuit solve` | 无额外字段 | 求解或复用当前输入签名的工作点。结果 `point.id` 用于调度，复用时沿用原点 ID。 |
| `dispatch plan` | `step`, `start`, `end`, `target` | 新业务步号和非空区间。可提前计划。 |
| `dispatch settle` | `step`, `point`, `cut?`, `outage?`, `array?`, `auto?`, `priority?`, `schedule?`（或 `gears?`/`voltage_schedule?`/`voltages?`+`boundaries?`，`mode?`） | 已计划步从前沿开工，引用当前签名中合格的工作点。不带选档字段时沿用峰值档整段结算（旧账方式）。带选档字段时按下文“导通限额与选档”逐秒推进。如提交中断，`cut` 须在开工与原终点之间，并提供 `outage` 回执名。`array` 若提供须匹配本站阵列名。 |
| `dispatch offline` | `step`, `outage` | 从前沿结清已计划区间，`outage` 是停供回执名，库存保持原值，逆变回冷。 |
| `dispatch resume` | `step`, `cursor`, `time`, `point?`, `cut?`, `outage?`, `target?`, `array?`, 选档字段同上 | 原步暂停且 `cursor` 与当前游标一致。恢复时刻在游标至原终点之间。恢复发电须提供当前点，恰好恢复到终点可省略。`target` 若提供须等于原目标。继续断电可提交新的 `cut` 和 `outage`。选档字段只作用于本次 `[time, cut或end)` 的带电片段；`[cursor,time)` 仍记停供片段。 |
| `dispatch stop` | `time`, `receipt` | 当前前沿无未完成步。`receipt` 为停机回执名。 |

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

## 导通限额与选档

开账时可用 `quotas` 为具名接线段登记检修班训练限额（默认规则：任意连续 10 个整秒内，该段旁路二极管最多导通 5 秒；登记对象也可用 `{"segment": ..., "window": W, "max": M}` 覆盖参数）。限额按**实际导通的整秒**累计：母线档只在整秒边界切换，某一秒内该段在当前档各串候选中取值 `BYPASS_V`（-1 V）即记一个导通秒；冷启耗能的秒同样计导通；停供片段没有导通，但绝对时间照常滑过窗口。每个登记段单独核算，导通秒持久化在 `conduct` 表，跨业务步、跨旁路状态修订和关库重开保留；未登记限额的账继续走原来的峰值档结算。

`dispatch settle` 与 `dispatch resume` 的带电片段支持两种选档报送，且都只能使用**当前工作点中功率为正、电压在 20..36 V 逆变器范围内的整数档**，并逐串用该档采用电流对应的候选段判断导通：

- 自动选档：`{"auto": true}`（或 `"mode": "auto"`）。选档器是按滑动限额状态合并的动态规划（不是逐秒电压的笛卡尔积），先使本次带电区间的交流交付最大，再按 `priority` 取舍同交付档序：
  - `"priority": "bypass"`（**默认**）：同交足时优先最少使用登记段导通秒、保留限额余量；回执 `fragment.selection` 给出所选档序、`rationale`、`tradeoff`，以及另一取舍（`alternative`，含 `ac`、`inventory_end`、`conduct_count`、`runs`、`conduct_seconds`）说明为何放弃。
  - `"priority": "inventory"`：同交足时优先期末缓冲库存最大。
- 显式档序：`"schedule": [{"voltage": 23, "end": 9}, {"voltage": 36, "end": 14}]`（也接受 `{"v":..., "until":...}` 或 `[V,end]` 对；紧凑形式 `"voltages": [36,23], "boundaries": [9,14]` 等价）。每个条目覆盖到绝对分界时刻 `end`，首条从带电片段起点开始，末条 `end` 必须等于本次结清终点；边界严格递增。

选档片段按秒用与原 `account` 完全相同的精确核算推进：冷启债、缓冲库存和业务步内第一次实际充/放电锁定的方向都随实际档位逐秒延续，换档本身不重置方向或启动债；真实 `cut` 停供仍按原规则把逆变回冷。显式档序任一秒越限（或自动找不到合法全段档序）时，整次报送在同一事务内回滚：库存、游标、结算片段和 `conduct` 记录都不会部分生效，拒绝以 `quota_exceeded` 返回并在 `detail` 中给出 `segment`、越限窗口 `[start,end)`、计数和限额；相同 `event_id` 重试只取原回执，`audit` 重放可复现成功与拒绝。

已结清片段在查询中可见实际电压：单档片段有顶层 `voltage` 与 `voltages`，多档片段有 `gears` 运行段（每段含绝对 `start/end`、`voltage`、`power`、各串 `strings` 电流和 `conducting` 段名），以及 `conducting` 并集和 `conduct_seconds` 逐段秒表。`dispatch inspect` 还返回 `quotas`、`quota_status`（相对当前前沿的最近窗口用量、`headroom`、累计导通秒和历史最严重越限）与全部 `conduct` 记录，供下一班判断旁路何时还能用。

任务工况的复现要点（默认东档、单串 `[R1,R2,R3]`、R1 限额 5/10、`4829/5` J 开账）：先以 36 V、目标 0 W 结清 `[0,4)`，库存恰为 1000 J、逆变已热且 R1 零导通；随后 `[4,14)` 目标 100 W 时，`23 V` 档为 6 A/138 W 且 R1 导通，`36 V` 档为 2 A/72 W 且 R1 不导通。显式 `23 V×5 + 36 V×5` 会因开头充电锁只交 842 J；默认自动（bypass）选全 36 V，交 1000 J、末库存 `11100/19` J、零导通，而 `36 V×5 + 23 V×5` 同样交 1000 J、末库存 `15050/19` J、五次导通都在首秒放电之后。后者若在关库重开后于 `[14,15)` 再显式报 23 V，会因 `[5,15)` 共六秒导通被拒；零导通账则可办成。额度按绝对时间使用：`[5,10)` 用 23 V 的早用账与 `[9,14)` 用 23 V 的晚用账，其 `[4,14)` 前缀交流、库存、方向和累计导通秒相同；第 14 秒同名切断、第 17 秒恢复并在 `[17,18)` 报 23 V、第 18 秒再切断时，早用账记入 `[14,17)` 停供与消耗 138 J 冷启能量、新增 t=17 导通的带电片段；晚用账在 `[8,18)` 达到六秒越限，游标留在 14 且不先记停供片段。`tests/test_shade_selection.py` 用正常报送与查询入口覆盖上述全部工况及一段连续 60 秒自动选档。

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
- 选档与限额：`quota_exceeded`（登记段滑动窗口导通秒越限，`detail` 含 `segment` 与 `[start,end)` 窗口、计数、限额）、`schedule_coverage`（显式档序未恰好覆盖带电区间或分界不递增）、`no_legal_schedule`（自动选档找不到满足全段限额的档序）。`quotas` 字段形状或未接线段的参数错误返回状态 2 的 `invalid_input`。

有效动作和业务拒绝按提交顺序保存。审计在临时空库重放并核对动作结果、幂等结论及持久化实体。合成断电提交前缀实绩，事务故障回滚当前动作，可用原请求重试。
