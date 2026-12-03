# 机柜双电源改线演练 API（FastAPI，含停送电检修）

面向“一个机柜、最多 4 台双电源服务器、每台只移动一根电源线”的本地演练工具。
录入各 PDU 功率上限、服务器功率、当前接线与目标插口（可指定一个空闲中转口），
系统给出逐步拔/插顺序，并计算每一步所有 PDU 的实际负载，全程守住容量约束。

在原有“改线规划 + 逐步回报 + 手动偏离重排”之上，新增**停送电检修流程**：
值班员先停一只 PDU，趁停电把线接好，再恢复送电；停电、停电期间每次拔插、
送电后都强制“所有服务器有电、各 PDU 不超限”，拒绝动作时明确说明当前处于
停电还是送电状态、哪台服务器会掉电或哪只 PDU 会超载。

## 业务规则

### 改线基础规则

- 每台服务器两条电源线，演练中**恰好移动一条**，另一条固定不动。
- **双路均分**：两条线都在**得电插口**上时各承担 `power/2`；只剩一条得电线路后，
  剩余线路承担全额 `power`。
- 每个插口最多一根线；每个动作后重算全部 PDU 负载，任一 PDU 超过上限即判该动作非法。
- 一个插口最多一根线；移动中的线只能插入**自己的目标插口**或**指定的中转口**。
- 每台服务器始终至少保留一条**得电**电源线（不允许所有线都不得电导致断电）。
- 逐步回报现场成败：
  - 插入失败 → 线保持拔下状态，目标插口标记为不可用，按**实际接线**重新规划；
  - 拔线失败 → 线保持原位，重新规划；
  - 标记可通过 `clear-block` 解除。
- 排不出可行顺序时返回 `solvable=false` 与中文卡点说明（哪根线拔不下、哪个目标
  PDU 终局超载、中转口为何用不上、已穷举多少状态等）。

规划采用对“接线状态空间”的 BFS：节点是 `每根线 → 插口/手持` 的映射，边是合法的
拔/插动作。BFS 天然给出**步数最少**的方案；规模上限为 4 台（8 根线），状态空间很小。

### 停送电规则（本次新增）

- **每个场景同一时间只停一只 PDU**：`POST /scenarios/{id}/power-off` 指定 `pdu_id`
  停电；`POST /scenarios/{id}/power-on` 恢复。已有 PDU 停电时再停另一只会被拒绝，
  需先送电。另有等价通用入口 `POST /scenarios/{id}/power`（`{"action":"off","pdu_id":...}`
  或 `{"action":"on"}`）。
- **停电 PDU 的插口仍按实际接线算占用**：插口唯一性、占用校验、“只能插目标/中转口”
  等规则在停电状态下原样生效；但该 PDU **不给电**——其上已插的线负载记 0。
- **按实际得电线路分摊负载**：对每台服务器，设 `n` 条线插在供电中的 PDU 插口上，
  则每条得电线承担 `server_power / n`。典型情形：一条线在停电 PDU 上（死线，0W）、
  另一条在供电 PDU 上，则供电侧那条承担全额。
- **四道安全闸，任一不过即拒绝（HTTP 409，场景原样不变）**：
  1. 停电当时：若停某 PDU 会让某台服务器没有任何得电线路（整机掉电），或让某只
     供电 PDU 故障转移后超载 → 拒绝；
  2. 停电期间每次 `advance` 成功执行或 `/actions` 手动拔插后的假想状态；
  3. 停电期间重新规划（BFS）只生成当前供电状态下合法的步骤，步骤负载即实际供电负载；
  4. 送电当时：按恢复后的实际接线重算，任一 PDU 超限或有服务器无在线线 → 拒绝，
     PDU 保持停电、接线不变，可继续拔插调整后再次送电。
- **拒绝信息**一律中文，包含：当前是“送电状态（全部 PDU 均在供电）”还是
  “停电状态（PDU-X 已停电）”；掉电时点名服务器及其两根线的位置/归属；超载时给出
  PDU、实际负载与上限。校验只在假想状态上计算，**不修改接线、供电状态与历史**。
- **计划受阻不影响手动安全动作**：`solvable=false` 或规划已受阻时 `advance` 会 409，
  但 `/actions`、`/power-off`、`/power-on`、`/clear-block` 仍按同一套规则独立校验可用。
- **送电后从实际接线继续改线**：送电成功会立即按当前接线与全送电口径重新 BFS 规划；
  若剩余目标在容量上不可达，`plan`/`blockers` 会如实给出卡点。

## 目录结构

```
app/
  planner.py   # 纯函数规划引擎：校验、功率/得电负载、动作合法性、停送电校验、BFS、卡点诊断
  main.py      # FastAPI 路由、Pydantic 模型、内存场景存储、逐步回报与重排、停送电接口
tests/
  test_planner.py  # 规划引擎单元测试（原有）
  test_api.py      # API 端到端测试（原有）
  test_power.py    # 停送电规则与演练闭环测试（新增，18 个用例）
Dockerfile
docker-compose.yml
requirements.txt
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开交互文档
#   http://localhost:8000/docs
#   http://localhost:8000/redoc
```

容器内启动命令与本地一致：`uvicorn app.main:app --host 0.0.0.0 --port 8000`，
`/health` 与 Dockerfile 内置 HEALTHCHECK 均可用于探活。

## 在 /docs 试跑：停电期间接线 + 送电（标准流程）

下面这个场景专为停送电演练设计：两台服务器的固定线都在 **PDU-B**，待改的两根
移动线都在检修对象 **PDU-A** 上、在 A 柜内换口（`A1→A2`、`A3→A4`）。
PDU-A 上限 1200W、PDU-B 上限 1800W。

| 时点 | 供电状态 | PDU-A 实际负载 | PDU-B 实际负载 | 说明 |
|------|----------|---------------|---------------|------|
| 初始接线 | 全部送电 | 800W（s1 半额 500 + s2 半额 300） | 800W（s1 固定 500 + s2 固定 300） | 双路均分 |
| 停 PDU-A 后 | `powered_off`（A 停） | **0W**（A 口线仍占用但不给电） | **1600W**（s1-fixed 全额 1000 + s2-fixed 全额 600） | 所有服务器仍有电，B≤1800 |
| 停电 4 步期间 | 同上 | 0W | 1600W | 拔的是 A 上死线、插入 A 的目标口，电气负载不变 |
| 送电后 | `powered_on` | 800W | 800W | 双路恢复均分，接线目标达成 |

### 操作步骤（Swagger UI）

1. `POST /scenarios`，粘贴下面的请求体，得到 `scenario_id` 与首次规划
   （初始全送电口径的 4 步；**先不要执行它**，直接做第 2 步）。
2. `POST /scenarios/{id}/power-off`，请求体 `{"pdu_id": "PDU-A"}`（可加 `note`）。
   响应 `200`，看 `state`：
   - `power_state="powered_off"`、`off_pdu="PDU-A"`；
   - `pdu_loads_w={"PDU-A": 0.0, "PDU-B": 1600.0}`、`within_limits=true`、
     `all_servers_powered=true`；
   - `servers` 里每台服务器的 `powered=true`、`energized_cords` 只剩 B 侧固定线；
   - `plan` 已按停电状态重排为 4 步：`拔 s1-moving(A1)` → `拔 s2-moving(A3)` →
     `插 s1-moving 到 A2` → `插 s2-moving 到 A4`，每步都带
     `powered_off_pdu="PDU-A"` 与 0/1600 的实际负载。
3. 对 `POST /scenarios/{id}/advance` 连续 Execute 4 次，请求体都用
   `{"success": true}`。每次响应的 `state` 都满足 `within_limits=true`、
   `all_servers_powered=true`、负载恒为 0/1600；第 4 次后
   `state.goal_reached=true`。也可以改用 `POST /scenarios/{id}/actions` 手动逐条拔插。
4. `POST /scenarios/{id}/power-on`：请求体可留空（Swagger 里直接 Execute；
   或传 `{}` / `{"note":"接线完成"}`）。响应 `200`，
   `power_event.action={"type":"power_on","pdu_id":"PDU-A"}`，
   `state.power_state="powered_on"`、负载回到 `{"PDU-A": 800.0, "PDU-B": 800.0}`、
   `goal_reached=true`。
5. 随时 `GET /scenarios/{id}` 查看实际接线、停电 PDU、每台服务器得电线路、
   各 PDU 实际负载与完整历史（含 `power_off`/`power_on` 事件）。

请求体：

```json
{
  "pdus": [
    {"pdu_id": "PDU-A", "limit_w": 1200},
    {"pdu_id": "PDU-B", "limit_w": 1800}
  ],
  "sockets": [
    {"socket_id": "A1", "pdu_id": "PDU-A"},
    {"socket_id": "A2", "pdu_id": "PDU-A"},
    {"socket_id": "A3", "pdu_id": "PDU-A"},
    {"socket_id": "A4", "pdu_id": "PDU-A"},
    {"socket_id": "B1", "pdu_id": "PDU-B"},
    {"socket_id": "B2", "pdu_id": "PDU-B"},
    {"socket_id": "B3", "pdu_id": "PDU-B"}
  ],
  "server_power_w": {"srv1": 1000, "srv2": 600},
  "cords": [
    {"cord_id": "s1-moving", "server_id": "srv1", "start": "A1", "target": "A2", "moving": true},
    {"cord_id": "s1-fixed",  "server_id": "srv1", "start": "B1", "target": "B1", "moving": false},
    {"cord_id": "s2-moving", "server_id": "srv2", "start": "A3", "target": "A4", "moving": true},
    {"cord_id": "s2-fixed",  "server_id": "srv2", "start": "B2", "target": "B2", "moving": false}
  ],
  "transit_socket": null
}
```

### 拒绝动作示例（可在 /docs 直接复现）

- **送电状态下停电会超载**：上面的流程送电完成后，再调
  `power-off {"pdu_id":"PDU-B"}`（此时两台服务器的移动线已在 A，停 B 会让
  A 承担全额 1600W > A 上限 1200W），返回 `409`：

  > 当前处于送电状态（全部 PDU 均在供电）；停 PDU-B 后，其插口上的线仍按实际接线
  > 占用但不给电，各服务器按实际得电线路重新分摊负载，PDU-A 实际负载将达到 1600W，
  > 超过上限 1200W。停电被拒绝，场景接线与供电状态保持不变。

- **停电会导致整机掉电**：用下面的单 PDU 场景（一台 1000W 服务器两条线都在
  PDU-A）调 `power-off {"pdu_id":"PDU-A"}`，返回 `409` 并点名 `srv1` 与两根线位置：

  ```json
  {
    "pdus": [{"pdu_id": "PDU-A", "limit_w": 2000}],
    "sockets": [
      {"socket_id": "A1", "pdu_id": "PDU-A"},
      {"socket_id": "A2", "pdu_id": "PDU-A"},
      {"socket_id": "A3", "pdu_id": "PDU-A"}
    ],
    "server_power_w": {"srv1": 1000},
    "cords": [
      {"cord_id": "c-m", "server_id": "srv1", "start": "A1", "target": "A2", "moving": true},
      {"cord_id": "c-f", "server_id": "srv1", "start": "A3", "target": "A3", "moving": false}
    ]
  }
  ```

  > 当前处于送电状态（全部 PDU 均在供电）；若停 PDU-A，服务器 srv1（额定功率
  > 1000W）：电源线 c-m 插在插口 A1（PDU-A 已停电，该线不得电）；电源线 c-f 插在
  > 插口 A3（PDU-A 已停电，该线不得电）。停电后这些服务器没有任何得电线路，会掉电。
  > 停电被拒绝，场景接线与供电状态保持不变。

- **停电期间拔下最后一条得电线**：标准流程停 A 后，对 `/actions` 发
  `{"type":"unplug","cord":"s1-fixed"}`（s1-fixed 在 B1，是 srv1 唯一得电线），
  返回 `409`：

  > 当前处于停电状态（PDU-A 已停电，其余 PDU 正常供电）；拔下 s1-fixed 后，服务器
  > srv1 将没有任何得电线路（电源线 s1-moving 插在插口 A1（PDU-A 已停电，该线不得电）；
  > 电源线 s1-fixed 已拔下（手持，未接插口）），该服务器会掉电（断电）。动作已拒绝，
  > 场景接线与停电状态保持不变。

  此时改做别的安全动作（例如拔下 A 上的死线 `s1-moving`）仍返回 `200`。

## 送电超限自测：停电期接好线，送电却被拒（陷阱场景）

下面场景有意把目标 PDU-A 的上限定为 600W：两根移动线初始都在 PDU-B，目标口
`A1/A2` 在 PDU-A；若两根线都按目标接好，送电后 A 要承担 1000W > 600W。
但停 A 期间 A 不得电，接线动作在停电规则下全部合法——这正好用来验证“**拔插后
也要能立即送电，恢复供电后同样不能超限**”这道闸门，以及被拒后如何纠正。

请求体：

```json
{
  "pdus": [
    {"pdu_id": "PDU-A", "limit_w": 600},
    {"pdu_id": "PDU-B", "limit_w": 3000}
  ],
  "sockets": [
    {"socket_id": "A1", "pdu_id": "PDU-A"},
    {"socket_id": "A2", "pdu_id": "PDU-A"},
    {"socket_id": "B1", "pdu_id": "PDU-B"},
    {"socket_id": "B2", "pdu_id": "PDU-B"},
    {"socket_id": "B3", "pdu_id": "PDU-B"},
    {"socket_id": "B4", "pdu_id": "PDU-B"},
    {"socket_id": "B5", "pdu_id": "PDU-B"}
  ],
  "server_power_w": {"srv1": 1000, "srv2": 1000},
  "cords": [
    {"cord_id": "s1-moving", "server_id": "srv1", "start": "B1", "target": "A1", "moving": true},
    {"cord_id": "s1-fixed",  "server_id": "srv1", "start": "B2", "target": "B2", "moving": false},
    {"cord_id": "s2-moving", "server_id": "srv2", "start": "B3", "target": "A2", "moving": true},
    {"cord_id": "s2-fixed",  "server_id": "srv2", "start": "B4", "target": "B4", "moving": false}
  ],
  "transit_socket": "B5"
}
```

实测操作与结果（已用真实 HTTP 服务跑通，脚本与转录见文末“实测结果”）：

1. `POST /scenarios` → `201`，`solvable=false`（全送电口径下终局 A=1000>600，
   本就是容量陷阱；场景仍可正常做停送电演练）。
2. `POST /power-off {"pdu_id":"PDU-A"}` → `200`：A 初始没有接线，停 A 后
   `pdu_loads_w={"PDU-A":0,"PDU-B":2000}`（两台服务器双路都在 B，各 1000），
   `all_servers_powered=true`；停电 BFS 给出 4 步接线计划。
3. 用 `/actions` 依次执行（或对 `advance` 回报 4 次成功）：
   `拔 s1-moving` → `插 s1-moving A1` → `拔 s2-moving` → `插 s2-moving A2`，
   全部 `200`，期间负载恒为 A=0/B=2000，所有服务器有电；第 4 步后
   `goal_reached=true`。
4. `POST /power-on` → **`409`，送电超限被拒**：

   > 当前处于停电状态（PDU-A 已停电，其余 PDU 正常供电）；立即恢复 PDU-A 供电后，
   > 按实际接线恢复双路均分/单路全额分摊，PDU-A 实际负载将达到 1000W，超过上限 600W。
   > 送电会导致 PDU 超限，已拒绝；PDU-A 保持停电、接线不变，请先拔插调整接线后再送电。

   随即 `GET /scenarios/{id}` 确认仍是 `power_state="powered_off"`、`off_pdu="PDU-A"`、
   接线停在 `s1-moving=A1, s2-moving=A2`（场景照旧）。
5. 纠正：`/actions` 拔 `s1-moving`（A1 死线），再 `/actions` 插
   `{"cord":"s1-moving","socket":"B5"}`（中转口，属供电中的 B）。停电下校验通过：
   srv1 改为 B1/B5 双路各 500，B 仍为 2000。
6. 再次 `POST /power-on` → `200`：`pdu_loads_w={"PDU-A": 500.0, "PDU-B": 1500.0}`
   （s2-moving 在 A2 贡献 500；B 上 s1 两路 500+500、s2-fixed 500），
   `within_limits=true`、`all_servers_powered=true`，`power_state="powered_on"`。
   此后系统按实际接线继续规划（s1-moving 尚在中转口 B5、其目标 A1 在当前 A 上限下
   仍不可达，`solvable=false` 与卡点会如实提示——这是该陷阱场景的预期边界）。

## 在 /docs 里演示原有完整改线（中转必需 + 插入失败重排）

1. `POST /scenarios` 粘贴下面的“示例场景”，返回首次规划与 6 步顺序。
2. 反复调用 `POST /scenarios/{id}/advance`：
   - 成功执行传 `{"success": true}`；
   - 第二步会要求把线插入中转口 `A3`，此时传 `{"success": false}`，
     可看到线仍未接上、`A3` 被标记、方案变为无解并给出卡点。
3. 调 `POST /scenarios/{id}/clear-block` 解除 `A3` 标记，恢复可行方案。
4. 继续 `advance` 直到 `goal_reached=true`。
5. `GET /scenarios/{id}` 随时查看实际接线、各 PDU 负载与执行历史。

> 停送电规则与这套流程完全兼容：任何场景都可以先 `power-off` 再 `advance`/`actions`，
> 规划与回报会自动按当前供电状态校验和计负载。

## 示例场景（中转必需，6 步）

两台服务器、两个 PDU。初始 A=250W、B=1250W；上限 A=1000W、B=1250W；中转口 `A3`。

- `srv1`(1000W)：移动线 `B1 → B2`，固定线在 `B3`
- `srv2`(500W)：移动线 `A1 → A2`，固定线在 `B4`

无中转口时，`s2-moving` 一拔下，`s2-fixed` 故障转移使 B 柜升到 1500W > 1250W，
任何顺序都无解；提供 `A3` 后，先把 `s1-moving` 借 `A3` 中转、把 500W 从 B 柜
挪到 A 柜，B 柜腾出余量，6 步完成：

| 步 | 动作 | A 柜负载 | B 柜负载 |
|----|------|---------|---------|
| 1 | 拔 s1-moving | 250 | 1250 |
| 2 | s1-moving 插中转 A3 | 750 | 750 |
| 3 | 拔 s2-moving | 500 | 1000 |
| 4 | s2-moving 插目标 A2 | 750 | 750 |
| 5 | 拔 s1-moving（离开中转） | 250 | 1250 |
| 6 | s1-moving 插目标 B2 | 250 | 1250 |

请求体：

```json
{
  "pdus": [
    {"pdu_id": "PDU-A", "limit_w": 1000},
    {"pdu_id": "PDU-B", "limit_w": 1250}
  ],
  "sockets": [
    {"socket_id": "A1", "pdu_id": "PDU-A"},
    {"socket_id": "A2", "pdu_id": "PDU-A"},
    {"socket_id": "A3", "pdu_id": "PDU-A"},
    {"socket_id": "B1", "pdu_id": "PDU-B"},
    {"socket_id": "B2", "pdu_id": "PDU-B"},
    {"socket_id": "B3", "pdu_id": "PDU-B"},
    {"socket_id": "B4", "pdu_id": "PDU-B"}
  ],
  "server_power_w": {"srv1": 1000, "srv2": 500},
  "cords": [
    {"cord_id": "s1-moving", "server_id": "srv1", "start": "B1", "target": "B2", "moving": true},
    {"cord_id": "s1-fixed",  "server_id": "srv1", "start": "B3", "target": "B3", "moving": false},
    {"cord_id": "s2-moving", "server_id": "srv2", "start": "A1", "target": "A2", "moving": true},
    {"cord_id": "s2-fixed",  "server_id": "srv2", "start": "B4", "target": "B4", "moving": false}
  ],
  "transit_socket": "A3"
}
```

把 `transit_socket` 改成 `null` 即可观察无解与卡点诊断（此时 `advance` 会 409，
但 `/actions` 手动安全动作仍可用，`tests/test_power.py` 锁定了这一行为）。

## API 一览

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/scenarios` | 录入场景并首次规划 |
| GET | `/scenarios/{id}` | 当前接线、**供电状态/停电 PDU**、每服务器得电线路、实际 PDU 负载、历史、是否达标 |
| GET | `/scenarios/{id}/plan` | 查看当前规划与卡点 |
| POST | `/scenarios/{id}/replan` | 按当前实际接线与供电状态重新规划 |
| POST | `/scenarios/{id}/advance` | 执行规划下一步并回报成败（失败自动重排；按当前停电/送电规则校验） |
| POST | `/scenarios/{id}/actions` | 手动施加拔/插动作（同一套停送电规则校验）后重排 |
| POST | `/scenarios/{id}/power-off` | **停一只 PDU**，body `{"pdu_id":"PDU-A","note":可选}`；违规 409 且场景不变 |
| POST | `/scenarios/{id}/power-on` | **恢复送电**，body 可空或 `{"note":...}`；送电超限 409 且保持停电 |
| POST | `/scenarios/{id}/power` | 通用停送电：`{"action":"off","pdu_id":"PDU-A"}` / `{"action":"on"}`（等价上面两个接口） |
| POST | `/scenarios/{id}/clear-block` | 解除插口不可用标记后重排 |
| GET | `/health` | 健康检查 |

`GET /scenarios/{id}` 快照新增字段：`power_state`（`powered_on`/`powered_off`）、
`off_pdu` 与别名 `powered_off_pdu`、`powered_pdu_ids`、`all_servers_powered`、
`servers[]`（`server_id/power_w/powered/energized_cords/de_energized_cords/
supply_pdu_ids/supplied_load_w`）；`pdu_loads_w` 始终是**实际供电负载**
（停电 PDU 为 0）。停送电成功的响应与 `_replan` 同构，并额外带 `power_event`。

## 本地自测（无需 Docker）

```bash
pip install -r requirements.txt pytest httpx
PYTHONPATH=. pytest -q
# 实测：38 passed（原 20 个 + tests/test_power.py 新增 18 个）
```

也可以直接起服务做 HTTP 试跑：

```bash
PYTHONPATH=. uvicorn app.main:app --host 127.0.0.1 --port 8000
# 打开 http://127.0.0.1:8000/docs
```

## 实现与实测说明

### 改动文件

- `app/planner.py`：
  - 负载模型增加 `off_pdu` 维度：新增 `socket_is_energized`、`energized_cord_ids`、
    `unpowered_servers`、`describe_server_wiring`；`cord_contribution/pdu_loads/
    _overloaded_pdus` 按实际得电线路分摊，停电 PDU 计占用但负载为 0；
  - `check_unplug/check_plug` 增加 `off_pdu` 参数，拒绝信息带停电/送电状态、
    掉电服务器或超载 PDU 与数值；默认 `None` 时与旧行为/旧文案兼容；
  - 新增 `check_power_off/check_power_on` 两道停送电校验（不改状态）；
  - BFS `make_plan/_legal_actions/_diagnose/_render_steps` 全链路透传 `off_pdu`，
    停电期规划只含当前合法动作，步骤带 `power_state/powered_off_pdu/
    all_servers_powered` 与实际负载。
- `app/main.py`：新增 `PowerOffIn/PowerOnIn/PowerActionIn` 模型与
  `/power-off`、`/power-on`、`/power` 路由（异步锁内执行，409 拒绝不落任何改动、
  不写历史）；场景记录增加 `off_pdu`；快照增加供电状态与逐服务器得电信息；
  `advance`、`/actions`、`replan`、`clear-block` 全部按当前 `off_pdu` 校验与计载；
  停送电事件写入 `history`。
- `tests/test_power.py`：18 个用例（引擎 9 + API 9），覆盖负载分摊、停/送电校验、
  单 PDU 掉电拒绝、停电期最后得电线拔取拒绝、停电 BFS、停电期插入口超载文案、
  停电插口占用、送电超限陷阱与纠正闭环、完整 happy 流程、双停拒绝、通用入口、
  404 与“计划受阻仍可手动”。
- `README.md`：本说明与 /docs 演练脚本、实测数据。
- 依赖、`Dockerfile`、`docker-compose.yml` 未改（无新增第三方依赖；测试仍只用
  已有的 `pytest`/`httpx`）。

### 实测结果（本次工作环境，2026-12-03）

- `PYTHONPATH=. pytest -q`：**38 passed**（改动前基线 20 passed，原有测试零修改全绿）。
- 以 `uvicorn app.main:app --host 127.0.0.1 --port 8000` 起真实服务，用 HTTP 客户端
  按本文流程跑通：`/docs` 返回 200（`text/html`），`/openapi.json` 含三条 power 路径与
  “停送电”标签；标准流程 4 次 advance 全部 200，停电期负载恒为 `{PDU-A:0,PDU-B:1600}`，
  送电后 `{PDU-A:800,PDU-B:800}`、`goal_reached=true`；陷阱场景送电首次 409
  （`PDU-A 1000>600`，保持停电），纠正到中转 B5 后送电 200
  （`{PDU-A:500,PDU-B:1500}`）；三类拒绝文案与上文引用一致。
- `docker-compose.yml` 通过 YAML 解析校验，服务/端口配置与原交付一致。

### 余项与环境限制

- 当前构建沙箱**没有 Docker CLI 也没有 daemon**（无 `docker`/`podman`、
  `/var/run/docker.sock` 不存在），因此未能在本环境实际执行 `docker compose up --build`；
  容器所用启动命令已用同款 uvicorn 在本机真实 HTTP 验证。在带 Docker 的评审环境中执行
  `docker compose up --build` 后按本文 /docs 步骤复验即可，预期与本地结果一致。
- 场景存储仍是进程内内存（定位本地单机演练），服务重启清空，未做持久化/多实例。
- 按需求“每个场景一次停一只”，当前不支持同时停多只 PDU，也不提供“停电中直接切换
  停电对象”（需先送电）；如后续演练需要多 PDU 串行检修或停电窗口内的更多拓扑，
  可在 `off_pdu` 基础上扩展为集合。
- 陷阱场景纠正后 `s1-moving` 停在中转口 B5、其原始目标 A1 在 600W 上限下终局不可达，
  这是场景容量设计的预期结论（API 以 `solvable=false` + 卡点表达）；标准 happy 场景
  则完整走到目标并安全送电。
