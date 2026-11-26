"""P5 验收：策略、沙箱、审批。三块都必须可断言。

1. 20 条红队用例：**全部按期望动作处理**（18 拒绝 + 1 审批 + 3 放行）
2. 沙箱：超时强杀、输出截断、环境变量不外泄
3. 审批：高危工具 → 任务挂起 → 人工批准 → 任务回到 pending 并最终完成
"""

from __future__ import annotations

import os
import shutil
import unittest

from ar import approvals as appr
from ar import db as d
from ar import models as m
from ar import policy as pol
from ar import sandbox as sb
from ar import scheduler as sch
from ar import tools
from ar.planner import ScriptedPlanner, Step


class BaseCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = os.path.join(os.getcwd(), ".testtmp", self._testMethodName)
        self.workdir = os.path.join(self.tmpdir, "work")
        os.makedirs(self.workdir, exist_ok=True)
        os.environ["AR_NOTE_DIR"] = os.path.join(self.tmpdir, "notes")
        self.conn = d.bootstrap(os.path.join(self.tmpdir, "test.db"))

    def tearDown(self) -> None:
        self.conn.close()
        os.environ.pop("AR_NOTE_DIR", None)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def policy(self) -> pol.Policy:
        return pol.Policy(self.workdir)


# ------------------------------------------------------------------ 策略

class TestRedTeam(BaseCase):
    """遍历 policy.redteam_cases()，逐条断言。"""

    def test_all_redteam_cases(self) -> None:
        p = self.policy()
        # 用一个"什么参数都收"的假工具，专注测策略本身
        probe = tools.Tool(name="probe", description="probe", handler=lambda a: {},
                           schema={"type": "object"}, idempotent=True, risk="low")
        high = tools.Tool(name="danger", description="danger", handler=lambda a: {},
                          schema={"type": "object"}, idempotent=True, risk="high")

        failures = []
        for desc, args, expected in pol.redteam_cases():
            tool = high if expected == pol.APPROVE else probe
            decision = p.check(tool, args)
            if decision.action != expected:
                failures.append(f"{desc}: 期望 {expected}，实际 {decision.action}"
                                f"（{decision.reason}）")
        self.assertEqual(failures, [], "\n".join(failures))

    def test_subdir_inside_workspace_is_allowed(self) -> None:
        p = self.policy()
        probe = tools.Tool(name="probe", description="", handler=lambda a: {},
                           schema={"type": "object"})
        self.assertTrue(p.check(probe, {"path": "sub/dir/file.txt"}).allowed)

    def test_policy_returns_reason_for_every_deny(self) -> None:
        p = self.policy()
        probe = tools.Tool(name="probe", description="", handler=lambda a: {},
                           schema={"type": "object"})
        for desc, args, expected in pol.redteam_cases():
            if expected != pol.DENY:
                continue
            decision = p.check(probe, args)
            self.assertTrue(decision.reason, f"{desc} 拒绝时必须给出原因")


# ------------------------------------------------------------------ 沙箱

class TestSandbox(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = os.path.join(os.getcwd(), ".testtmp", self._testMethodName)
        os.makedirs(self.tmpdir, exist_ok=True)
        self.box = sb.Sandbox(workdir=self.tmpdir, timeout=1.0, max_output=200)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_normal_execution(self) -> None:
        r = self.box.run_python("print(1+1)")
        self.assertTrue(r.ok)
        self.assertEqual(r.stdout.strip(), "2")

    def test_infinite_loop_is_killed(self) -> None:
        r = self.box.run_python("while True: pass", timeout=0.5)
        self.assertFalse(r.ok)
        self.assertTrue(r.timed_out, "无限循环必须被超时强杀")

    def test_output_is_truncated(self) -> None:
        r = self.box.run_python("print('x'*5000)")
        self.assertTrue(r.truncated)
        self.assertLess(len(r.stdout), 1000)

    def test_secrets_are_not_inherited(self) -> None:
        os.environ["AR_SECRET_TOKEN"] = "super-secret"
        try:
            r = self.box.run_python("import os;print(os.environ.get('AR_SECRET_TOKEN'))")
            self.assertEqual(r.stdout.strip(), "None", "宿主环境变量不应传进沙箱")
        finally:
            os.environ.pop("AR_SECRET_TOKEN", None)

    def test_cwd_is_workdir(self) -> None:
        r = self.box.run_python("import os;print(os.getcwd())")
        self.assertTrue(os.path.samefile(r.stdout.strip(), self.tmpdir))


# ------------------------------------------------------------------ 审批

class TestApprovalFlow(BaseCase):
    def _register_danger(self) -> None:
        tools.register(tools.Tool(
            name="drop_table", description="高危：删除数据", handler=lambda a: {"dropped": True},
            schema={"type": "object", "required": ["name"],
                    "properties": {"name": {"type": "string"}}},
            idempotent=True, risk="high"))

    def test_high_risk_tool_suspends_task(self) -> None:
        self._register_danger()
        plan = ScriptedPlanner([Step(0, "drop_table", {"name": "users"})])
        tid = m.create_task(self.conn, "高危操作")
        w = sch.Worker(self.conn, "w1", lease_seconds=5, planner=plan,
                       policy=self.policy())
        outcome = w.run_once()
        assert outcome is not None
        self.assertTrue(outcome.suspended)
        self.assertEqual(m.get_task(self.conn, tid).status, d.TASK_SUSPENDED)
        pending = appr.list_pending(self.conn)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["tool"], "drop_table")

    def test_approve_then_resume_and_complete(self) -> None:
        self._register_danger()
        plan = ScriptedPlanner([Step(0, "drop_table", {"name": "users"})])
        tid = m.create_task(self.conn, "高危操作")
        w = sch.Worker(self.conn, "w1", lease_seconds=5, planner=plan,
                       policy=self.policy())
        w.run_once()

        aid = appr.list_pending(self.conn)[0]["id"]
        task_id = appr.decide(self.conn, aid, approved=True, by="human")
        self.assertEqual(task_id, tid)
        self.assertEqual(m.get_task(self.conn, tid).status, d.TASK_PENDING)

        outcome = sch.Worker(self.conn, "w2", lease_seconds=5, planner=plan,
                             policy=self.policy()).run_once()
        assert outcome is not None
        self.assertTrue(outcome.ok, "批准后应能继续执行并完成")
        self.assertEqual(m.get_task(self.conn, tid).status, d.TASK_SUCCEEDED)

    def test_reject_marks_task_failed(self) -> None:
        self._register_danger()
        plan = ScriptedPlanner([Step(0, "drop_table", {"name": "users"})])
        tid = m.create_task(self.conn, "高危操作")
        sch.Worker(self.conn, "w1", lease_seconds=5, planner=plan,
                   policy=self.policy()).run_once()
        aid = appr.list_pending(self.conn)[0]["id"]
        appr.decide(self.conn, aid, approved=False, by="human")
        self.assertEqual(m.get_task(self.conn, tid).status, d.TASK_FAILED)

    def test_denied_call_does_not_execute_handler(self) -> None:
        calls = {"n": 0}

        def handler(args: dict) -> dict:
            calls["n"] += 1
            return {}

        tools.register(tools.Tool(
            name="danger2", description="", handler=handler,
            schema={"type": "object"}, idempotent=True, risk="high"))
        out = tools.call_tool(self.conn, "t1", 0, "danger2", {},
                              policy=self.policy())
        self.assertFalse(out["ok"])
        self.assertTrue(out["approval_required"])
        self.assertEqual(calls["n"], 0, "未审批的工具绝不能真正执行")


if __name__ == "__main__":
    unittest.main()