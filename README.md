# PoE 交换机复电演练 API

园区部分设备掉电后，值班员通过本演练 API 模拟 PoE 交换机恢复摄像机与无线 AP：
录入供电预算、原有在线端口功率、待恢复端口的启动峰值/启动时长/稳态功率，
系统在**任一时刻总功率不超过预算**的前提下生成各端口上电时间；支持推进
模拟时钟、对正在启动的端口注入故障，故障后按实际功率占用重排后续计划。

## 1. 规则与建模

* 功率单位 W，时间单位为模拟时钟“分钟”。
* 端口角色：
  * `ONLINE`：原有在线端口，持续供电，功率恒定，录入时校验其合计不超预算；
  * `RECOVER`：待恢复端口，录入 `peak_power`（启动峰值）、`startup_duration`
    （启动时长）、`steady_power`（稳态功率），校验 **峰值 ≥ 稳态**。
* 端口状态机：`OFF -> STARTING -> STEADY`，启动期按峰值计费、结束后按稳态；
  故障端口进入 `FAILED`，断电并退出本轮。
* 硬约束：任意时刻 `Σ 在线端口稳态 + Σ 启动中峰值 + Σ 已稳态端口稳态 ≤ 预算`。
* 调度规则（题面原文）：**只要当前加开一个端口仍然安全，且余下端口还能
  全部恢复，就立即加开**。无完整方案时给出原因，待恢复端口保持断电。

### 调度算法（`app/scheduler.py`）

1. **串行等价性**：若一组端口存在任意（含并行）可行上电方案，则按实际上电
   时刻排序、逐个串行启动也必然可行（串行时基线上的功率只减不增）。因此
   “余下端口能否全部恢复”等价于“是否存在一个串行启动次序”。
2. `feasible_sequence(budget, base, ports)`：带记忆化的 DFS 判定串行次序，
   先走贪心快速通道（每步选可启动且峰值最小者），再做有节点上限的回溯，
   防止极端紧预算下子集枚举爆炸（超限按“无法证明可行”安全处理）。
3. 主调度按模拟时间推进，每时刻先把到点端口 `STARTING -> STEADY`，再按
   端口 id 顺序考察 `OFF` 端口，同时满足两个条件才立即上电：
   * 当前实际占用 + 该端口峰值 ≤ 预算；
   * 在“所有在途端口均已转稳态”的**乐观下界基线**上，加上该端口后，
     其余 `OFF` 端口仍能串行排开（必要且充分的可恢复性判定）。
4. 本时刻无可加开但仍有启动中端口时，时钟跳到最近的启动结束时刻；
   若已无启动中端口而 `OFF` 端口仍在，判定无完整方案，返回结构化原因：
   * `STEADY_OVERFLOW`：稳态总功率超预算，跳过峰值也无法同时在线；
   * `PEAK_NOT_SEQUENCEABLE`：稳态可容纳，但任何启动次序的峰值瞬间都超预算。

复杂度：主循环每端口至多上电一次；可行性判定带结果缓存（同基线+同剩余
集合复用），实测 24 端口、300 组随机场景单场景最坏 < 1 ms。

## 2. API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET  | `/health` | 健康检查 |
| POST | `/scenario` | 录入预算与端口，立即生成首轮计划并加开 t=0 端口 |
| POST | `/clock/advance` | body `{"minutes": n}` 推进时钟，到点自动上电/转稳态并重排 |
| POST | `/ports/{port_id}/fault` | 正在启动的端口报故障，断电退出，按实际占用重排 |
| POST | `/audit/readings` | 提交端口分钟级实测功率读数（带唯一编号，幂等去重、迟到重算） |
| GET  | `/audit/minutes/{minute}` | 查询单分钟审计结论与采用读数 |
| GET  | `/audit/minutes` | 列出所有已收读数分钟的审计结论 |
| GET  | `/state` | 查看时钟、当前占用/余量、计划、端口状态、审计摘要与事件日志 |
| POST | `/reset` | 清空演练会话（含审计读数） |

录入报文示例：

```json
{
  "budget": 400,
  "ports": [
    {"id": "O1", "role": "ONLINE",  "steady_power": 60},
    {"id": "C1", "role": "RECOVER", "peak_power": 90,  "startup_duration": 4, "steady_power": 60},
    {"id": "C2", "role": "RECOVER", "peak_power": 75,  "startup_duration": 2, "steady_power": 55}
  ]
}
```

校验失败返回 HTTP 422 与中文错误信息；未录入场景调用返回 409；
对非 `STARTING` 端口报故障返回 400，端口不存在返回 404。

### 复电审计（`app/audit.py`）

值班员按模拟分钟核对每个端口的**实测功率**是否超预算：

* **只认真实事件**：端口分钟状态由事件日志中的 `POWER_ON`/`STEADY`/
  `PORT_FAULT` 重建，故障前计划不参与审计；`OFF`/`FAILED` 分钟不要求读数，
  对其提交读数返回 422。
* **幂等去重**：读数带全局唯一 `reading_id`，同编号同内容重复提交返回
  `DUPLICATE_IGNORED` 且只记一次；同编号不同内容返回 409。
* **迟到重算**：读数可晚于所属分钟提交，提交即重算该分钟；时钟推进/故障
  改变事件时间线后，历史分钟结论缓存整体作废，下次查询按新事件重算。
* **待核与判定**：分钟内任一实际受电端口缺读数即为 `PENDING`，不做预算
  判定；齐全后实测合计超预算判 `OVER_BUDGET`，并逐端口列出超出当前状态
  限额（启动比峰值、稳态/在线比稳态值）的端口。
* 审计与复电互不阻塞：待核/超限期间仍可推进时钟、报故障。

完整字段说明与“故障后迟到读数”演示见 [`docs/audit.md`](docs/audit.md)，
对应脚本 `scripts/demo_audit.sh`。

## 3. 用 Docker Compose 启动

```bash
docker compose up --build -d
docker compose ps
curl http://127.0.0.1:8000/health
bash scripts/demo.sh           # 端到端演示：录入->推进->故障->重排->不可行场景
bash scripts/demo_audit.sh     # 审计演示：待核->故障切分->迟到读数重算->超限清单
docker compose logs -f
docker compose down
```

镜像基于 `python:3.11-slim`，仅安装 `requirements.txt` 中的
fastapi / uvicorn / pydantic，监听 8000 端口并带 healthcheck。

## 4. 本地直接运行（无 Docker 时）

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 5. 自测

```bash
python3 -m unittest discover -s tests -v          # 核心调度 + 服务层（仅标准库）
# 含 HTTP 层用例（需 fastapi/starlette/httpx）：
python3 -m unittest discover -s tests -v
```

* `tests/test_scheduler.py`（15 例）：立即上电、错峰、回退换序、两类
  不可行原因、峰值<稳态校验、时钟推进、故障重排、不可行时保持断电、
  200 组随机场景预算永不超限。
* `tests/test_api.py`（15 例）：路由、422/409/400/404 错误码、端到端
  复电/时钟/故障流程，以及审计入口的待核/迟到重算/幂等/超限/故障并存。
* `tests/test_audit.py`（18 例）：事件重建状态、读数校验、幂等去重、
  分钟结论（PENDING/OK/OVER_BUDGET）、迟到重算、故障切分作废与并发提交。

另做过 2000 组随机场景重放验证：**预算超限 0 次、不可行误判 0 次**。

## 6. 目录结构

```
app/
  scheduler.py   # 纯函数调度核心：状态模型、可行性判定、贪心时间线
  audit.py       # 审计核心：实际事件重建状态、读数存储、分钟结论与缓存
  service.py     # 会话状态、时钟推进、故障注入、重排、审计入口
  main.py        # FastAPI 路由与请求校验
tests/           # unittest 自测（含审计专项）
docs/audit.md    # 审计规则与故障后迟到读数演示说明
scripts/demo.sh        # curl+jq 端到端复电演示
scripts/demo_audit.sh  # curl+jq 审计演示（故障后迟到读数）
Dockerfile, docker-compose.yml, requirements.txt
```

## 7. 已知余项

* 本环境无 Docker 守护进程，`docker compose up --build` 需在具备 Docker 的
  环境执行；compose/Dockerfile 已通过 YAML 与构建配置静态校验，本机已用
  uvicorn 实跑全部 HTTP 流程、两套演示脚本与全部自测。
* `feasible_sequence` 的回溯节点上限为 5 万（交换机端口规模远不会触及）；
  超限时偏保守地判定“不可恢复”，宁可暂缓上电也不会产生超预算方案。
* 服务为单进程内存态、带锁串行化，未做持久化与多副本；审计读数同样仅保
  存在内存中，`POST /reset` 或重新录入场景会清空，适合演练/单机演示。
