"""命令行入口：把调度、崩溃、回收、恢复跑给你看。

用法：
    python -m ar.cli demo            # 正常跑 3 个任务
    python -m ar.cli crash           # 跑到第 2 步强制"死亡"，再回收 + 恢复
    python -m ar.cli report          # 打印任务与事件统计
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import sys
import time

from . import db as d
from . import events as ev
from . import models as m
from . import scheduler as sch
from .planner import ScriptedPlanner, Step


def _fresh_db(path: str) -> str:
    for suffix in ("", "-wal", "-shm"):
        f = path + suffix
        if os.path.exists(f):
            os.remove(f)
    return d.init_db(path)


def _demo_plan(name: str, steps: int = 4) -> list[Step]:
    plan = [Step(0, "append_note", {"text": f"[{name}] step0", "name": name})]
    for i in range(1, steps):
        plan.append(Step(i, "append_note", {"text": f"[{name}] step{i}", "name": name}))
    return plan


def cmd_demo(args: argparse.Namespace) -> None:
    db_path = _fresh_db(args.db)
    conn = d.connect(db_path)
    w = sch.Worker(conn, "worker-A", lease_seconds=5)
    ids = []
    for i in range(args.n):
        planner = ScriptedPlanner(_demo_plan(f"demo{i}"))
        tid = m.create_task(conn, f"演示任务 {i}")
        # 计划在首次执行时才写入，所以这里用 create_task + planner 注入
        ids.append((tid, planner))

    # 逐任务执行（每个任务用独立 planner）
    for tid, planner in ids:
        w.planner = planner
        outcome = w.run_once()
        print(f"  {tid}: ok={outcome.ok} steps={outcome.steps_executed} finished={outcome.finished}")

    print("\n状态：")
    for t in m.list_tasks(conn, limit=10):
        n = ev.count(conn, t.id)
        print(f"  {t.id}  {t.status:<10} steps={t.steps_used} events={n}")


def cmd_crash(args: argparse.Namespace) -> None:
    db_path = _fresh_db(args.db)
    conn = d.connect(db_path)
    note_dir = os.path.join(os.getcwd(), ".ar_notes")
    shutil.rmtree(note_dir, ignore_errors=True)

    planner = ScriptedPlanner(_demo_plan("crash", steps=5))
    tid = m.create_task(conn, "崩溃恢复演示")
    w1 = sch.Worker(conn, "worker-A", lease_seconds=5, planner=planner)

    claim = sch.claim(conn, "worker-A", lease_seconds=5, planner=planner)
    assert claim is not None, "领取失败"
    print(f"1) worker-A 领取任务 {claim.task_id} / run {claim.run_id}")

    outcome = sch.simulate_crash(conn, claim.task_id, claim.run_id, steps_before_crash=2,
                                 planner=planner)
    print(f"2) 执行 {outcome.steps_executed} 步后模拟 kill -9（不结束 run、不续租）")
    print(f"   task.status = {m.get_task(conn, tid).status}")

    sch.force_expire(conn, claim.run_id)
    reclaimed = sch.reclaim_expired(conn)
    print(f"3) 租约到期 → 回收：{reclaimed}")
    print(f"   task.status = {m.get_task(conn, tid).status}")

    w2 = sch.Worker(conn, "worker-B", lease_seconds=5, planner=planner)
    outcome2 = w2.run_once()
    print(f"4) worker-B 接管并完成：ok={outcome2.ok} steps={outcome2.steps_executed} "
          f"cursor={outcome2.cursor}")
    print(f"   task.status = {m.get_task(conn, tid).status}")

    note = os.path.join(note_dir, "crash.log")
    lines = []
    if os.path.exists(note):
        with open(note, encoding="utf-8") as f:
            lines = [ln for ln in f.read().splitlines() if ln.strip()]
    print(f"5) 副作用检查：{note} 共 {len(lines)} 行（期望 5 行，每步恰好一次）")
    for ln in lines:
        print("     " + ln)

    print("\n6) 事件流（前 20 条）：")
    for e in ev.read(conn, tid)[:20]:
        print(f"   seq={e.seq:<3} {e.type:<16} run={e.run_id[:12]}")


def cmd_report(args: argparse.Namespace) -> None:
    conn = d.connect(args.db)
    tasks = m.list_tasks(conn, limit=50)
    print(f"{'task':<20}{'status':<12}{'steps':>6}{'events':>7}  goal")
    for t in tasks:
        print(f"{t.id:<20}{t.status:<12}{t.steps_used:>6}{ev.count(conn, t.id):>7}  {t.goal[:30]}")
    runs = conn.execute(
        "SELECT status, COUNT(*) c FROM runs GROUP BY status").fetchall()
    print("\nruns:", {r["status"]: r["c"] for r in runs})


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ar.cli", description="Durable Agent Runtime CLI")
    p.add_argument("--db", default=os.path.join(os.getcwd(), "ar-demo.db"))
    sub = p.add_subparsers(dest="cmd", required=True)

    pd = sub.add_parser("demo", help="正常跑 n 个任务")
    pd.add_argument("-n", type=int, default=3)
    pd.set_defaults(func=cmd_demo)

    pc = sub.add_parser("crash", help="崩溃 → 回收 → 恢复演示")
    pc.set_defaults(func=cmd_crash)

    pr = sub.add_parser("report", help="打印任务统计")
    pr.set_defaults(func=cmd_report)

    args = p.parse_args(argv)
    args.func(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())