#!/usr/bin/env bash
# 复电审计演示（仅依赖 curl + jq）：故障切分状态、缺读数待核、
# 迟到读数重算、重复提交去重、预算判定与超限端口清单。
# 用法：BASE=http://127.0.0.1:8000 scripts/demo_audit.sh
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
say() { printf '\n\033[1;36m== %s ==\033[0m\n' "$1"; }

post() { curl -fsS -X POST "$BASE$1" -H 'Content-Type: application/json' ${2:+ -d "$2"}; }
reading() { # reading_id port_id minute measured_power
  post /audit/readings "{\"reading_id\":\"$1\",\"port_id\":\"$2\",\"minute\":$3,\"measured_power\":$4}"
}

say "0. 健康检查并重置会话"
curl -fsS "$BASE/health" | jq .
curl -fsS -X POST "$BASE/reset" >/dev/null

say "1. 录入场景：预算 400W；在线 O1/O2=60/30W；4 个待恢复端口（t=0 实际加开 C1/C2/C3，C4 计划 t=3 上电）"
post /scenario '{
  "budget": 400,
  "ports": [
    {"id": "O1", "role": "ONLINE",  "steady_power": 60},
    {"id": "O2", "role": "ONLINE",  "steady_power": 30},
    {"id": "C1", "role": "RECOVER", "peak_power": 90,  "startup_duration": 4, "steady_power": 60},
    {"id": "C2", "role": "RECOVER", "peak_power": 75,  "startup_duration": 2, "steady_power": 55},
    {"id": "C3", "role": "RECOVER", "peak_power": 105, "startup_duration": 3, "steady_power": 40},
    {"id": "C4", "role": "RECOVER", "peak_power": 95,  "startup_duration": 5, "steady_power": 30}
  ]
}' | jq '{clock, current_draw, ports: [.ports[] | {id, status}]}'

say "2. 分钟 0 只先交 O1 一条读数 -> 结论 PENDING（缺 O2/C1/C2/C3；C4 未受电不要求）"
reading r-m0-O1 O1 0 60 | jq '.minute_conclusion | {minute, status, missing_ports, adopted_readings}'

say "3. 按故障前计划给 C4 报分钟 0 读数会被拒绝：C4 在分钟 0 实际状态为 OFF"
curl -sS -X POST "$BASE/audit/readings" -H 'Content-Type: application/json' \
  -d '{"reading_id":"r-m0-C4-bad","port_id":"C4","minute":0,"measured_power":95}' | jq .

say "4. 推进到 t=3 后让正在启动的 C4 报故障（实际事件：PORT_FAULT），审计不阻塞复电"
post /clock/advance '{"minutes": 3}' | jq '{clock, ports: [.ports[] | {id, status}]}'
post /ports/C4/fault | jq '{clock, ports: [.ports[] | {id, status}]}'

say "5. 迟到读数补齐分钟 0：状态按实际事件重建（C1/C2/C3 在分钟 0 为 STARTING，C4 未受电）"
for args in "r-m0-O2 O2 0 30" "r-m0-C1 C1 0 88" "r-m0-C2 C2 0 72" "r-m0-C3 C3 0 101"; do
  # shellcheck disable=SC2086
  reading $args >/dev/null
done
curl -fsS "$BASE/audit/minutes/0" | jq '{
  minute, status, measured_total_w, total_over_budget,
  port_results: [.port_results[] | {port_id, state, expected_limit_w, measured_power_w, over_limit}]
}'

say "6. 重复提交同一读数编号：内容一致只记一次（DUPLICATE_IGNORED，读数总数不增加）"
reading r-m0-O1 O1 0 60 | jq '{outcome, reading_id}'
curl -fsS "$BASE/audit/minutes" | jq '{reading_count, minutes: [.minutes[] | {minute, status}]}'

say "7. 分钟 3（C4 故障时刻）读数：C4 已 FAILED 不要求读数；C3 已转稳态（限额 40W），实测 200W 超限且合计超预算"
for args in "r-m3-O1 O1 3 60" "r-m3-O2 O2 3 30" "r-m3-C1 C1 3 60" "r-m3-C2 C2 3 55"; do
  # shellcheck disable=SC2086
  reading $args >/dev/null
done
say "   先缺 C3 -> PENDING；迟到补 C3 后重算为 OVER_BUDGET"
curl -fsS "$BASE/audit/minutes/3" | jq '{minute, status, missing_ports}'
reading r-m3-C3 C3 3 200 | jq '.minute_conclusion | {
  minute, status, measured_total_w, total_over_budget, over_limit_ports
}'

say "8. 汇总查询：全部分钟结论与采用读数"
curl -fsS "$BASE/audit/minutes" | jq '{reading_count, minutes: [.minutes[] | {minute, status, measured_total_w, missing_ports}]}'

say "审计演示结束"
