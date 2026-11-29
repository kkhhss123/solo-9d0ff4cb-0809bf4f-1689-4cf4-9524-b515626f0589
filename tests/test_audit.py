"""审计模块自测：事件重建状态、待核/预算判定、迟到重算、幂等去重、故障切分。

运行：
    PYTHONPATH=/tmp/pylibs python3 -m unittest tests.test_audit -v
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.audit import (  # noqa: E402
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
from app.scheduler import Port, Scenario  # noqa: E402
from app.service import DrillService, ServiceError  # noqa: E402

DEMO_PORTS = [
    {"id": "O1", "role": "ONLINE", "steady_power": 60},
    {"id": "O2", "role": "ONLINE", "steady_power": 30},
    {"id": "C1", "role": "RECOVER", "peak_power": 90,
     "startup_duration": 4, "steady_power": 60},
    {"id": "C2", "role": "RECOVER", "peak_power": 75,
     "startup_duration": 2, "steady_power": 55},
    {"id": "C3", "role": "RECOVER", "peak_power": 105,
     "startup_duration": 3, "steady_power": 40},
    {"id": "C4", "role": "RECOVER", "peak_power": 95,
     "startup_duration": 5, "steady_power": 30},
]


def configure_demo(svc=None):
    svc = svc or DrillService()
    svc.configure(400, DEMO_PORTS)
    return svc


def power_events(port_id, on_at, steady_at=None):
    evs = [{"at": on_at, "event": "POWER_ON", "detail": {"port_id": port_id}}]
    if steady_at is not None:
        evs.append({"at": steady_at, "event": "STEADY",
                    "detail": {"port_id": port_id}})
    return evs


class TestPortStateReconstruction(unittest.TestCase):
    def test_state_follows_actual_events_not_plan(self):
        events = []
        events += power_events("C1", 0, 4)
        events += power_events("C2", 1)
        events.append({"at": 2, "event": "PORT_FAULT",
                       "detail": {"port_id": "C2"}})
        events.sort(key=lambda e: (e["at"], e["event"]))

        self.assertEqual(port_state_at("C1", 0, events), "STARTING")
        self.assertEqual(port_state_at("C1", 3.9, events), "STARTING")
        self.assertEqual(port_state_at("C1", 4, events), "STEADY")
        self.assertEqual(port_state_at("C2", 1, events), "STARTING")
        # 故障事件之后：断电，不再受电
        self.assertEqual(port_state_at("C2", 2, events), "FAILED")
        self.assertEqual(port_state_at("C2", 9, events), "FAILED")
        # 无事件的端口保持 OFF
        self.assertEqual(port_state_at("C9", 5, events), "OFF")

    def test_event_at_exact_minute_is_included(self):
        events = power_events("C1", 3, 5)
        self.assertEqual(port_state_at("C1", 3, events), "STARTING")
        self.assertEqual(port_state_at("C1", 5, events), "STEADY")


class TestAuditStoreValidation(unittest.TestCase):
    def setUp(self):
        self.svc = configure_demo()
        self.store = self.svc.audit
        self.scn = self.svc.scn
        self.events = self.svc.event_log

    def _submit(self, rid, pid, minute, power):
        known = pid in self.scn.ports
        powered = known and self.svc._port_powered_at_locked(pid, minute)
        return self.store.submit(
            rid, pid, minute, power, powered=powered, known_port=known,
            clock_now=self.scn.now)[0]

    def test_accepts_online_and_powered_recover_ports(self):
        self.assertEqual(self._submit("r1", "O1", 0, 60), ACCEPTED)
        # t=0 时 C1 已实际上电（STARTING）
        self.assertEqual(self._submit("r2", "C1", 0, 88), ACCEPTED)

    def test_rejects_unpowered_off_port(self):
        # C4 在 t=0 仍是 OFF（计划 t=3 才上电），不能用计划时间读数
        self.assertEqual(self._submit("r3", "C4", 0, 90), UNPOWERED)

    def test_rejects_unknown_port_and_future_minute(self):
        self.assertEqual(self._submit("r4", "NOPE", 0, 10), UNKNOWN_PORT)
        self.assertEqual(self._submit("r5", "O1", 99, 10), FUTURE_MINUTE)

    def test_duplicate_id_is_idempotent(self):
        self.assertEqual(self._submit("r6", "O1", 0, 60), ACCEPTED)
        # 同编号同内容：只记一次
        self.assertEqual(self._submit("r6", "O1", 0, 60), DUPLICATE_IGNORED)
        self.assertEqual(self.store.reading_count(), 1)
        # 同编号不同内容：冲突
        self.assertEqual(self._submit("r6", "O1", 0, 70), ID_CONFLICT)
        self.assertEqual(self.store.reading_count(), 1)

    def test_one_reading_per_port_per_minute_slot(self):
        self.assertEqual(self._submit("r7", "O1", 0, 60), ACCEPTED)
        self.assertEqual(self._submit("r8", "O1", 0, 61), SLOT_CONFLICT)
        # 不同分钟同端口可以各一条
        self.svc.advance(1)
        self.assertEqual(
            self.store.submit("r9", "O1", 1, 60, powered=True, known_port=True,
                              clock_now=self.scn.now)[0],
            ACCEPTED)


class TestMinuteConclusions(unittest.TestCase):
    def setUp(self):
        self.svc = configure_demo()

    def _all_powered_readings(self, minute, overrides=None, seq_prefix="m"):
        """给某分钟全部受电端口补读数；overrides: {port_id: watts}。"""
        overrides = overrides or {}
        scn = self.svc.scn
        for pid in sorted(scn.ports):
            port = scn.ports[pid]
            if not self.svc._port_powered_at_locked(pid, minute):
                continue
            if self.svc.audit.slot_reading(minute, pid) is not None:
                continue  # 已有读数（含迟到提交），不重复占槽
            power = overrides.get(pid)
            if power is None:
                power = port.steady_power  # 缺省按不超限值
            self.svc.submit_reading(f"{seq_prefix}-{minute}-{pid}", pid,
                                    minute, power)

    def test_pending_until_all_powered_ports_report(self):
        # t=0 受电：O1 O2 C1 C2 C3（C4 OFF 不需要读数）
        self.svc.submit_reading("a", "O1", 0, 60)
        self.svc.submit_reading("b", "C1", 0, 90)
        conclusion = self.svc.get_minute_audit(0)
        self.assertEqual(conclusion["status"], "PENDING")
        self.assertIn("O2", conclusion["missing_ports"])
        self.assertIn("C2", conclusion["missing_ports"])
        self.assertIn("C3", conclusion["missing_ports"])
        self.assertNotIn("C4", conclusion["missing_ports"])  # 未受电不要求
        self.assertIsNone(conclusion["measured_total_w"])
        self.assertEqual(len(conclusion["adopted_readings"]), 2)

    def test_complete_within_budget_is_ok(self):
        self._all_powered_readings(0)  # 在线 90 + C1/C2/C3 稳态值 60+55+40 = 245
        conclusion = self.svc.get_minute_audit(0)
        self.assertEqual(conclusion["status"], "OK")
        self.assertEqual(conclusion["measured_total_w"], 245)
        self.assertFalse(conclusion["total_over_budget"])
        self.assertEqual(conclusion["over_limit_ports"], [])
        self.assertEqual(conclusion["required_port_count"], 5)

    def test_total_over_budget_lists_status_and_ports(self):
        # C3 实测 200W：既超其启动峰值 105W，也把分钟合计推过 400W 预算
        # （90 + 60 + 55 + 200 = 405）
        self._all_powered_readings(0, overrides={"C3": 200})
        conclusion = self.svc.get_minute_audit(0)
        self.assertEqual(conclusion["status"], "OVER_BUDGET")
        self.assertEqual(conclusion["measured_total_w"], 405)
        self.assertTrue(conclusion["total_over_budget"])
        self.assertEqual(
            [p["port_id"] for p in conclusion["over_limit_ports"]], ["C3"])

    def test_individual_port_over_its_state_limit(self):
        # C1 在 t=0 处于 STARTING，峰值限额 90W；实测 96W 超单端口限额
        self._all_powered_readings(0, overrides={"C1": 96})
        conclusion = self.svc.get_minute_audit(0)
        # 合计 366 <= 400，分钟总预算未超，但需列出超限端口
        self.assertEqual(conclusion["status"], "OK")
        self.assertEqual([p["port_id"] for p in conclusion["over_limit_ports"]],
                         ["C1"])
        row = next(p for p in conclusion["over_limit_ports"] if p["port_id"] == "C1")
        self.assertEqual(row["expected_limit_w"], 90)
        self.assertEqual(row["excess_w"], 6)
        # 转稳态后同一端口限额变为稳态 60W
        self.svc.advance(4)
        self._all_powered_readings(4, overrides={"C1": 62}, seq_prefix="t4")
        c4 = self.svc.get_minute_audit(4)
        over = next(p for p in c4["over_limit_ports"] if p["port_id"] == "C1")
        self.assertEqual(over["state"], "STEADY")
        self.assertEqual(over["expected_limit_w"], 60)

    def test_late_reading_recomputes_affected_minute(self):
        # 先只交 O1：分钟 1 待核
        self.svc.advance(1)
        self.svc.submit_reading("late-1", "O1", 1, 60)
        pending = self.svc.get_minute_audit(1)
        self.assertEqual(pending["status"], "PENDING")
        # 迟到的其余读数陆续补齐，结论自动重算
        self._all_powered_readings(1, seq_prefix="late")
        done = self.svc.get_minute_audit(1)
        self.assertIn(done["status"], ("OK", "OVER_BUDGET"))
        self.assertEqual(done["missing_ports"], [])
        self.assertIsNotNone(done["measured_total_w"])

    def test_fault_splits_state_and_invalidates_prior_conclusions(self):
        # t=0 交齐分钟 0 读数并得到正式结论
        self._all_powered_readings(0)
        ok_before = self.svc.get_minute_audit(0)
        self.assertNotEqual(ok_before["status"], "PENDING")
        # t=1 让 C1 故障：分钟 0 的历史结论按新事件时间线重算，
        # C1 在分钟 0 仍处于 STARTING（故障发生在 t=1），读数仍被采用
        self.svc.advance(1)
        self.svc.fault("C1")
        after = self.svc.get_minute_audit(0)
        c1_row = next(p for p in after["port_results"] if p["port_id"] == "C1")
        self.assertEqual(c1_row["state"], "STARTING")
        self.assertIsNotNone(c1_row["reading_id"])
        # 故障时刻之后：C1 不再受电，分钟 2 不要求其读数
        self.svc.advance(1)  # clock=2
        self._all_powered_readings(2, seq_prefix="m2")
        c2 = self.svc.get_minute_audit(2)
        self.assertEqual(c2["missing_ports"], [])
        self.assertNotIn("C1", [p["port_id"] for p in c2["port_results"]])
        # 故障端口读数被拒绝
        with self.assertRaises(ServiceError) as cm:
            self.svc.submit_reading("bad", "C1", 2, 10)
        self.assertEqual(cm.exception.status_code, 422)

    def test_audit_does_not_block_advance_or_fault(self):
        self.svc.submit_reading("x", "O1", 0, 60)  # 分钟 0 故意留待核
        snap = self.svc.advance(2)
        self.assertEqual(snap["clock"], 2)
        # 待核状态下仍可报故障
        self.svc.fault("C1")
        state = self.svc.snapshot()
        self.assertEqual(
            next(p for p in state["ports"] if p["id"] == "C1")["status"],
            "FAILED")
        # 审计摘要随 /state 一并返回
        self.assertIn("audit", state)
        self.assertGreaterEqual(state["audit"]["reading_count"], 1)

    def test_unknown_minute_returns_404(self):
        with self.assertRaises(ServiceError) as cm:
            self.svc.get_minute_audit(7)
        self.assertEqual(cm.exception.status_code, 404)

    def test_reconfigure_clears_audit_store(self):
        self.svc.submit_reading("old", "O1", 0, 60)
        configure_demo(self.svc)
        self.assertEqual(self.svc.audit.reading_count(), 0)
        with self.assertRaises(ServiceError):
            self.svc.get_minute_audit(0)

    def test_list_audits_groups_by_minute(self):
        self.svc.advance(1)
        self.svc.submit_reading("a", "O1", 0, 60)
        self.svc.submit_reading("b", "O1", 1, 60)
        listing = self.svc.list_audits()
        self.assertEqual([m["minute"] for m in listing["minutes"]], [0, 1])
        self.assertEqual(listing["reading_count"], 2)

    def test_concurrent_submissions_are_serialized_and_idempotent(self):
        import concurrent.futures

        def submit(i):
            # 50 个线程并发提交同一编号同内容读数，只能有一条落库
            return self.svc.submit_reading("same-id", "O1", 0, 60)["outcome"]

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            outcomes = list(pool.map(submit, range(50)))
        self.assertEqual(self.svc.audit.reading_count(), 1)
        self.assertEqual(outcomes.count("ACCEPTED"), 1)
        self.assertEqual(outcomes.count("DUPLICATE_IGNORED"), 49)


if __name__ == "__main__":
    unittest.main()
