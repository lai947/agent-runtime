"""P3 验收测试：上下文工程。

三个必须成立的事实：
1. 任意步数下，单次上下文 token **不超过预算**（基线是线性增长的）
2. 历史步骤会被压缩（L1→L2→L3），且可量化
3. 相关性召回能把「早期但相关」的步骤重新捞回来
"""

from __future__ import annotations

import os
import shutil
import unittest

from ar import context as cx
from ar import db as d
from ar import events as ev
from ar import models as m
from ar import scheduler as sch
from ar.planner import ScriptedPlanner, Step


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


def _long_plan(n: int) -> ScriptedPlanner:
    return ScriptedPlanner([
        Step(i, "append_note", {"text": f"step{i} " + "x" * 200, "name": f"ctx{i}"})
        for i in range(n)
    ])


class TestTokenEstimation(unittest.TestCase):
    def test_cjk_counts_one_per_char(self) -> None:
        self.assertEqual(cx.count_tokens("你好世界"), 4)

    def test_ascii_counts_per_four(self) -> None:
        self.assertEqual(cx.count_tokens("abcdefgh"), 2)

    def test_empty_is_zero(self) -> None:
        self.assertEqual(cx.count_tokens(""), 0)


class TestContextBudget(BaseCase):
    def test_never_exceeds_budget_over_60_steps(self) -> None:
        plan = _long_plan(60)
        tid = m.create_task(self.conn, "长任务", max_steps=80)
        claim = sch.claim(self.conn, "w1", lease_seconds=30, planner=plan)
        assert claim is not None

        sch.Worker(self.conn, "w1", lease_seconds=30, planner=plan).__class__  # noqa: B018
        from ar.runner import run_task
        outcome = run_task(self.conn, claim.task_id, claim.run_id, plan,
                           context_budget=1500)
        self.assertTrue(outcome.ok)

        ctx_events = [e for e in ev.read(self.conn, tid) if e.type == cx.EV_CONTEXT]
        self.assertEqual(len(ctx_events), 60, "每一步都应有上下文快照")
        used = [e.payload["tokens"] for e in ctx_events]
        self.assertLessEqual(max(used), 1500, f"上下文超预算: max={max(used)}")
        self.assertFalse(any(e.payload["stats"]["overflow"] for e in ctx_events))

    def test_baseline_would_overflow(self) -> None:
        """证明「不做预算会炸」——对照组的意义。"""
        steps = [{"index": i, "tool": "append_note",
                  "args": {"text": "x" * 200}, "ok": True, "result": "ok"}
                 for i in range(60)]
        naive = cx.naive_tokens("长任务", [], steps)
        self.assertGreater(naive, 1500, "对照组应远超预算，否则测试没有意义")

    def test_compression_happens(self) -> None:
        plan = _long_plan(40)
        tid = m.create_task(self.conn, "压缩", max_steps=60)
        claim = sch.claim(self.conn, "w1", lease_seconds=30, planner=plan)
        assert claim is not None
        from ar.runner import run_task
        run_task(self.conn, claim.task_id, claim.run_id, plan, context_budget=1200)

        ctx_events = [e for e in ev.read(self.conn, tid) if e.type == cx.EV_CONTEXT]
        last = ctx_events[-1].payload["stats"]
        self.assertGreater(last["compressed_steps"], 0, "长任务应当发生压缩")
        self.assertLessEqual(last["raw_steps"], 5, "原文区只保留最近 K 步")


class TestRecall(unittest.TestCase):
    def setUp(self) -> None:
        self.builder = cx.ContextBuilder(cx.Budget(total=2000), recent_raw=3, recall_top=2)

    def test_recall_picks_relevant_old_step(self) -> None:
        steps = [
            {"index": 0, "tool": "read_note", "args": {"name": "账单"},
             "ok": True, "result": "发票编号 INV-2026-001"},
            {"index": 1, "tool": "calc", "args": {"expression": "1+1"},
             "ok": True, "result": 2},
            {"index": 2, "tool": "calc", "args": {"expression": "2+2"},
             "ok": True, "result": 4},
            {"index": 3, "tool": "calc", "args": {"expression": "3+3"},
             "ok": True, "result": 6},
            {"index": 4, "tool": "calc", "args": {"expression": "4+4"},
             "ok": True, "result": 8},
        ]
        bundle = self.builder.build("查一下发票", [], 5, steps, query="发票 编号")
        recall = next(s for s in bundle.sections if s.name == "recall")
        self.assertIn("INV-2026-001", recall.text)
        self.assertGreaterEqual(bundle.stats["recall_hits"], 1)

    def test_no_relevant_step_yields_placeholder(self) -> None:
        steps = [{"index": i, "tool": "calc", "args": {"expression": "1+1"},
                  "ok": True, "result": 2} for i in range(6)]
        bundle = self.builder.build("天气", [], 6, steps, query="天气")
        recall = next(s for s in bundle.sections if s.name == "recall")
        self.assertIn("无相关", recall.text)


class TestBudgetValidation(unittest.TestCase):
    def test_ratios_must_sum_to_one(self) -> None:
        bad = cx.Budget(total=1000, system=0.5, plan=0.5, working=0.5,
                        recall=0.1, reserve=0.1)
        with self.assertRaises(ValueError):
            cx.ContextBuilder(bad)

    def test_sections_cover_all_five_areas(self) -> None:
        b = cx.ContextBuilder(cx.Budget(total=1000))
        bundle = b.build("目标", [{"tool": "calc", "args": {}}], 0, [])
        names = [s.name for s in bundle.sections]
        self.assertEqual(names, ["system", "plan", "working", "recall", "reserve"])
        self.assertLessEqual(bundle.tokens_used, 1000)


if __name__ == "__main__":
    unittest.main()