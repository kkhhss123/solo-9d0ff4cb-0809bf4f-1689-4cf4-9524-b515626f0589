# 复电过程审计：实测功率核对演示

值班员在复电过程中需要按**模拟分钟**核对交换机每个端口的实际供电是否超过
预算。本文档说明审计入口的规则，并给出一个 **故障后迟到读数** 的完整演示
（`scripts/demo_audit.sh` 可直接复现）。

## 1. 审计规则

1. **按实际事件切分状态，不沿用故障前计划。** 端口在某分钟的状态
   （`STARTING` / `STEADY` / `FAILED` / `OFF`）完全由事件日志中的
   `POWER_ON`、`STEADY`、`PORT_FAULT` 实际事件重建；计划只用于调度，
   审计不读取计划表。对 `OFF`/`FAILED` 分钟提交读数会被拒绝（422）。
2. **读数带全局唯一编号，重复提交只记一次。** 同一 `reading_id` 内容一致时
   返回 `DUPLICATE_IGNORED`，读数总数不增加；同编号不同内容返回 409。
   同一端口同一分钟只接受一条读数（槽位冲突返回 409）。
3. **迟到读数触发受影响分钟重算。** 读数允许晚于所属分钟提交，提交后立即
   重算该分钟结论；时钟推进或故障改变事件时间线时，已产生的结论缓存整体
   作废，下次查询按新事件重算。
4. **缺任一端口读数即“待核”。** 分钟内所有实际受电端口
   （`ONLINE`/`STARTING`/`STEADY`）都必须有读数，缺任一即 `PENDING`，
   不做预算判定；读数齐全后才输出正式结论。
5. **齐全后判断预算并列出超限端口。**
   * 分钟实测合计 > 预算 → `OVER_BUDGET`，否则 `OK`；
   * 同时逐端口比对其**当前状态限额**：启动中比 `peak_power`，
     稳态/在线比 `steady_power`，超限端口列入 `over_limit_ports`。
6. **审计不阻塞复电。** 任何待核/超限状态下都可继续推进时钟、报故障。

## 2. 审计 API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/audit/readings` | 提交一条读数 `{reading_id, port_id, minute, measured_power}` |
| GET  | `/audit/minutes/{minute}` | 查询单分钟结论与采用读数（无读数返回 404） |
| GET  | `/audit/minutes` | 列出所有已收读数分钟的结论 |
| GET  | `/state` | 快照中新增 `audit` 摘要（读数总数 + 各分钟结论） |

分钟结论字段：

```json
{
  "minute": 0,
  "status": "OK | PENDING | OVER_BUDGET",
  "budget_w": 400,
  "required_port_count": 5,
  "missing_ports": ["C2"],
  "adopted_readings": [
    {"reading_id": "r-0-O1", "port_id": "O1", "measured_power_w": 60}
  ],
  "port_results": [
    {"port_id": "C1", "state": "STARTING", "expected_limit_w": 90,
     "reading_id": "r-0-C1", "measured_power_w": 96, "over_limit": true}
  ],
  "measured_total_w": 251,
  "partial_measured_total_w": 251,
  "total_over_budget": false,
  "over_limit_ports": [
    {"port_id": "C1", "state": "STARTING", "measured_power_w": 96,
     "expected_limit_w": 90, "excess_w": 6}
  ]
}
```

错误码：未录入场景 409；端口不存在 404；分钟无读数查询 404；未来分钟、
未受电端口、负功率等 422；编号/槽位冲突 409。

## 3. Docker Compose 演示（故障后迟到读数）

```bash
docker compose up --build -d
bash scripts/demo_audit.sh
docker compose down
```

演示脚本的时间线（预算 400W；t=0 实际加开 C1/C2/C3，C4 计划 t=3 上电）：

| 步骤 | 操作 | 预期结果 |
| --- | --- | --- |
| 1 | 分钟 0 只交 O1 一条读数 | `PENDING`，缺 O2/C1/C2/C3；C4 未受电不出现在缺失清单 |
| 2 | 按故障前计划给 C4 报分钟 0 读数 | 422 拒绝：C4 在分钟 0 实际为 `OFF` |
| 3 | 推进到 t=3，C4 报故障 | `PORT_FAULT` 实际事件落盘，复电/重排照常 |
| 4 | 迟到补齐分钟 0 其余 4 条读数 | 自动重算为正式结论（C1/C2/C3 按 `STARTING` 限额） |
| 5 | 重复提交同一 `reading_id` | `DUPLICATE_IGNORED`，读数总数不变 |
| 6 | 分钟 3 先交 4 条、再迟到补 C3=200W | 先 `PENDING` 后重算为 `OVER_BUDGET`（合计 405W）；C3 已转稳态，按 40W 限额列入超限端口；C4 已 `FAILED` 不要求读数 |
| 7 | `GET /audit/minutes` | 一次取回两分钟结论与全部采用读数 |

本环境无 Docker 守护进程，上述流程已在本机用 `uvicorn` 实跑通过；
在具备 Docker 的环境执行同一条 `docker compose up --build -d` 即可复现。
