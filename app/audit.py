"""复电过程审计：按模拟分钟核对各端口实测功率是否超预算。

设计要点
--------
* **只认真实事件，不看计划**：每个端口在某一分钟处于什么状态（启动中 /
  稳态 / 故障断电 / 未上电），完全由事件日志中的 ``POWER_ON``、``STEADY``、
  ``PORT_FAULT`` 实际事件重建。故障前生成的上电计划可能已被故障/重排作废，
  审计不允许沿用计划数据。
* **读数幂等**：每条实测读数带全局唯一编号 ``reading_id``，重复提交同一编号
  只记一次（内容一致时静默去重，内容不一致时报冲突），保证值班员重试安全。
* **迟到读数重算**：读数允许晚于其所属分钟提交；审计结论按当前已收到的读数
  即时重算，受影响分钟从“待核”自动转为正式结论。
* **缺读数即待核**：该分钟内所有实际受电端口（ONLINE/STARTING/STEADY）都必须
  有读数，缺任一端口即标记 ``PENDING``，不做预算判定；读数齐全后才判断
  总功率是否超预算，并逐端口列出超出其当前状态限额（启动=峰值、稳态=稳态值）
  的端口。

本模块不自带锁：所有方法均在 ``DrillService`` 的会话锁内调用。
"""
from __future__ import annotations

from dataclasses import dataclass

from .scheduler import EPS, round6

# 审计结论状态
PENDING = "PENDING"            # 受电端口读数不齐，待核
OK = "OK"                      # 读数齐全，总功率与各端口限额均未超
OVER_BUDGET = "OVER_BUDGET"    # 读数齐全，分钟总功率超过供电预算

# 提交读数的处理结果
ACCEPTED = "ACCEPTED"
DUPLICATE_IGNORED = "DUPLICATE_IGNORED"
SLOT_CONFLICT = "SLOT_CONFLICT"
ID_CONFLICT = "ID_CONFLICT"
UNPOWERED = "UNPOWERED"
FUTURE_MINUTE = "FUTURE_MINUTE"
UNKNOWN_PORT = "UNKNOWN_PORT"


@dataclass
class Reading:
    """一条端口分钟级实测功率读数。"""
    reading_id: str
    port_id: str
    minute: float
    measured_power: float
    seq: int                     # 接收序号，用于还原迟到提交顺序

    def as_dict(self) -> dict:
        return {
            "reading_id": self.reading_id,
            "port_id": self.port_id,
            "minute": self.minute,
            "measured_power": self.measured_power,
            "received_seq": self.seq,
        }


def port_state_at(port_id: str, minute: float, events: list[dict]) -> str:
    """按实际事件日志重建端口在 minute 时刻的状态。

    取事件时间 ``at <= minute`` 中最后一条该端口的生命周期事件：
    ``POWER_ON -> STARTING``、``STEADY -> STEADY``、``PORT_FAULT -> FAILED``；
    没有任何事件则为 ``OFF``。ONLINE 端口不产生生命周期事件，由调用方按
    端口表直接判定。
    """
    state = "OFF"
    for ev in events:  # 事件日志按追加顺序即时间顺序排列
        if ev["at"] > minute + EPS:
            break
        detail = ev.get("detail") or {}
        if detail.get("port_id") != port_id:
            continue
        kind = ev["event"]
        if kind == "POWER_ON":
            state = "STARTING"
        elif kind == "STEADY":
            state = "STEADY"
        elif kind == "PORT_FAULT":
            state = "FAILED"
    return state


def expected_limit(port) -> float:
    """端口在其当前状态下允许的功率上限。"""
    if port.status == "STARTING":
        return port.peak_power
    return port.steady_power  # ONLINE / STEADY


class AuditStore:
    """保存实测读数并产出分钟审计结论。"""

    def __init__(self) -> None:
        self._readings: dict[str, Reading] = {}
        # (minute, port_id) -> reading_id：同一端口同一分钟只允许一条读数
        self._slot_index: dict[tuple[float, str], str] = {}
        self._cache: dict[float, dict] = {}
        self._version = 0          # 读数或端口状态变化时自增，使旧结论失效
        self._seq = 0

    # ------------------------------------------------------------------ #
    def reset(self) -> None:
        self._readings.clear()
        self._slot_index.clear()
        self._cache.clear()
        self._version = 0
        self._seq = 0

    def invalidate(self) -> None:
        """端口状态/时钟发生变化（推进、故障、重配）时作废全部缓存结论。"""
        self._cache.clear()
        self._version += 1

    def reading_count(self) -> int:
        return len(self._readings)

    def minutes_with_readings(self) -> list[float]:
        minutes = {r.minute for r in self._readings.values()}
        return sorted(minutes)

    def has_minute(self, minute: float) -> bool:
        return any(abs(r.minute - minute) <= EPS for r in self._readings.values())

    def get_reading(self, reading_id: str) -> Reading | None:
        return self._readings.get(reading_id)

    def slot_reading(self, minute: float, port_id: str) -> Reading | None:
        rid = self._slot_index.get((round6(minute), port_id))
        return self._readings.get(rid) if rid else None

    # ------------------------------------------------------------------ #
    def submit(self, reading_id: str, port_id: str, minute: float,
               measured_power: float, *, powered: bool, known_port: bool,
               clock_now: float) -> tuple[str, Reading | None]:
        """提交一条读数，返回 (处理结果, Reading 对象)。

        前置校验（``powered``/``known_port``/``clock_now``）由服务层基于
        实际事件日志计算后传入，保证审计模块保持纯存储/纯判定职责。
        """
        minute = round6(minute)
        measured_power = round6(measured_power)

        existing = self._readings.get(reading_id)
        if existing is not None:
            same_payload = (
                existing.port_id == port_id
                and abs(existing.minute - minute) <= EPS
                and abs(existing.measured_power - measured_power) <= EPS
            )
            if same_payload:
                return DUPLICATE_IGNORED, existing
            return ID_CONFLICT, existing

        if not known_port:
            return UNKNOWN_PORT, None
        if minute > clock_now + EPS:
            return FUTURE_MINUTE, None
        if not powered:
            return UNPOWERED, None
        occupant = self._slot_index.get((minute, port_id))
        if occupant is not None:
            return SLOT_CONFLICT, self._readings[occupant]

        self._seq += 1
        reading = Reading(
            reading_id=reading_id, port_id=port_id, minute=minute,
            measured_power=measured_power, seq=self._seq,
        )
        self._readings[reading_id] = reading
        self._slot_index[(minute, port_id)] = reading_id
        self._cache.pop(minute, None)
        self._version += 1
        return ACCEPTED, reading

    # ------------------------------------------------------------------ #
    def evaluate_minute(self, minute: float, scn, events: list[dict]) -> dict:
        """计算某一分钟的审计结论（带版本缓存）。"""
        minute = round6(minute)
        cached = self._cache.get(minute)
        if cached is not None and cached.get("_version") == self._version:
            return self._public(cached)

        slots = {
            r.port_id: r for r in self._readings.values()
            if abs(r.minute - minute) <= EPS
        }
        required: list[str] = []   # 该分钟实际受电的端口
        missing: list[str] = []
        adopted: list[dict] = []
        over_limit: list[dict] = []
        measured_total = 0.0

        for pid in sorted(scn.ports):
            port = scn.ports[pid]
            if port.role == "ONLINE":
                state = "ONLINE"
            else:
                state = port_state_at(pid, minute, events)
            if state not in ("ONLINE", "STARTING", "STEADY"):
                continue  # OFF / FAILED：该分钟未受电，不需要读数
            limit = expected_limit(port) if state == "STARTING" else port.steady_power
            required.append(pid)
            reading = slots.get(pid)
            if reading is None:
                missing.append(pid)
                continue
            measured_total = round6(measured_total + reading.measured_power)
            adopted.append({
                "reading_id": reading.reading_id,
                "port_id": pid,
                "measured_power_w": reading.measured_power,
            })
            if reading.measured_power > limit + EPS:
                over_limit.append({
                    "port_id": pid,
                    "state": state,
                    "measured_power_w": reading.measured_power,
                    "expected_limit_w": limit,
                    "excess_w": round6(reading.measured_power - limit),
                })

        conclusion = self._build(
            minute, scn, required, missing, adopted, over_limit,
            measured_total, slots, events,
        )
        self._cache[minute] = dict(conclusion)
        self._cache[minute]["_version"] = self._version
        return self._public(conclusion)

    # ------------------------------------------------------------------ #
    def _build(self, minute, scn, required, missing, adopted, over_limit,
               measured_total, slots, events) -> dict:
        port_rows = []
        for pid in required:
            port = scn.ports[pid]
            state = "ONLINE" if port.role == "ONLINE" else port_state_at(pid, minute, events)
            limit = expected_limit(port) if state == "STARTING" else port.steady_power
            reading = slots.get(pid)
            port_rows.append({
                "port_id": pid,
                "state": state,
                "expected_limit_w": limit,
                "reading_id": reading.reading_id if reading else None,
                "measured_power_w": reading.measured_power if reading else None,
                "over_limit": bool(
                    reading is not None and reading.measured_power > limit + EPS
                ),
            })

        complete = not missing
        total_over = complete and measured_total > scn.budget + EPS
        if not complete:
            status = PENDING
        elif total_over:
            status = OVER_BUDGET
        else:
            status = OK

        return {
            "minute": minute,
            "status": status,
            "budget_w": scn.budget,
            "required_port_count": len(required),
            "missing_ports": missing,
            "adopted_readings": adopted,
            "port_results": port_rows,
            "measured_total_w": measured_total if complete else None,
            "partial_measured_total_w": measured_total,
            "total_over_budget": total_over if complete else None,
            "over_limit_ports": over_limit if complete else [],
        }

    @staticmethod
    def _public(conclusion: dict) -> dict:
        out = dict(conclusion)
        out.pop("_version", None)
        return out
