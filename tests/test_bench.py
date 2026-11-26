"""P6 验收：基准套件能跑出六指标，trace 能生成可读 HTML。"""

from __future__ import annotations

import json
import os
import shutil
import unittest

from ar import bench as bn
from ar import db as d
from ar import events as ev
from ar import models as m
from ar import scheduler as sch
from ar import trace
from ar.planner import ScriptedPlanner, Step


class BaseCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = os.path.join(os.getcwd(), ".testtmp", self._testMethodName)
        os.makedirs(self.tmpdir, exist_ok=True)
        os.environ["AR_NOTE_DIR"] = os.path.join(self.tmpdir, "notes")

    def tearDown(self) -> None:
        os.environ.pop("AR_NOTE_DIR", None)
        shutil.rmtree(self.tmpdir, ignore_errors=True)


class TestCaseGenerator(unittest.TestCase):
    def test_builds_fifty_cases_across_four_suites(self) -> None:
        cases = bn.build_cases()
        self.assertEqual(len(cases), 50)
        suites = {c.suite for c in cases}
        self.assertEqual(suites, {"basic", "multi", "failure", "recovery", "context"})
        self.assertEqual(len({c.id for c in cases}), 50, "用例 id 必须唯一")

    def test_recovery_cases_have_crash_point(self) -> None:
        cases = [c for c in bn.build_cases() if c.suite == "recovery"]
        self.assertTrue(all(c.crash_at is not None for c in cases))


class TestBenchRun(BaseCase):
    def test_small_run_produces_six_metrics(self) -> None:
        cases = [c for c in bn.build_cases() if c.id in
                 ("basic-00", "multi-00", "fail-00", "rec-00", "ctx-00")]
        report = bn.run_bench(db_path=os.path.join(self.tmpdir, "b.db"), cases=cases)
        mt = report["metrics"]
        for key in ("success_rate", "avg_steps", "avg_tokens", "p95_ms",
                    "tool_accuracy", "recovery_rate"):
            self.assertIn(key, mt)
        self.assertEqual(mt["cases"], 5)
        self.assertEqual(mt["success_rate"], 100.0)
        self.assertEqual(mt["recovery_rate"], 100.0)

    def test_report_files_are_written(self) -> None:
        cases = [c for c in bn.build_cases() if c.suite == "basic"][:3]
        bn.run_bench(db_path=os.path.join(self.tmpdir, "b2.db"), cases=cases)
        for name in ("report.json", "report.csv", "report.md"):
            path = os.path.join(bn.OUT_DIR, name)
            self.assertTrue(os.path.exists(path), f"缺少 {name}")
        with open(os.path.join(bn.OUT_DIR, "report.json"), encoding="utf-8") as f:
            data = json.load(f)
        self.assertIn("by_suite", data)

    def test_context_suite_respects_budget(self) -> None:
        cases = [c for c in bn.build_cases() if c.suite == "context"][:2]
        report = bn.run_bench(db_path=os.path.join(self.tmpdir, "b3.db"), cases=cases)
        for row in report["rows"]:
            self.assertLessEqual(row["tokens_max"], 1200,
                                 "context 套件的 token 峰值不应超过预算")


class TestTraceViewer(BaseCase):
    def test_renders_self_contained_html(self) -> None:
        db_path = os.path.join(self.tmpdir, "t.db")
        conn = d.bootstrap(db_path)
        plan = ScriptedPlanner([Step(i, "calc", {"expression": f"{i}+1"})
                                for i in range(3)])
        tid = m.create_task(conn, "trace 演示")
        sch.Worker(conn, "w1", lease_seconds=10, planner=plan).run_once()

        out = os.path.join(self.tmpdir, "trace.html")
        trace.render(conn, tid, out)
        conn.close()

        with open(out, encoding="utf-8") as f:
            doc = f.read()
        self.assertIn("<!doctype html>", doc.lower())
        self.assertIn(tid, doc)
        self.assertIn("时间线", doc)
        self.assertIn("上下文 token 曲线", doc)
        self.assertIn("<svg", doc)
        self.assertNotIn("http://", doc, "必须是自包含 HTML，不能引外部资源")
        self.assertGreater(doc.count("<tr>"), 3)

    def test_trace_contains_context_events(self) -> None:
        db_path = os.path.join(self.tmpdir, "t2.db")
        conn = d.bootstrap(db_path)
        plan = ScriptedPlanner([Step(0, "calc", {"expression": "1+1"})])
        tid = m.create_task(conn, "trace 上下文")
        sch.Worker(conn, "w1", lease_seconds=10, planner=plan).run_once()
        types = [e.type for e in ev.read(conn, tid)]
        self.assertIn("context", types)
        conn.close()


if __name__ == "__main__":
    unittest.main()