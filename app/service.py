"""演练会话状态管理：录入场景、推进时钟、故障注入、重排计划。"""
from __future__ import annotations

from threading import Lock

from .audit import (
    ACCEPTED,
    DUPLICATE_IGNORED,
    FUTURE_MINUTE,
    ID_CONFLICT,
    SLOT_CONFLICT,
    UNKNOWN_PORT,
    UNPOWERED,
    AuditStore,
    port_state_at,
)
from .scheduler import (
    EPS,
    PlanEntry,
    Port,
    Scenario,
    build_greedy_plan,
    round6,
)


class ServiceError(Exception):
    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        super().__init__(message)


class DrillService:
    def __init__(self) -> None:
        self._lock = Lock()
        self.scn: Scenario | None = None
        self.plan_feasible: bool = False
        self.plan_entries: list[PlanEntry] = []
        self.plan_reason: dict | None = None
        self.event_log: list[dict] = []
        self.audit = AuditStore()

    # ------------------------------------------------------------------ #
    def reset(self) -> None:
        with self._lock:
            self.scn = None
            self.plan_feasible = False
            self.plan_entries = []
            self.plan_reason = None
            self.event_log = []
            self.audit.reset()

    def configure(self, budget: float, ports_in: list[dict]) -> dict:
        with self._lock:
            if budget <= 0:
                raise ServiceError(422, "供电预算必须为正数。")
            if not ports_in:
                raise ServiceError(422, "至少需要录入一个端口。")
            ids = [p["id"] for p in ports_in]
            if len(set(ids)) != len(ids):
                raise ServiceError(422, "端口 id 不允许重复。")

            scn = Scenario(budget=round6(budget))
            online_steady = 0.0
            for item in ports_in:
                pid = str(item["id"])
                role = item["role"]
                steady = round6(float(item["steady_power"]))
                if steady < 0:
                    raise ServiceError(422, f"端口 {pid} 功率不能为负。")
                if role == "ONLINE":
                    scn.ports[pid] = Port(id=pid, role="ONLINE", steady_power=steady,
                                          status="ONLINE")
                    online_steady = round6(online_steady + steady)
                elif role == "RECOVER":
                    peak = round6(float(item["peak_power"]))
                    duration = round6(float(item["startup_duration"]))
                    if peak + EPS < steady:
                        raise ServiceError(
                            422,
                            f"端口 {pid} 的启动峰值 {peak}W 不能小于稳态功率 {steady}W。",
                        )
                    if duration < 0:
                        raise ServiceError(422, f"端口 {pid} 的启动时长不能为负。")
                    scn.ports[pid] = Port(
                        id=pid, role="RECOVER", steady_power=steady,
                        peak_power=peak, startup_duration=duration, status="OFF",
                    )
                else:
                    raise ServiceError(422, f"端口 {pid} 的 role 必须是 ONLINE 或 RECOVER。")

            if online_steady > budget + EPS:
                raise ServiceError(
                    422,
                    f"原有在线端口持续供电合计 {online_steady}W，已超过预算 {budget}W。",
                )
            self.scn = scn
            self.event_log = [{
                "at": scn.now, "event": "CONFIGURED",
                "detail": {"budget": budget, "online_draw": online_steady},
            }]
            # 重配场景：旧审计读数与新端口/事件时间线不再对应，整体作废
            self.audit.reset()
            self._replan_locked()
            # 立即加开所有 power_on_at=0 的端口
            self._apply_due_power_ons([])
            return self._snapshot_locked()

    # ------------------------------------------------------------------ #
    def advance(self, minutes: float) -> dict:
        with self._lock:
            self._require_scenario()
            if minutes <= 0:
                raise ServiceError(422, "推进时长必须为正数。")
            target = round6(self.scn.now + minutes)
            events = []
            # 先按计划把到点（含当前时刻）的端口上电
            self._apply_due_power_ons(events)
            # 逐事件推进：启动结束 / 计划上电，保证每次重排基于实际占用
            while True:
                finish_events = [
                    p.finish_at for p in self.scn.starting_ports()
                    if p.finish_at is not None and p.finish_at <= target + EPS
                ]
                due_plan = [
                    e.power_on_at for e in self.plan_entries
                    if e.power_on_at > self.scn.now + EPS and e.power_on_at <= target + EPS
                    and self.scn.ports[e.port_id].status == "OFF"
                ]
                milestones = finish_events + due_plan
                if not milestones:
                    break
                nxt = round6(min(milestones))
                self.scn.now = nxt
                self._settle_finishes(events)
                self._apply_due_power_ons(events)
            self.scn.now = target
            self._settle_finishes(events)
            self.event_log.append({"at": target, "event": "CLOCK_ADVANCE",
                                   "detail": {"events": events}})
            # 时钟推进产生新的实际上电/转稳态事件，历史分钟结论需按新时间线重算
            self.audit.invalidate()
            # 时钟推进后同样尝试贪心补开（例如故障导致计划失效后的空档）
            self._replan_locked()
            self._apply_due_power_ons(events)
            return self._snapshot_locked()

    def fault(self, port_id: str) -> dict:
        with self._lock:
            self._require_scenario()
            p = self.scn.ports.get(port_id)
            if p is None:
                raise ServiceError(404, f"端口 {port_id} 不存在。")
            if p.status != "STARTING":
                raise ServiceError(
                    400,
                    f"仅正在启动（STARTING）的端口可报故障，当前 {port_id} 状态为 {p.status}。",
                )
            p.status = "FAILED"
            self.event_log.append({
                "at": self.scn.now, "event": "PORT_FAULT",
                "detail": {"port_id": port_id, "powered_on_at": p.powered_on_at},
            })
            p.powered_on_at = None
            p.finish_at = None
            # 故障改变了端口实际状态，已产生的分钟结论必须作废重算
            self.audit.invalidate()
            # 后续计划按实际占用重排
            self._replan_locked()
            self._apply_due_power_ons([])
            return self._snapshot_locked()

    def snapshot(self) -> dict:
        with self._lock:
            self._require_scenario()
            return self._snapshot_locked()

    # ------------------------------------------------------------------ #
    # 审计：实测功率读数提交与分钟结论查询
    # ------------------------------------------------------------------ #
    def _port_powered_at_locked(self, port_id: str, minute: float) -> bool:
        """按实际事件（而非计划）判定端口在 minute 时刻是否受电。"""
        port = self.scn.ports[port_id]
        if port.role == "ONLINE":
            return True
        return port_state_at(port_id, minute, self.event_log) in (
            "STARTING", "STEADY")

    def submit_reading(self, reading_id: str, port_id: str, minute: float,
                       measured_power: float) -> dict:
        with self._lock:
            self._require_scenario()
            minute = round6(minute)
            measured_power = round6(measured_power)
            if minute < 0:
                raise ServiceError(422, "模拟分钟不能为负。")
            if measured_power < 0:
                raise ServiceError(422, "实测功率不能为负。")
            port = self.scn.ports.get(port_id)
            known = port is not None
            powered = known and self._port_powered_at_locked(port_id, minute)
            outcome, reading = self.audit.submit(
                reading_id, port_id, minute, measured_power,
                powered=powered, known_port=known, clock_now=self.scn.now,
            )
            if outcome == ID_CONFLICT:
                raise ServiceError(
                    409,
                    f"读数编号 {reading_id} 已存在且内容不一致"
                    f"（已记录：端口 {reading.port_id}、分钟 {reading.minute}、"
                    f"功率 {reading.measured_power}W），同一编号不允许重复提交不同读数。",
                )
            if outcome == SLOT_CONFLICT:
                raise ServiceError(
                    409,
                    f"端口 {port_id} 在分钟 {minute} 已有读数 {reading.reading_id}，"
                    "同一端口同一分钟只接受一条读数。",
                )
            if outcome == UNKNOWN_PORT:
                raise ServiceError(404, f"端口 {port_id} 不存在。")
            if outcome == FUTURE_MINUTE:
                raise ServiceError(
                    422,
                    f"分钟 {minute} 晚于当前模拟时钟 {self.scn.now}，"
                    "暂不接受未来分钟的读数。",
                )
            if outcome == UNPOWERED:
                state = port_state_at(port_id, minute, self.event_log)
                raise ServiceError(
                    422,
                    f"端口 {port_id} 在分钟 {minute} 的实际状态为 {state}（未受电），"
                    "审计只接受实际受电（ONLINE/STARTING/STEADY）端口的读数。",
                )
            # ACCEPTED 或 DUPLICATE_IGNORED：迟到读数与重复提交都会在此重算分钟结论
            conclusion = self.audit.evaluate_minute(
                minute, self.scn, self.event_log)
            return {
                "outcome": outcome,
                "reading_id": reading_id,
                "minute": minute,
                "port_id": port_id,
                "measured_power_w": measured_power,
                "minute_conclusion": conclusion,
            }

    def get_minute_audit(self, minute: float) -> dict:
        with self._lock:
            self._require_scenario()
            minute = round6(minute)
            if not self.audit.has_minute(minute):
                raise ServiceError(
                    404, f"分钟 {minute} 尚未收到任何读数，无审计结论。")
            return self.audit.evaluate_minute(minute, self.scn, self.event_log)

    def list_audits(self) -> dict:
        with self._lock:
            self._require_scenario()
            minutes = self.audit.minutes_with_readings()
            return {
                "clock": round6(self.scn.now),
                "budget": self.scn.budget,
                "reading_count": self.audit.reading_count(),
                "minutes": [
                    self.audit.evaluate_minute(m, self.scn, self.event_log)
                    for m in minutes
                ],
            }

    # ------------------------------------------------------------------ #
    def _require_scenario(self) -> None:
        if self.scn is None:
            raise ServiceError(409, "尚未录入演练场景，请先调用 POST /scenario。")

    def _replan_locked(self) -> None:
        result = build_greedy_plan(self.scn)
        self.plan_feasible = result.feasible
        self.plan_entries = result.entries
        self.plan_reason = None if result.feasible else {
            "stalled_at": result.stalled_at,
            **result.reason,
        }
        if not result.feasible:
            self.event_log.append({
                "at": self.scn.now, "event": "NO_FEASIBLE_PLAN",
                "detail": self.plan_reason,
            })

    def _apply_due_power_ons(self, events: list[dict]) -> None:
        """把计划表中 power_on_at <= now 的 OFF 端口实际上电。"""
        for e in self.plan_entries:
            p = self.scn.ports[e.port_id]
            if p.status == "OFF" and e.power_on_at <= self.scn.now + EPS:
                p.status = "STARTING"
                p.powered_on_at = e.power_on_at
                p.finish_at = e.finish_at
                events.append({"at": e.power_on_at, "event": "POWER_ON",
                               "port_id": p.id})
                self.event_log.append({
                    "at": e.power_on_at, "event": "POWER_ON",
                    "detail": {"port_id": p.id, "peak_power": p.peak_power,
                               "startup_duration": p.startup_duration},
                })

    def _settle_finishes(self, events: list[dict]) -> None:
        for p in self.scn.starting_ports():
            if p.finish_at is not None and self.scn.now >= p.finish_at - EPS:
                p.status = "STEADY"
                events.append({"at": self.scn.now, "event": "STEADY",
                               "port_id": p.id})
                self.event_log.append({
                    "at": self.scn.now, "event": "STEADY",
                    "detail": {"port_id": p.id, "steady_power": p.steady_power},
                })

    # ------------------------------------------------------------------ #
    def _snapshot_locked(self) -> dict:
        scn = self.scn
        ports = []
        for p in sorted(scn.ports.values(), key=lambda x: x.id):
            ports.append({
                "id": p.id,
                "role": p.role,
                "status": p.status,
                "steady_power": p.steady_power,
                "peak_power": p.peak_power,
                "startup_duration": p.startup_duration,
                "powered_on_at": p.powered_on_at,
                "finish_at": p.finish_at,
                "current_draw": p.draw_at(scn.now),
            })
        return {
            "clock": round6(scn.now),
            "budget": scn.budget,
            "current_draw": scn.current_draw(),
            "headroom": round6(scn.budget - scn.current_draw()),
            "plan": {
                "feasible": self.plan_feasible,
                "power_on_schedule": [
                    {
                        "port_id": e.port_id,
                        "power_on_at": e.power_on_at,
                        "finish_at": e.finish_at,
                        "peak_power": e.peak_power,
                        "steady_power": e.steady_power,
                    }
                    for e in self.plan_entries
                ],
                "reason": self.plan_reason,
            },
            "ports": ports,
            "audit": {
                "reading_count": self.audit.reading_count(),
                "minutes": [
                    self.audit.evaluate_minute(m, self.scn, self.event_log)
                    for m in self.audit.minutes_with_readings()
                ],
            },
            "events": list(self.event_log),
        }


service = DrillService()
