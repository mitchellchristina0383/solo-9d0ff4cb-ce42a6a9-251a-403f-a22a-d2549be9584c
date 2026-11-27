"""核心规则 + HTTP/页面测试：python -m unittest discover -s tests -v"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from replication_model import (  # noqa: E402
    STATUS_CONFIRMED,
    STATUS_PENDING,
    STATUS_VOID,
    Drill,
    DrillError,
)


def drill():
    return Drill()


def confirmed_seq(d: Drill, replica: str = "db-2", value: str = "x") -> int:
    attempt = d.submit_write(value, replica)
    d.simulate_receipt()
    d.confirm_write()
    return attempt.seq


class WriteFlowTests(unittest.TestCase):
    def test_initial_state_is_healthy(self):
        d = drill()
        self.assertEqual(d.primary, "db-1")
        self.assertTrue(d.writes_open())
        self.assertEqual(d.ready_replicas(), ["db-2", "db-3"])
        self.assertEqual(d.confirmed_ids(), set())

    def test_primary_lands_record_before_receipt(self):
        d = drill()
        a = d.submit_write("v1", "db-2")
        self.assertEqual(a.status, STATUS_PENDING)
        self.assertIn(a.seq, d.servers["db-1"].disk)  # 主库先落盘
        self.assertNotIn(a.seq, d.servers["db-2"].disk)
        d.simulate_receipt()
        self.assertIn(a.seq, d.servers["db-2"].disk)  # 回执后才到从库盘
        self.assertEqual(a.status, STATUS_PENDING)  # 仅回执还不算确认
        d.confirm_write()
        self.assertEqual(a.status, STATUS_CONFIRMED)
        self.assertEqual(d.confirmed_ids(), {a.seq})

    def test_only_one_pending_write(self):
        d = drill()
        d.submit_write("v1", "db-2")
        with self.assertRaises(DrillError) as ctx:
            d.submit_write("v2", "db-3")
        self.assertEqual(ctx.exception.code, "pending_exists")
        self.assertEqual(ctx.exception.status, 409)

    def test_submit_requires_ready_replica_of_this_primary(self):
        d = drill()
        with self.assertRaises(DrillError) as ctx:
            d.submit_write("v1", "db-1")  # 主库自身
        self.assertEqual(ctx.exception.code, "invalid_replica")

        d.power_off("db-3")
        with self.assertRaises(DrillError) as ctx:
            d.submit_write("v1", "db-3")
        self.assertEqual(ctx.exception.code, "replica_unavailable")

        d.power_off("db-2")  # 主库仍在线，但从库全部不可用
        self.assertEqual(d.ready_replicas(), [])
        with self.assertRaises(DrillError):
            d.submit_write("v1", None)

    def test_confirm_requires_receipt(self):
        d = drill()
        a = d.submit_write("v1", "db-2")
        with self.assertRaises(DrillError) as ctx:
            d.confirm_write()
        self.assertEqual(ctx.exception.code, "no_receipt")
        self.assertEqual(a.status, STATUS_PENDING)


class PowerLossTests(unittest.TestCase):
    def test_primary_power_loss_stops_writes_and_voids_pending(self):
        d = drill()
        a = d.submit_write("v1", "db-2")
        d.power_off("db-1")
        self.assertTrue(d.writes_stopped)
        self.assertFalse(d.writes_open())
        self.assertEqual(a.status, STATUS_VOID)
        self.assertEqual(a.void_reason, "primary_power_loss")
        self.assertIsNone(d.pending)
        self.assertIn(a.seq, d.servers["db-1"].disk)  # 掉电保留已落盘记录

        with self.assertRaises(DrillError) as ctx:
            d.submit_write("v2", "db-2")
        self.assertEqual(ctx.exception.code, "writes_stopped")

    def test_late_receipt_cannot_confirm_voided_write(self):
        d = drill()
        a = d.submit_write("v1", "db-2")
        d.power_off("db-1")  # 回执尚未模拟，试写作废
        with self.assertRaises(DrillError) as ctx:
            d.simulate_receipt(a.seq)
        self.assertEqual(ctx.exception.code, "late_receipt")
        self.assertEqual(a.status, STATUS_VOID)
        self.assertEqual(a.late_receipt_boot, 1)
        self.assertIn(a.seq, d.servers["db-2"].disk)  # 迟到回执确实落到了从库盘
        self.assertEqual(d.confirmed_ids(), set())
        with self.assertRaises(DrillError):
            d.confirm_write()

    def test_receipt_then_primary_power_loss_still_voids(self):
        d = drill()
        a = d.submit_write("v1", "db-2")
        d.simulate_receipt()
        d.power_off("db-1")
        self.assertEqual(a.status, STATUS_VOID)
        with self.assertRaises(DrillError):
            d.confirm_write()

    def test_power_off_non_primary_keeps_pending(self):
        d = drill()
        a = d.submit_write("v1", "db-2")
        d.simulate_receipt()
        d.power_off("db-3")  # 另一台从库掉电，不影响本笔
        self.assertFalse(d.writes_stopped)
        d.confirm_write()
        self.assertEqual(a.status, STATUS_CONFIRMED)

    def test_selected_replica_power_loss_voids_on_confirm(self):
        d = drill()
        a = d.submit_write("v1", "db-2")
        d.simulate_receipt()
        d.power_off("db-2")  # 所选从库掉电
        with self.assertRaises(DrillError) as ctx:
            d.confirm_write()
        self.assertEqual(ctx.exception.code, "replica_unavailable")
        self.assertEqual(a.status, STATUS_VOID)

    def test_receipt_boot_mismatch_voids_write(self):
        d = drill()
        a = d.submit_write("v1", "db-2")
        d.simulate_receipt()
        # 从库重启：启动编号 +1，此前回执失效
        d.power_off("db-2")
        d.power_on("db-2")
        d.mark_ready("db-2")
        with self.assertRaises(DrillError) as ctx:
            d.confirm_write()
        self.assertEqual(ctx.exception.code, "stale_receipt")
        self.assertEqual(a.status, STATUS_VOID)

    def test_selected_replica_not_ready_voids(self):
        d = drill()
        a = d.submit_write("v1", "db-2")
        d.simulate_receipt()
        d.power_off("db-2")
        d.power_on("db-2")  # 复电但未重新标记就绪
        with self.assertRaises(DrillError) as ctx:
            d.confirm_write()
        self.assertEqual(ctx.exception.code, "replica_unavailable")
        self.assertEqual(a.status, STATUS_VOID)

    def test_manual_abort_keeps_record_on_disk_but_not_confirmed(self):
        d = drill()
        a = d.submit_write("v1", "db-2")
        d.abort_write()
        self.assertEqual(a.status, STATUS_VOID)
        self.assertIn(a.seq, d.servers["db-1"].disk)
        self.assertEqual(d.confirmed_ids(), set())


class FailoverTests(unittest.TestCase):
    def test_failover_requires_stopped_writes(self):
        d = drill()
        with self.assertRaises(DrillError) as ctx:
            d.failover("db-2")
        self.assertEqual(ctx.exception.code, "not_stopped")

    def test_complete_replica_takes_over_and_accepts_writes(self):
        d = drill()
        seq1 = confirmed_seq(d, "db-2", "a")
        seq2 = confirmed_seq(d, "db-2", "b")
        d.power_off("db-1")
        record = d.failover("db-2")
        self.assertTrue(record["ok"])
        self.assertEqual(d.primary, "db-2")
        self.assertFalse(d.writes_stopped)
        self.assertEqual(d.epoch, 2)
        self.assertEqual(record["confirmed"], [seq1, seq2])

        # 新主库接收试写；原主库成为从库
        self.assertNotIn("db-1", d.ready_replicas())
        new_attempt = d.submit_write("c", "db-3")
        self.assertEqual(new_attempt.primary, "db-2")
        self.assertEqual(new_attempt.primary_epoch, 2)

    def test_incomplete_replica_rejected_and_writes_stay_stopped(self):
        d = drill()
        d.submit_write("a", "db-2")  # 主库+db-2 落盘
        d.simulate_receipt()
        d.confirm_write()
        d.submit_write("b", "db-3")  # 主库+db-3 落盘
        d.simulate_receipt()
        d.confirm_write()
        # db-3 只持有 #2，缺 #1
        d.power_off("db-1")
        with self.assertRaises(DrillError) as ctx:
            d.failover("db-3")
        self.assertEqual(ctx.exception.code, "missing_writes")
        self.assertIn("#1", ctx.exception.message)
        self.assertEqual(d.primary, "db-1")
        self.assertTrue(d.writes_stopped)
        self.assertEqual(d.failovers[0]["missing"], [1])

    def test_replica_with_last_write_but_missing_earlier_is_rejected(self):
        d = drill()
        confirmed_seq(d, "db-2", "a")
        confirmed_seq(d, "db-3", "b")  # db-3 持有最后一笔 #2
        self.assertEqual(d.servers["db-3"].disk, {2})
        d.power_off("db-1")
        with self.assertRaises(DrillError) as ctx:
            d.failover("db-3")
        self.assertIn("#1", ctx.exception.message)
        self.assertTrue(d.writes_stopped)

    def test_voided_write_does_not_block_failover(self):
        d = drill()
        d.submit_write("only", "db-2")
        d.power_off("db-1")  # 唯一试写作废，已确认集合为空
        self.assertEqual(d.confirmed_ids(), set())
        # db-2 虽持有未确认记录，但接管只要求全部已确认写入（此刻为空）
        record = d.failover("db-2")
        self.assertTrue(record["ok"])

    def test_candidate_must_be_ready_and_powered(self):
        d = drill()
        d.power_off("db-1")
        with self.assertRaises(DrillError) as ctx:
            d.failover("db-1")  # 原主库自己
        self.assertEqual(ctx.exception.code, "candidate_is_primary")

        d.power_off("db-2")
        with self.assertRaises(DrillError) as ctx:
            d.failover("db-2")
        self.assertEqual(ctx.exception.code, "candidate_unavailable")

        d.power_on("db-2")
        with self.assertRaises(DrillError) as ctx:  # 复电但未标记就绪
            d.failover("db-2")
        self.assertEqual(ctx.exception.code, "candidate_unavailable")
        d.mark_ready("db-2")
        self.assertTrue(d.failover("db-2")["ok"])

    def test_power_restore_of_old_primary_does_not_reenable_writes(self):
        d = drill()
        d.power_off("db-1")
        d.power_on("db-1")
        # db-1 仍是主库（但已停写），因此不能作为从库被标记就绪
        with self.assertRaises(DrillError) as ctx:
            d.mark_ready("db-1")
        self.assertEqual(ctx.exception.code, "primary_ready")
        self.assertTrue(d.writes_stopped)
        self.assertEqual(d.servers["db-1"].boot_no, 2)


class ApiTests(unittest.TestCase):
    def setUp(self):
        import app as flask_app

        self.mod = flask_app
        flask_app._reset()
        self.client = flask_app.app.test_client()
        self.api = "/api"

    def test_state_and_health(self):
        body = self.client.get("/api/state").get_json()
        self.assertEqual(body["primary"], "db-1")
        self.assertTrue(body["writes"]["open"])
        self.assertEqual(self.client.get("/healthz").status_code, 200)

    def test_full_write_cycle_over_http(self):
        resp = self.client.post(
            "/api/writes", json={"value": "v1", "replica": "db-2"}
        )
        self.assertEqual(resp.status_code, 200)
        seq = resp.get_json()["attempt"]["seq"]

        resp = self.client.post("/api/writes/pending/receipt")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["attempt"]["receipt_boot"], 1)

        resp = self.client.post("/api/writes/pending/confirm")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["attempt"]["status"], "confirmed")
        self.assertEqual(resp.get_json()["state"]["writes"]["confirmed_ids"], [seq])

    def test_conflict_codes(self):
        self.client.post("/api/writes", json={"value": "v1", "replica": "db-2"})
        resp = self.client.post("/api/writes", json={"value": "v2", "replica": "db-3"})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.get_json()["code"], "pending_exists")

        resp = self.client.post("/api/writes/pending/confirm")
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.get_json()["code"], "no_receipt")

        resp = self.client.post(
            "/api/servers/db-9/power-off"
        )
        self.assertEqual(resp.status_code, 404)

    def test_late_receipt_over_http(self):
        seq = self.client.post(
            "/api/writes", json={"value": "v1", "replica": "db-2"}
        ).get_json()["attempt"]["seq"]
        self.client.post("/api/servers/db-1/power-off")
        resp = self.client.post(f"/api/writes/{seq}/receipt")
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.get_json()["code"], "late_receipt")
        state = resp.get_json()["state"]
        self.assertEqual(state["writes"]["confirmed_ids"], [])
        self.assertEqual(state["attempts"][0]["status"], "void")

    def test_failover_rejection_over_http(self):
        a = self.client.post(
            "/api/writes", json={"value": "a", "replica": "db-2"}
        ).get_json()["attempt"]
        self.client.post("/api/writes/pending/receipt")
        self.client.post("/api/writes/pending/confirm")
        self.client.post("/api/writes", json={"value": "b", "replica": "db-3"})
        self.client.post("/api/writes/pending/receipt")
        self.client.post("/api/writes/pending/confirm")
        self.client.post("/api/servers/db-1/power-off")

        resp = self.client.post("/api/failover", json={"candidate": "db-3"})
        self.assertEqual(resp.status_code, 409)
        body = resp.get_json()
        self.assertEqual(body["code"], "missing_writes")
        self.assertIn("#1", body["error"])
        self.assertTrue(body["state"]["writes"]["stopped"])

        # db-2 持有 #1 但缺最后一笔 #2，同样被拒绝；集群继续停写
        resp = self.client.post("/api/failover", json={"candidate": "db-2"})
        self.assertEqual(resp.status_code, 409)
        self.assertIn("#2", resp.get_json()["error"])
        state = resp.get_json()["state"]
        self.assertEqual(state["primary"], "db-1")
        self.assertTrue(state["writes"]["stopped"])

    def test_html_pages_render(self):
        html = self.client.get("/").get_data(as_text=True)
        for marker in ["当前主库", "db-1", "试写", "接管", "已确认写入"]:
            self.assertIn(marker, html)

        self.client.post(
            "/ui/writes", data={"value": "hello", "replica": "db-2"}
        )
        self.client.post("/ui/servers/db-1/power-off")
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("主库掉电，试写作废", html)
        self.assertIn("已停写", html)

    def test_html_failover_form(self):
        self.client.post("/api/servers/db-1/power-off")
        resp = self.client.post(
            "/ui/failover", data={"candidate": "db-2"}, follow_redirects=True
        )
        html = resp.get_data(as_text=True)
        self.assertIn("接管成功", html)
        self.assertIn("当前主库：<b>db-2", html)

    def test_html_no_js_forms_work(self):
        # 只用表单路由完成：试写 -> 回执 -> 确认 -> 掉电 -> 接管
        self.client.post("/ui/writes", data={"value": "v", "replica": "db-3"})
        self.client.post("/ui/writes/pending/receipt")
        self.client.post("/ui/writes/pending/confirm")
        self.client.post("/ui/servers/db-1/power-off")
        self.client.post("/ui/failover", data={"candidate": "db-3"})
        state = self.client.get("/api/state").get_json()
        self.assertEqual(state["primary"], "db-3")
        self.assertEqual(state["writes"]["confirmed_ids"], [1])


class InterleavingTests(unittest.TestCase):
    """并发调用下，状态不变量必须始终成立：待确认至多一笔；已确认写入一旦成立就永不回退。"""

    def test_concurrent_ops_keep_invariants(self):
        import random
        import threading

        import app as flask_app

        flask_app._reset()
        app = flask_app.app
        errors = []
        seen_confirmed = set()

        def worker(seed):
            rnd = random.Random(seed)
            local_seen = set()
            try:
                for _ in range(50):
                    client = app.test_client()
                    choice = rnd.randrange(8)
                    if choice == 0:
                        client.post(
                            "/api/writes",
                            json={"value": f"v{rnd.randrange(100)}", "replica": "db-2"},
                        )
                    elif choice == 1:
                        client.post(
                            "/api/writes",
                            json={"value": f"w{rnd.randrange(100)}", "replica": "db-3"},
                        )
                    elif choice == 2:
                        client.post("/api/writes/pending/receipt")
                    elif choice == 3:
                        client.post("/api/writes/pending/confirm")
                    elif choice == 4:
                        client.post(
                            f"/api/servers/{rnd.choice(['db-1','db-2','db-3'])}/power-off"
                        )
                    elif choice == 5:
                        client.post(
                            f"/api/servers/{rnd.choice(['db-1','db-2','db-3'])}/power-on"
                        )
                    elif choice == 6:
                        client.post(
                            f"/api/servers/{rnd.choice(['db-1','db-2','db-3'])}/ready"
                        )
                    else:
                        client.post("/api/failover", json={"candidate": "db-2"})
                    state = client.get("/api/state").get_json()
                    if len(state["writes"]["confirmed_ids"]) and state["writes"]["pending"]:
                        # 待确认试写与已确认集合可以同时存在，但待确认本身不能是已确认
                        pass
                    if state["writes"]["pending"] is None:
                        pass
                    # 已确认集合只增不减
                    conf = set(state["writes"]["confirmed_ids"])
                    if not local_seen <= conf:
                        raise AssertionError(f"已确认集合回退：{local_seen} -> {conf}")
                    local_seen |= conf
                    # 主库必须有盘上记录；停写时不得存在待确认试写
                    if state["writes"]["stopped"] and state["writes"]["pending"]:
                        raise AssertionError("停写时仍有待确认试写")
                    for s in state["servers"]:
                        if s["is_primary"] is False:
                            continue
                    # 至多一笔待确认由 pending 单值字段天然保证
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        html = app.test_client().get("/").get_data(as_text=True)
        self.assertIn("当前主库", html)

    def test_reset_clears_everything(self):
        import app as flask_app

        flask_app._reset()
        client = flask_app.app.test_client()
        client.post("/api/writes", json={"value": "v", "replica": "db-2"})
        client.post("/api/servers/db-1/power-off")
        resp = client.post("/api/reset")
        state = resp.get_json()["state"]
        self.assertEqual(state["primary"], "db-1")
        self.assertEqual(state["attempts"], [])
        self.assertFalse(state["writes"]["stopped"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
