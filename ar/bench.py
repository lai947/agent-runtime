"""P6：基准套件 + 六指标 + 一键复现。

设计约束：
- **零依赖**：用例用 Python 生成（不引 PyYAML），报告出 JSON/CSV/Markdown 三份
- **确定性**：工具是内存/文件级的，不调模型，任何人跑都是同一组数
- **可复现**：`make bench` 一条命令，输出直接对应 README 里的表格

六个指标（面试时按这个顺序讲）：
1. 成功率          任务进入 succeeded 的比例
2. 平均步数        每个任务的执行步数
3. 平均 token      每次上下文构建的 token 用量
4. P95 时延        单任务耗时的 95 分位
5. 工具调用准确率  实际调用的工具集合是否等于期望集合
6. 恢复成功率      崩溃 + 回收后仍能完成的比例
"""

from __future__ import annotations

import csv
import json
import os
import statistics
import time
from dataclasses import dataclass, field

from . import context as cx
from . import db as d
from . import events as ev
from . import models as m
from . import scheduler as sch
from .planner import ScriptedPlanner, Step

OUT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "bench", "out")


@dataclass
class Case:
    id: str
    suite: str
    steps: list[Step]
    expected_tools: list[str] = field(default_factory=list)
    crash_at: int | None = None          # 非 None 表示这是恢复用例
    context_budget: int = 1500


def build_cases() -> list[Case]:
    """生成 50 条用例，覆盖四类场景。"""
    cases: list[Case] = []

    # --- basic：单工具，10 条
    for i in range(10):
        if i % 2 == 0:
            steps = [Step(0, "calc", {"expression": f"{i}+1"})]
            tools_ = ["calc"]
        else:
            steps = [Step(0, "append_note", {"text": f"basic{i}", "name": f"b{i}"})]
            tools_ = ["append_note"]
        cases.append(Case(f"basic-{i:02d}", "basic", steps, tools_))

    # --- multi：多工具串行，10 条
    for i in range(10):
        steps = [
            Step(0, "calc", {"expression": f"{i}*2"}),
            Step(1, "append_note", {"text": f"multi{i}", "name": f"m{i}"}),
            Step(2, "calc", {"expression": f"{i}+100"}),
        ]
        cases.append(Case(f"multi-{i:02d}", "multi", steps,
                          ["calc", "append_note"]))

    # --- failure：工具报错后任务不中断，10 条
    for i in range(10):
        steps = [
            Step(0, "flaky_service", {"fail": True}),
            Step(1, "calc", {"expression": "1+1"}),
        ]
        cases.append(Case(f"fail-{i:02d}", "failure", steps, ["flaky_service", "calc"]))

    # --- recovery：跑几步后模拟崩溃，10 条
    for i in range(10):
        steps = [Step(j, "append_note", {"text": f"rec{i}-{j}", "name": f"r{i}"})
                 for j in range(4)]
        cases.append(Case(f"rec-{i:02d}", "recovery", steps, ["append_note"],
                          crash_at=2))

    # --- context：长任务，检查 token 不失控，10 条
    for i in range(10):
        steps = [Step(j, "append_note", {"text": f"ctx{i}-{j} " + "z" * 150,
                                         "name": f"c{i}"}) for j in range(40)]
        cases.append(Case(f"ctx-{i:02d}", "context", steps, ["append_note"],
                          context_budget=1200))
    return cases


def _run_case(conn, case: Case, worker: sch.Worker) -> dict:
    started = time.perf_counter()
    tid = m.create_task(conn, f"{case.id}: benchmark",
                        max_steps=len(case.steps) + 5)
    planner = ScriptedPlanner(case.steps)
    worker.planner = planner
    worker.context_budget = case.context_budget

    crashed = False
    if case.crash_at is not None:
        claim = sch.claim(conn, worker.worker_id, worker.lease_seconds, planner)
        assert claim is not None
        sch.simulate_crash(conn, claim.task_id, claim.run_id,
                           steps_before_crash=case.crash_at, planner=planner)
        sch.force_expire(conn, claim.run_id)
        sch.reclaim_expired(conn)
        crashed = True

    outcome = worker.run_once()
    elapsed = (time.perf_counter() - started) * 1000
    task = m.get_task(conn, tid)

    ctx_events = [e for e in ev.read(conn, tid) if e.type == cx.EV_CONTEXT]
    tokens = [e.payload["tokens"] for e in ctx_events]
    called = sorted({e.payload["tool"] for e in ev.read(conn, tid)
                     if e.type == ev.EV_STEP})
    expected = sorted(set(case.expected_tools))
    tool_ok = (called == expected) if expected else True

    return {
        "case": case.id,
        "suite": case.suite,
        "status": task.status,
        "success": task.status == d.TASK_SUCCEEDED,
        "steps": task.steps_used,
        "ctx_calls": len(tokens),
        "tokens_avg": round(statistics.fmean(tokens), 1) if tokens else 0,
        "tokens_max": max(tokens) if tokens else 0,
        "elapsed_ms": round(elapsed, 2),
        "tools_called": ",".join(called),
        "tool_ok": tool_ok,
        "crashed": crashed,
        "recovered": crashed and task.status == d.TASK_SUCCEEDED,
        "outcome_ok": bool(outcome and outcome.ok),
    }


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, int(round(0.95 * (len(ordered) - 1))))
    return round(ordered[idx], 2)


def run_bench(db_path: str | None = None, cases: list[Case] | None = None) -> dict:
    os.makedirs(OUT_DIR, exist_ok=True)
    db_path = db_path or os.path.join(OUT_DIR, "bench.db")
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(db_path + suffix):
            os.remove(db_path + suffix)
    conn = d.bootstrap(db_path)
    cases = cases or build_cases()
    worker = sch.Worker(conn, "bench-worker", lease_seconds=30)

    rows = [_run_case(conn, c, worker) for c in cases]

    total = len(rows)
    success = sum(1 for r in rows if r["success"])
    recovered = [r for r in rows if r["crashed"]]
    metrics = {
        "cases": total,
        "success_rate": round(success / total * 100, 1) if total else 0,
        "avg_steps": round(statistics.fmean([r["steps"] for r in rows]), 2),
        "avg_tokens": round(statistics.fmean([r["tokens_avg"] for r in rows]), 1),
        "p95_ms": _p95([r["elapsed_ms"] for r in rows]),
        "tool_accuracy": round(
            sum(1 for r in rows if r["tool_ok"]) / total * 100, 1) if total else 0,
        "recovery_rate": round(
            sum(1 for r in recovered if r["recovered"]) / len(recovered) * 100, 1
        ) if recovered else None,
    }
    by_suite: dict[str, dict] = {}
    for suite in sorted({r["suite"] for r in rows}):
        sub = [r for r in rows if r["suite"] == suite]
        by_suite[suite] = {
            "cases": len(sub),
            "success_rate": round(sum(1 for r in sub if r["success"]) / len(sub) * 100, 1),
            "avg_steps": round(statistics.fmean([r["steps"] for r in sub]), 2),
            "avg_tokens": round(statistics.fmean([r["tokens_avg"] for r in sub]), 1),
            "p95_ms": _p95([r["elapsed_ms"] for r in sub]),
        }

    report = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
              "metrics": metrics, "by_suite": by_suite, "rows": rows}

    with open(os.path.join(OUT_DIR, "report.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    with open(os.path.join(OUT_DIR, "report.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    md = [
        "# 基准报告",
        "",
        f"生成时间：{report['generated_at']}｜用例数：{total}",
        "",
        "## 总览",
        "",
        "| 指标 | 值 |",
        "|---|---|",
        f"| 成功率 | {metrics['success_rate']}% |",
        f"| 平均步数 | {metrics['avg_steps']} |",
        f"| 平均 token（每次上下文） | {metrics['avg_tokens']} |",
        f"| P95 时延 | {metrics['p95_ms']} ms |",
        f"| 工具调用准确率 | {metrics['tool_accuracy']}% |",
        f"| 崩溃恢复成功率 | {metrics['recovery_rate']}% |",
        "",
        "## 分场景",
        "",
        "| 场景 | 用例 | 成功率 | 平均步数 | 平均 token | P95 时延 |",
        "|---|---|---|---|---|---|",
    ]
    for name, s in by_suite.items():
        md.append(f"| {name} | {s['cases']} | {s['success_rate']}% | {s['avg_steps']} "
                  f"| {s['avg_tokens']} | {s['p95_ms']} ms |")
    with open(os.path.join(OUT_DIR, "report.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(md) + "\n")

    conn.close()
    return report


def self_check() -> bool:
    """自检：故意放一条必然失败的用例，确认基准不是「什么都判成功」。

    没有这一步，100% 成功率说明不了任何事——可能是基准本身太松。
    """
    import os

    tmpdir = os.path.join(OUT_DIR, ".selfcheck")
    os.makedirs(tmpdir, exist_ok=True)
    db_path = os.path.join(tmpdir, "selfcheck.db")
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(db_path + suffix):
            os.remove(db_path + suffix)
    conn = d.bootstrap(db_path)
    try:
        bad = Case("selfcheck-bad", "selfcheck",
                   [Step(0, "no_such_tool", {})], ["no_such_tool"])
        worker = sch.Worker(conn, "selfcheck", lease_seconds=10)
        row = _run_case(conn, bad, worker)
        return row["success"] is False
    finally:
        conn.close()


def main() -> int:
    ok = self_check()
    report = run_bench()
    mt = report["metrics"]
    print("=== 基准结果（50 条用例）===")
    print(f"自检（注入失败用例应被判失败） : {'通过' if ok else '失败'}")
    print(f"成功率            : {mt['success_rate']}%")
    print(f"平均步数          : {mt['avg_steps']}")
    print(f"平均 token        : {mt['avg_tokens']}")
    print(f"P95 时延          : {mt['p95_ms']} ms")
    print(f"工具调用准确率    : {mt['tool_accuracy']}%")
    print(f"崩溃恢复成功率    : {mt['recovery_rate']}%")
    print("\n分场景：")
    for name, s in report["by_suite"].items():
        print(f"  {name:<10} 用例 {s['cases']:>2}｜成功率 {s['success_rate']:>5}% "
              f"｜步数 {s['avg_steps']:>5}｜token {s['avg_tokens']:>7}｜P95 {s['p95_ms']}ms")
    print(f"\n报告：{OUT_DIR}\\report.json / report.csv / report.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())