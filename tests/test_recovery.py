"""幂等与恢复的端到端测试：这是 P1/P2 的核心验收。

三个必须成立的事实：
1. 同一步骤重复调用，副作用只发生一次（cached）
2. 非幂等工具在「已声明未完成」状态下不被自动重跑（转人工）
3. 执行到一半进程消失 → 回收 → 新 worker 续跑 → 副作用次数仍然正确
"""

from __future__ import annotations

import os
import shutil
import unittest

from ar import db as d
from ar import events as ev
from ar import models as m
from ar import scheduler as sch
from ar import tools
from ar.planner import ScriptedPlanner, Step


class BaseCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = os.path.join(os.getcwd(), ".testtmp", self._testMethodName)
        os.makedirs(self.tmpdir, exist_ok=True)
        self.db_path = os.path.join(self.tmpdir, "test.db")
        self.note_dir = os.path.join(self.tmpdir, "notes")
        os.environ["AR_NOTE_DIR"] = self.note_dir
        self.conn = d.bootstrap(self.db_path)

    def tearDown(self) -> None:
        self.conn.close()
        os.environ.pop("AR_NOTE_DIR", None)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _lines(self, name: str) -> list[str]:
        path = os.path.join(self.note_dir, name + ".log")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            return [ln for ln in f.read().splitlines() if ln.strip()]


class TestToolIdempotency(BaseCase):
    def test_same_call_is_cached_and_runs_once(self) -> None:
        calls = {"n": 0}

        def handler(args: dict) -> dict:
            calls["n"] += 1
            return {"count": calls["n"]}

        tools.register(tools.Tool(
            name="counting_tool", description="计数用", handler=handler,
            schema={"type": "object", "properties": {}}, idempotent=True))

        first = tools.call_tool(self.conn, "task_x", 0, "counting_tool", {})
        second = tools.call_tool(self.conn, "task_x", 0, "counting_tool", {})
        self.assertFalse(first["cached"])
        self.assertTrue(second["cached"], "同 key 的第二次调用应命中缓存")
        self.assertEqual(calls["n"], 1, "副作用只应发生一次")
        self.assertEqual(second["result"], {"count": 1})

    def test_non_idempotent_in_doubt_requires_manual(self) -> None:
        # 手工制造「已声明未完成」的现场：模拟执行中崩溃
        key = tools.idem_key("task_y", 0, "append_note", {"text": "x", "name": "y"})
        with d.immediate_tx(self.conn):
            self.conn.execute(
                "INSERT INTO tool_calls(key, task_id, step_seq, tool, status, ts)"
                " VALUES(?,?,?,?,?,?)", (key, "task_y", 0, "append_note", "intent", d.now()))

        with self.assertRaises(tools.NonIdempotentInDoubt):
            tools.call_tool(self.conn, "task_y", 0, "append_note", {"text": "x", "name": "y"})

    def test_invalid_args_rejected_before_side_effect(self) -> None:
        with self.assertRaises(tools.ToolError):
            tools.call_tool(self.conn, "task_z", 0, "append_note", {})
        self.assertEqual(self._lines("default"), [])


class TestCrashRecovery(BaseCase):
    def _plan(self, steps: int, name: str = "crash") -> ScriptedPlanner:
        return ScriptedPlanner([
            Step(i, "append_note", {"text": f"step{i}", "name": name})
            for i in range(steps)
        ])

    def test_crash_then_reclaim_then_resume(self) -> None:
        plan = self._plan(5)
        tid = m.create_task(self.conn, "崩溃恢复")

        claim = sch.claim(self.conn, "worker-A", lease_seconds=5, planner=plan)
        assert claim is not None

        # 跑到第 2 步后"被 kill -9"
        crashed = sch.simulate_crash(self.conn, claim.task_id, claim.run_id,
                                     steps_before_crash=2, planner=plan)
        self.assertFalse(crashed.finished)
        self.assertEqual(len(self._lines("crash")), 2)
        self.assertEqual(m.get_task(self.conn, tid).status, d.TASK_RUNNING)

        # 租约到期 → 回收
        sch.force_expire(self.conn, claim.run_id)
        reclaimed = sch.reclaim_expired(self.conn)
        self.assertEqual(reclaimed, [tid])
        self.assertEqual(m.get_task(self.conn, tid).status, d.TASK_PENDING)

        # 新 worker 接管
        worker_b = sch.Worker(self.conn, "worker-B", lease_seconds=5, planner=plan)
        outcome = worker_b.run_once()
        assert outcome is not None
        self.assertTrue(outcome.ok)
        self.assertTrue(outcome.finished)

        task = m.get_task(self.conn, tid)
        self.assertEqual(task.status, d.TASK_SUCCEEDED)
        self.assertEqual(self._lines("crash"), ["step0", "step1", "step2", "step3", "step4"],
                         "5 步应各产生一次副作用，不能重复也不能丢")

    def test_two_runs_are_recorded(self) -> None:
        plan = self._plan(4)
        m.create_task(self.conn, "两次 run")
        claim = sch.claim(self.conn, "worker-A", lease_seconds=5, planner=plan)
        assert claim is not None
        sch.simulate_crash(self.conn, claim.task_id, claim.run_id, 1, plan)
        sch.force_expire(self.conn, claim.run_id)
        sch.reclaim_expired(self.conn)
        sch.Worker(self.conn, "worker-B", lease_seconds=5, planner=plan).run_once()

        runs = self.conn.execute(
            "SELECT status FROM runs WHERE task_id=? ORDER BY started_at",
            (claim.task_id,)).fetchall()
        self.assertEqual([r["status"] for r in runs], [d.RUN_ORPHANED, d.RUN_DONE])

    def test_reclaimed_event_is_recorded(self) -> None:
        plan = self._plan(3)
        tid = m.create_task(self.conn, "回收事件")
        claim = sch.claim(self.conn, "worker-A", lease_seconds=5, planner=plan)
        assert claim is not None
        sch.simulate_crash(self.conn, claim.task_id, claim.run_id, 1, plan)
        sch.force_expire(self.conn, claim.run_id)
        sch.reclaim_expired(self.conn)

        types = [e.type for e in ev.read(self.conn, tid)]
        self.assertIn(ev.EV_RECLAIMED, types)

    def test_cursor_comes_from_event_log_not_memory(self) -> None:
        """恢复后不能从头重跑：游标必须来自事件日志重放。"""
        plan = self._plan(6)
        tid = m.create_task(self.conn, "游标")
        claim = sch.claim(self.conn, "worker-A", lease_seconds=5, planner=plan)
        assert claim is not None
        sch.simulate_crash(self.conn, claim.task_id, claim.run_id, 3, plan)
        sch.force_expire(self.conn, claim.run_id)
        sch.reclaim_expired(self.conn)

        state = ev.replay(self.conn, tid)
        self.assertEqual(state["cursor"], 3)

        outcome = sch.Worker(self.conn, "worker-B", lease_seconds=5,
                             planner=plan).run_once()
        assert outcome is not None
        self.assertEqual(outcome.steps_executed, 3, "只应补跑剩下的 3 步")
        self.assertEqual(len(self._lines("crash")), 6)


if __name__ == "__main__":
    unittest.main()