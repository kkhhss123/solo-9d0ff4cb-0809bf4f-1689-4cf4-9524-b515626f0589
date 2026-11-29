"""HTTP API 层自测：路由、校验、端到端复电/时钟/故障流程。

运行（本机已把 fastapi 等依赖装在 /tmp/pylibs）：
    PYTHONPATH=/tmp/pylibs python3 -m unittest tests.test_api -v
Docker 镜像内可改为：python -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from starlette.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.service import service  # noqa: E402

client = TestClient(app)

DEMO_SCENARIO = {
    "budget": 400,
    "ports": [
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
    ],
}


class TestApi(unittest.TestCase):
    def setUp(self):
        service.reset()

    def test_health(self):
        r = client.get("/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "ok")

    def test_state_before_configure_returns_409(self):
        r = client.get("/state")
        self.assertEqual(r.status_code, 409)

    def test_validation_peak_below_steady(self):
        r = client.post("/scenario", json={
            "budget": 300,
            "ports": [
                {"id": "C1", "role": "RECOVER", "steady_power": 80,
                 "peak_power": 70, "startup_duration": 2},
            ],
        })
        self.assertEqual(r.status_code, 422)
        self.assertIn("峰值", r.json()["error"])

    def test_online_overflow_rejected(self):
        r = client.post("/scenario", json={
            "budget": 100,
            "ports": [{"id": "O1", "role": "ONLINE", "steady_power": 120}],
        })
        self.assertEqual(r.status_code, 422)

    def test_duplicate_port_id_rejected(self):
        r = client.post("/scenario", json={
            "budget": 300,
            "ports": [
                {"id": "X", "role": "ONLINE", "steady_power": 10},
                {"id": "X", "role": "RECOVER", "steady_power": 10,
                 "peak_power": 12, "startup_duration": 1},
            ],
        })
        self.assertEqual(r.status_code, 422)

    def test_end_to_end_power_recovery(self):
        r = client.post("/scenario", json=DEMO_SCENARIO)
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["plan"]["feasible"])
        status = {p["id"]: p["status"] for p in body["ports"]}
        self.assertEqual(status["C1"], "STARTING")
        self.assertEqual(status["C4"], "OFF")
        self.assertLessEqual(body["current_draw"], 400)

        r = client.post("/clock/advance", json={"minutes": 3})
        body = r.json()
        self.assertEqual(body["clock"], 3)
        status = {p["id"]: p["status"] for p in body["ports"]}
        self.assertEqual(status["C3"], "STEADY")
        self.assertEqual(status["C4"], "STARTING")

    def test_fault_then_replan(self):
        client.post("/scenario", json=DEMO_SCENARIO)
        client.post("/clock/advance", json={"minutes": 1})
        r = client.post("/ports/C1/fault")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(next(p for p in body["ports"] if p["id"] == "C1")["status"],
                         "FAILED")
        # 已上电的其他端口照常运行
        self.assertEqual(next(p for p in body["ports"] if p["id"] == "C2")["status"],
                         "STARTING")
        # 重复故障 / 对不存在端口报故障均报错
        self.assertEqual(client.post("/ports/C1/fault").status_code, 400)
        self.assertEqual(client.post("/ports/nope/fault").status_code, 404)

    def test_infeasible_keeps_ports_off(self):
        r = client.post("/scenario", json={
            "budget": 200,
            "ports": [
                {"id": "O1", "role": "ONLINE", "steady_power": 90},
                {"id": "C1", "role": "RECOVER", "peak_power": 80,
                 "startup_duration": 2, "steady_power": 70},
                {"id": "C2", "role": "RECOVER", "peak_power": 80,
                 "startup_duration": 2, "steady_power": 70},
            ],
        })
        body = r.json()
        self.assertFalse(body["plan"]["feasible"])
        self.assertEqual(body["plan"]["reason"]["code"], "STEADY_OVERFLOW")
        self.assertTrue(all(
            p["status"] == "OFF"
            for p in body["ports"] if p["role"] == "RECOVER"
        ))

    def test_advance_validation(self):
        client.post("/scenario", json=DEMO_SCENARIO)
        self.assertEqual(
            client.post("/clock/advance", json={"minutes": 0}).status_code, 422)

    # ------------------------------------------------------------------ #
    # 审计入口
    # ------------------------------------------------------------------ #
    def _reading(self, rid, pid, minute, power):
        return client.post("/audit/readings", json={
            "reading_id": rid, "port_id": pid, "minute": minute,
            "measured_power": power,
        })

    def test_audit_pending_then_complete_and_late_recompute(self):
        client.post("/scenario", json=DEMO_SCENARIO)
        # t=0 受电端口：O1/O2/C1/C2/C3；先交一条 -> 待核
        r = self._reading("r-0-O1", "O1", 0, 60)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["outcome"], "ACCEPTED")
        self.assertEqual(r.json()["minute_conclusion"]["status"], "PENDING")

        # 迟到读数：其余端口补齐后重算为正式结论
        for rid, pid, power in [
            ("r-0-O2", "O2", 30), ("r-0-C1", "C1", 60),
            ("r-0-C2", "C2", 55), ("r-0-C3", "C3", 40),
        ]:
            self.assertEqual(self._reading(rid, pid, 0, power).status_code, 200)
        r = client.get("/audit/minutes/0")
        body = r.json()
        self.assertEqual(body["status"], "OK")
        self.assertEqual(body["measured_total_w"], 245)
        self.assertEqual(len(body["adopted_readings"]), 5)
        self.assertEqual(body["missing_ports"], [])

    def test_audit_duplicate_reading_id_is_idempotent(self):
        client.post("/scenario", json=DEMO_SCENARIO)
        self.assertEqual(self._reading("dup", "O1", 0, 60).status_code, 200)
        r = self._reading("dup", "O1", 0, 60)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["outcome"], "DUPLICATE_IGNORED")
        # 同编号不同内容 -> 409
        r = self._reading("dup", "O1", 0, 61)
        self.assertEqual(r.status_code, 409)
        state = client.get("/state").json()
        self.assertEqual(state["audit"]["reading_count"], 1)

    def test_audit_rejects_unpowered_and_future_readings(self):
        client.post("/scenario", json=DEMO_SCENARIO)
        # C4 在 t=0 实际 OFF（计划 t=3 才上电）：不能按计划读数
        r = self._reading("off", "C4", 0, 90)
        self.assertEqual(r.status_code, 422)
        # 未来分钟
        self.assertEqual(self._reading("fut", "O1", 9, 60).status_code, 422)
        # 未知端口
        self.assertEqual(self._reading("unk", "NOPE", 0, 10).status_code, 404)

    def test_audit_over_budget_and_over_limit_ports(self):
        client.post("/scenario", json=DEMO_SCENARIO)
        for rid, pid, power in [
            ("o1", "O1", 60), ("o2", "O2", 30), ("c1", "C1", 96),
            ("c2", "C2", 55), ("c3", "C3", 200),
        ]:
            self._reading(rid, pid, 0, power)
        body = client.get("/audit/minutes/0").json()
        # 合计 441 > 400
        self.assertEqual(body["status"], "OVER_BUDGET")
        over = {p["port_id"]: p for p in body["over_limit_ports"]}
        self.assertEqual(set(over), {"C1", "C3"})
        self.assertEqual(over["C1"]["expected_limit_w"], 90)   # STARTING 峰值
        self.assertEqual(over["C3"]["expected_limit_w"], 105)

    def test_audit_works_alongside_fault_and_advance(self):
        client.post("/scenario", json=DEMO_SCENARIO)
        self._reading("p", "O1", 0, 60)  # 分钟 0 保持待核
        # 审计不阻塞推进与故障
        client.post("/clock/advance", json={"minutes": 1})
        r = client.post("/ports/C1/fault")
        self.assertEqual(r.status_code, 200)
        # 故障后分钟 0 的结论按实际事件重算：C1 在分钟 0 仍 STARTING
        body = client.get("/audit/minutes/0").json()
        c1 = next(p for p in body["port_results"] if p["port_id"] == "C1")
        self.assertEqual(c1["state"], "STARTING")
        # 分钟 2：C1 已 FAILED，不要求其读数即可判正式结论
        client.post("/clock/advance", json={"minutes": 1})
        powered = [p["id"] for p in client.get("/state").json()["ports"]
                   if p["status"] in ("ONLINE", "STARTING", "STEADY")]
        for pid in powered:
            self._reading(f"m2-{pid}", pid, 2, 10)
        body = client.get("/audit/minutes/2").json()
        self.assertEqual(body["missing_ports"], [])
        self.assertNotIn("C1", [p["port_id"] for p in body["port_results"]])
        # 汇总列表与 404
        listing = client.get("/audit/minutes").json()
        self.assertEqual(set(m["minute"] for m in listing["minutes"]), {0, 2})
        self.assertEqual(client.get("/audit/minutes/9").status_code, 404)

    def test_audit_requires_scenario(self):
        service.reset()
        self.assertEqual(self._reading("x", "O1", 0, 10).status_code, 409)
        self.assertEqual(client.get("/audit/minutes/0").status_code, 409)


if __name__ == "__main__":
    unittest.main()
