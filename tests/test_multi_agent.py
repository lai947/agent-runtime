"""P4 多智能体：结构与效果的关系必须是可断言的，不能只靠感觉。"""

from __future__ import annotations

import os
import shutil
import unittest

from ar import agents as ag
from ar import db as d
from ar import models as m


class BaseCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = os.path.join(os.getcwd(), ".testtmp", self._testMethodName)
        os.makedirs(self.tmpdir, exist_ok=True)
        os.environ["AR_NOTE_DIR"] = os.path.join(self.tmpdir, "notes")
        self.conn = d.bootstrap(os.path.join(self.tmpdir, "test.db"))

    def tearDown(self) -> None:
        self.conn.close()
        os.environ.pop("AR_NOTE_DIR", None)
        shutil.rmtree(self.tmpdir, ignore_errors=True)


class TestCorpus(unittest.TestCase):
    def test_search_returns_both_x_docs(self) -> None:
        hits = ag._search("X 延迟")
        self.assertIn("d1", hits)
        self.assertIn("d2", hits)

    def test_conflict_detector_finds_two_values(self) -> None:
        conflict, reason = ag.detect_conflict({"d1": ag.CORPUS["d1"].text,
                                               "d2": ag.CORPUS["d2"].text})
        self.assertTrue(conflict)
        self.assertIn("100", reason)
        self.assertIn("250", reason)


class TestSingleAgentFailsOnConflict(BaseCase):
    def test_single_reads_only_first_hit_and_answers_old_value(self) -> None:
        tid = m.create_task(self.conn, "single")
        stats = ag.run_single(self.conn, tid, "X 的 p95 延迟是多少", "250ms")
        self.assertFalse(stats.success, "单 Agent 只读第一条命中，应给出旧值 100ms")
        self.assertIn("100ms", stats.summary)
        self.assertEqual(stats.refs, ["d1"])
        self.assertEqual(stats.rejections, 0, "单 Agent 没有校验环节")


class TestMultiAgentRecovers(BaseCase):
    def test_multi_rejects_conflict_then_succeeds(self) -> None:
        tid = m.create_task(self.conn, "multi")
        stats = ag.run_multi(self.conn, tid, "X 的 p95 延迟是多少", "250ms")
        self.assertTrue(stats.success, f"多 Agent 应成功，实际摘要：{stats.summary}")
        self.assertIn("250ms", stats.summary)
        self.assertGreaterEqual(stats.rejections, 1, "Critic 至少应拒绝一次")
        self.assertIn("d2", stats.refs, "最终引用应包含实测来源")

    def test_multi_runs_more_steps_than_single(self) -> None:
        tid1 = m.create_task(self.conn, "s")
        tid2 = m.create_task(self.conn, "m")
        single = ag.run_single(self.conn, tid1, "X 的 p95 延迟是多少", "250ms")
        multi = ag.run_multi(self.conn, tid2, "X 的 p95 延迟是多少", "250ms")
        self.assertGreater(multi.steps, single.steps, "多 Agent 的代价就是更多步骤")
        self.assertGreater(multi.rejections, single.rejections)

    def test_message_log_is_auditable(self) -> None:
        tid = m.create_task(self.conn, "log")
        stats = ag.run_multi(self.conn, tid, "X 的 p95 延迟是多少", "250ms")
        kinds = [e.get("kind") for e in stats.events]
        self.assertIn("reject", kinds)
        self.assertIn("accept", kinds)


class TestSimpleTaskShowsTheCost(BaseCase):
    """诚实记录：多智能体在简单任务上会「过度纠错」。

    这是本项目最重要的一个结论——多智能体不是免费的，
    在只有一个正确答案、且第一条命中就对的任务上，Critic 反而把它改错了。
    """

    def test_single_wins_on_simple_lookup(self) -> None:
        tid = m.create_task(self.conn, "simple-single")
        single = ag.run_single(self.conn, tid, "X 的平均延迟是多少", "100ms")
        self.assertTrue(single.success, "单 Agent 读第一条命中即可答对")
        self.assertIn("100ms", single.summary)

    def test_multi_over_corrects_on_simple_lookup(self) -> None:
        tid = m.create_task(self.conn, "simple-multi")
        multi = ag.run_multi(self.conn, tid, "X 的平均延迟是多少", "100ms")
        self.assertFalse(multi.success,
                         "多 Agent 发现冲突后改为引用 250ms，反而答错了简单题——这是要如实记录的代价")
        self.assertGreaterEqual(multi.rejections, 1)


class TestChecker(unittest.TestCase):
    def test_missing_expected_value_fails(self) -> None:
        ok, reasons = ag.check_answer("根据 d1：100ms", ["d1"], "250ms")
        self.assertFalse(ok)
        self.assertTrue(any("期望值" in r for r in reasons))

    def test_unknown_ref_fails(self) -> None:
        ok, reasons = ag.check_answer("250ms", ["d9"], "250ms")
        self.assertFalse(ok)
        self.assertTrue(any("不存在" in r for r in reasons))

    def test_no_refs_fails(self) -> None:
        ok, reasons = ag.check_answer("250ms", [], "250ms")
        self.assertFalse(ok)
        self.assertTrue(any("没有引用" in r for r in reasons))


if __name__ == "__main__":
    unittest.main()