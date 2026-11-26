"""状态机与调度原语的单元测试（stdlib unittest，无外部依赖）。

运行：python -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import shutil
import unittest

from ar import db as d
from ar import events as ev
from ar import models as m
from ar import scheduler as sch


class BaseCase(unittest.TestCase):
    def setUp(self) -> None:
        # 注意：不用 tempfile.TemporaryDirectory——本机沙箱禁止在工作区外建 SQLite 文件
        self.tmpdir = os.path.join(os.getcwd(), ".testtmp", self._testMethodName)
        os.makedirs(self.tmpdir, exist_ok=True)
        self.db_path = os.path.join(self.tmpdir, "test.db")
        self.conn = d.bootstrap(self.db_path)

    def tearDown(self) -> None:
        self.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)


class TestTaskStateMachine(BaseCase):
    def test_create_task_is_pending(self) -> None:
        tid = m.create_task(self.conn, "hello")
        task = m.get_task(self.conn, tid)
        self.assertIsNotNone(task)
        self.assertEqual(task.status, d.TASK_PENDING)
        self.assertEqual(task.steps_used, 0)

    def test_transition_requires_expected_state(self) -> None:
        tid = m.create_task(self.conn, "hello")
        ok = m.transition(self.conn, tid, (d.TASK_PENDING,), d.TASK_RUNNING)
        self.assertTrue(ok)
        # 再从 pending 迁移应当失败（已经是 running）
        again = m.transition(self.conn, tid, (d.TASK_PENDING,), d.TASK_RUNNING)
        self.assertFalse(again)

    def test_terminal_state_is_sticky(self) -> None:
        tid = m.create_task(self.conn, "hello")
        m.transition(self.conn, tid, (d.TASK_PENDING,), d.TASK_SUCCEEDED, result="ok")
        moved = m.transition(self.conn, tid, (d.TASK_SUCCEEDED,), d.TASK_RUNNING)
        self.assertFalse(moved)
        self.assertEqual(m.get_task(self.conn, tid).status, d.TASK_SUCCEEDED)


class TestClaimAndLease(BaseCase):
    def test_claim_is_exclusive(self) -> None:
        m.create_task(self.conn, "t1")
        c1 = sch.claim(self.conn, "w1", lease_seconds=5)
        c2 = sch.claim(self.conn, "w2", lease_seconds=5)
        self.assertIsNotNone(c1)
        self.assertIsNone(c2, "同一任务不能被两个 worker 同时领走")

    def test_expired_lease_is_reclaimed(self) -> None:
        tid = m.create_task(self.conn, "t1")
        c = sch.claim(self.conn, "w1", lease_seconds=5)
        assert c is not None
        sch.force_expire(self.conn, c.run_id)

        reclaimed = sch.reclaim_expired(self.conn)
        self.assertEqual(reclaimed, [tid])
        self.assertEqual(m.get_task(self.conn, tid).status, d.TASK_PENDING)

        row = self.conn.execute("SELECT status FROM runs WHERE id=?", (c.run_id,)).fetchone()
        self.assertEqual(row["status"], d.RUN_ORPHANED)

    def test_reclaim_is_idempotent(self) -> None:
        m.create_task(self.conn, "t1")
        c = sch.claim(self.conn, "w1", lease_seconds=5)
        assert c is not None
        sch.force_expire(self.conn, c.run_id)
        self.assertEqual(len(sch.reclaim_expired(self.conn)), 1)
        self.assertEqual(len(sch.reclaim_expired(self.conn)), 0, "重复回收应无效果")

    def test_heartbeat_extends_lease(self) -> None:
        m.create_task(self.conn, "t1")
        c = sch.claim(self.conn, "w1", lease_seconds=5)
        assert c is not None
        before = self.conn.execute(
            "SELECT lease_expires_at FROM runs WHERE id=?", (c.run_id,)).fetchone()[0]
        sch.heartbeat(self.conn, c.run_id, lease_seconds=60)
        after = self.conn.execute(
            "SELECT lease_expires_at FROM runs WHERE id=?", (c.run_id,)).fetchone()[0]
        self.assertGreater(after, before)

    def test_heartbeat_on_reclaimed_run_returns_false(self) -> None:
        m.create_task(self.conn, "t1")
        c = sch.claim(self.conn, "w1", lease_seconds=5)
        assert c is not None
        sch.force_expire(self.conn, c.run_id)
        sch.reclaim_expired(self.conn)
        self.assertFalse(sch.heartbeat(self.conn, c.run_id))


class TestEventLog(BaseCase):
    def test_seq_is_monotonic_and_unique(self) -> None:
        tid = m.create_task(self.conn, "t1")
        for i in range(5):
            ev.append(self.conn, tid, "run_x", ev.EV_STEP, {"index": i})
        evs = ev.read(self.conn, tid)
        self.assertEqual([e.seq for e in evs], [0, 1, 2, 3, 4])

    def test_replay_rebuilds_cursor(self) -> None:
        """游标只在「步骤有结果」时前进——这是 P5 审批流要求的新不变量。"""
        tid = m.create_task(self.conn, "t1")
        ev.append(self.conn, tid, "r", ev.EV_PLAN, {"steps": []})
        for i in range(3):
            ev.append(self.conn, tid, "r", ev.EV_STEP, {"index": i})
            ev.append(self.conn, tid, "r", ev.EV_TOOL_RESULT,
                      {"index": i, "tool": "calc", "ok": True, "result": i})
        state = ev.replay(self.conn, tid)
        self.assertEqual(state["cursor"], 3)

    def test_step_without_result_does_not_advance_cursor(self) -> None:
        """等待审批的步骤没有 result，游标必须停在它上面，否则批准后会被跳过。"""
        tid = m.create_task(self.conn, "t2")
        ev.append(self.conn, tid, "r", ev.EV_STEP, {"index": 0})
        ev.append(self.conn, tid, "r", ev.EV_TOOL_RESULT,
                  {"index": 0, "ok": True, "result": "ok"})
        ev.append(self.conn, tid, "r", ev.EV_STEP, {"index": 1})
        ev.append(self.conn, tid, "r", ev.EV_TOOL_RESULT,
                  {"index": 1, "ok": False, "approval": True})
        self.assertEqual(ev.replay(self.conn, tid)["cursor"], 1)


if __name__ == "__main__":
    unittest.main()