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
| `tracker verify` | `time`, `target_f`, `target_r`, `starts`, `min_power`, `plan?`, `prefer?`, `route?` | 可选的带电核定申请。`target_f`/`target_r` 是两排最终角度（也可用 `targets:{F,R}`），`starts` 是允许开工次数上限（正整数，别名 `max_starts` 等），`min_power` 是最低母线直流功率 W（别名 `power_floor` 等），`plan` 是核定单号（缺省用 `event_id`）。台账从当前实位枚举“一次只开一排”的离散顺序；每个动作的起点、正常到位和该动作允许报出的每个卡滞角（`-25/0/25` 全枚举）都要把姿态交给 `circuit` 共同母线计算，并用 `dispatch.rating` 的电压门禁（20–36 V、正功率）与 `min_power` 判定；只比该点直流功率，缓冲库存不抵。返回全部合格路线、默认推荐与取舍回执；签出后为默认路线生成 `<plan>#<序号>` 的普通 `moves` 记录，执行仍走 `tracker begin`/`tracker receipt`。试算不新增受光实绩、不签发可结算工作点。同义动作名 `tracker powered_plan`、`tracker verify_plan`。 |
| `circuit bypass` | `time`, `segment`, `revision`, `state` | 已接入段的当前预期旁路修订，期初为 1。`state` 为 `open` 或 `healthy`，后者也用于修复。 |
| `circuit solve` | 无额外字段 | 求解或复用当前输入签名的工作点。结果 `point.id` 用于调度，复用时沿用原点 ID。 |
| `dispatch plan` | `step`, `start`, `end`, `target` | 新业务步号和非空区间。可提前计划。 |
| `dispatch settle` | `step`, `point`, `cut?`, `outage?`, `array?` | 已计划步从前沿开工，引用当前签名中合格的最优工作点。如提交中断，`cut` 须在开工与原终点之间，并提供 `outage` 回执名。`array` 若提供须匹配本站阵列名。 |
| `dispatch offline` | `step`, `outage` | 从前沿结清已计划区间，`outage` 是停供回执名，库存保持原值，逆变回冷。 |
| `dispatch resume` | `step`, `cursor`, `time`, `point?`, `cut?`, `outage?`, `target?`, `array?` | 原步暂停且 `cursor` 与当前游标一致。恢复时刻在游标至原终点之间。恢复发电须提供当前点，恰好恢复到终点可省略。`target` 若提供须等于原目标。继续断电可提交新的 `cut` 和 `outage`。 |
| `dispatch stop` | `time`, `receipt` | 当前前沿无未完成步。`receipt` 为停机回执名。 |

联办库的太阳、转位和旁路动作都在当前前沿登记，同一时刻按事件 `seq` 排序。停电后先登记断点处修复，再恢复。需要跨过空白时先计划并记录停供。独立跟踪或电路库按非递减的事件时刻受理。跟踪实位版本仅随实测角变化，锁状态通过实时互锁和自己的事件历史保留。旁路状态不变时保留本次回执，沿用原实况版本。

### 带电核定的办理与取舍

`tracker verify` 是叠加在既有转位记录之上的可选核定，不改变普通 `tracker plan/begin/receipt` 的入口与审计。核定结果保存在状态键 `powered_plans`，`tracker inspect` 随其他台账一并返回；旧账簿没有该键时按空列表处理。

- 签出前，每条候选路线的每个动作都按“移动排的三个离散角 × 相邻排的计划角度”核算全部可能停机姿态，而不是只核算预定到位点。任何一个姿态不过电压门禁或功率低于 `min_power`，该路线即不合格；所有路线都不合格时返回业务拒绝 `powered_infeasible`，拒绝明细带每个姿态的功率与失败原因，且不签计划、不写受光/工作点。
- 签出后，每次 `tracker begin` 对带 `powered` 标记的动作都用**当前**档位、接线、旁路和实位重新复核该步的全部停机姿态；不通过返回 `power_gate`（明细含逐姿态报告），且不写入在途占用。带电计划有效期间，用普通 `tracker.plan` 另建同一待办步骤再 `begin` 也会被同一道门禁拦截并 adoption 到该核定步。
- 默认办理办法是**少开一次电机**：合格路线按 `(开工次数升序, 前排卡 25° 功率降序)` 选默认；回执的 `tradeoff` 同时给出“保前排卡滞余量”的备选路线（`prefer:"margin"` 或 `route:"route-N"` 可签备选；班组无需切换计算模式，一次申请的 `routes` 已含全部合格解与取舍文字）。
- 卡滞或取消的终态回执照实记角度、发布实际受光（角度变化时）并释放占用；即使实测工作点已跌破门槛，回执仍成功，核定单置为 `jammed`/`cancelled`，其后续已签动作再 `begin` 返回 `powered_plan_closed`。同一回执事件 ID 重送取回原结果。工况变化后班组应从当前实位另行 `tracker verify`；新申请会把旧的未结核定单置为 `superseded`，但已入账的后排到位、太阳观测和移动历史全部保留，不因受光修订号变化要求重走已完成的排。

训练情景的标定数值（linked 空账、期初库存 0、`strings={"S1":["R1","R2","R3"],"S2":["F1","F2","F3"]}`、旁路全 healthy、东档、后排已普通转位到 25°、前排 −25°，当前 288 W）：

| 申请 | 结果 |
| --- | --- |
| 终点 F=0、R=25，`starts=1`，`min_power=216` | 拒绝 `powered_infeasible`：正常到位 216 W 恰好达标，但前排卡 25°（F=R=25）只剩 144 W。 |
| 终点 F=0、R=−25，`starts=3`，`min_power=216` | 两条代表路线均合格：A 后排直达 −25° 再动前排（2 次，默认；前排卡 25° 时 F=25/R=−25 为 216 W）；B 后排先停 0°、转前排、后排再走完（3 次，`prefer=margin`；前排开工时 R=0，卡 25° 仍有 288 W）。 |
| 两条路线各自保留前排卡 25° 的实测，按实位重新 `circuit solve` 后用 `dispatch plan`（0→10、target `0`）+ `dispatch settle` 从冷机零库存结清 10 秒 | A（216 W）库存留下 `1719` J；B（288 W）留下 `2367` J。 |
| `starts=2` 的同一终点单，后排先到 −25° 后关账重开、报西档 | F=−25/R=−25 仅 144 W，旧单前排 `begin` 被 `power_gate` 挡下，无在途占用；恢复东档后用新 `starts=1` 申请从 R=−25 续办，前排可开工，后排不重走。 |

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

`inspect` 提供计划、实际状态、历史修订和相应子系统的拒绝记录；`tracker inspect` 另含 `powered_plans`（核定单、全部路线的逐姿态证书、默认取舍与步骤运行状态）。电路可选 `--point` 和 `--voltage 0..36`，调度可选 `--step`。电压、电流、功率、能量、时间和角度分别用 V、A、W、J、s 和度。能量和派生时长以精确分数字符串输出。`withdrawal` 是库存取量，`charge` 是输入缓冲的直流量，`curtailed` 是弃能，`shortfall` 是目标缺口。每段记录的 `inverter_end` 包含断电回冷后的状态。所有区间使用 `[start,end)`。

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
- 带电核定：`powered_infeasible`（预算内没有任何路线能让全部可停机姿态达标，明细含逐姿态功率）、`power_gate`（开工时按最新工况复核该步未过门禁或功率底线）、`powered_exists`（核定单号重复）、`powered_route_not_found`（指定 `route` 不在合格路线中）、`powered_step_missing`、`powered_plan_closed`（核定单已完成/卡滞/取消/被新申请取代后仍尝试开工其后续动作）。
- `step_exists`、`step_status`、`step_occupied`、`stale_point`、`wrong_array`、`no_positive_power`、`voltage_out_of_range`、`invalid_cut`、`stale_cursor`、`invalid_resume_time`、`target_changed`。

有效动作和业务拒绝按提交顺序保存。审计在临时空库重放并核对动作结果、幂等结论及持久化实体。合成断电提交前缀实绩，事务故障回滚当前动作，可用原请求重试。
