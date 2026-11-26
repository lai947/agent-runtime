"""P4 验收 + 对照实验。

必须能证明的三件事：
1. 在「证据冲突」任务上，单 Agent 失败、多 Agent 成功（这是多智能体唯一站得住的理由）
2. 在「简单任务」上，两者都能成功 —— 而多 Agent 步数更多（诚实的代价）
3. Critic 的拒绝是可观测的（rejections > 0），不是黑箱

运行：python bench/multi_agent_bench.py
"""

from __future__ import annotations

import csv
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ar import agents as ag  # noqa: E402
from ar import db as d  # noqa: E402
from ar import models as m  # noqa: E402

TASKS = [
    # (任务名, goal, 期望答案, 类型)
    # 冲突题：单 Agent 只读第一条命中（旧数据 d1=100ms），多 Agent 靠 Critic 发现冲突并改用新数据
    ("conflict", "X 的 p95 延迟是多少", "250ms", "证据冲突"),
    # 简单题：d1 就答得对；多 Agent 反而可能「过度纠错」——这条用于诚实地展示代价
    ("simple", "X 的平均延迟是多少", "100ms", "简单检索"),
]


def main() -> int:
    db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "out", "multi.db")
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(db_path + suffix):
            os.remove(db_path + suffix)
    conn = d.bootstrap(db_path)

    rows = []
    for name, goal, expected, kind in TASKS:
        for strategy in ("single", "multi"):
            tid = m.create_task(conn, f"{name}:{goal}")
            if strategy == "single":
                stats = ag.run_single(conn, tid, goal, expected)
            else:
                stats = ag.run_multi(conn, tid, goal, expected)
            row = stats.as_row()
            row.update({"task": name, "kind": kind, "expected": expected,
                        "summary": stats.summary})
            rows.append(row)

    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "out", "multi_agent.csv")
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    print(f"{'任务':<10}{'策略':<8}{'成功':<6}{'步数':>5}{'tokens':>8}{'耗时ms':>9}{'被拒':>5}")
    for r in rows:
        print(f"{r['task']:<10}{r['strategy']:<8}{str(r['success']):<6}"
              f"{r['steps']:>5}{r['tokens']:>8}{r['duration_ms']:>9}{r['rejections']:>5}")
    print(f"\nCSV: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())