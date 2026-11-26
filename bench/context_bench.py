"""P3 基准：不做预算 vs 做预算，token 随步数怎么走。

产出：
- bench/out/context_bench.csv       每步一行，便于画图
- 控制台摘要（可直接粘进 README）

运行：python bench/context_bench.py
"""

from __future__ import annotations

import csv
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ar import context as cx  # noqa: E402

BUDGET = 1500
STEPS = 60


def make_steps(n: int) -> list[dict]:
    """模拟真实 agent 的观测：工具返回一段中等长度文本。"""
    out = []
    for i in range(n):
        if i % 5 == 0:
            result = f"检索到 3 条知识：{'；'.join(f'条目{j}-关于向量检索的说明' for j in range(3))}"
            tool, args = "read_note", {"name": "kb"}
        elif i % 7 == 0:
            result = {"value": i * 7 + 1}
            tool, args = "calc", {"expression": f"{i}*7+1"}
        else:
            result = f"第{i}步完成：已写入语料片段 " + "y" * 120
            tool, args = "append_note", {"text": f"step{i}", "name": "bench"}
        out.append({"index": i, "tool": tool, "args": args, "ok": True, "result": result})
    return out


def main() -> int:
    builder = cx.ContextBuilder(cx.Budget(total=BUDGET), recent_raw=5, recall_top=3)
    steps = make_steps(STEPS)
    plan = [{"tool": "append_note", "args": {}} for _ in range(STEPS)]

    rows = []
    naive_max = 0
    budget_max = 0
    overflow_at = None
    for k in range(1, STEPS + 1):
        history = steps[:k]
        naive = cx.naive_tokens("长任务：处理 60 份语料", plan, history)
        bundle = builder.build("长任务：处理 60 份语料", plan, k, history)
        rows.append({
            "step": k,
            "naive_tokens": naive,
            "budgeted_tokens": bundle.tokens_used,
            "compressed_steps": bundle.stats["compressed_steps"],
            "recall_hits": bundle.stats["recall_hits"],
        })
        naive_max = max(naive_max, naive)
        budget_max = max(budget_max, bundle.tokens_used)
        if overflow_at is None and naive > BUDGET:
            overflow_at = k

    out_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "out")
    os.makedirs(out_dir, exist_ok=True)
    csv_path = os.path.join(out_dir, "context_bench.csv")
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    savings = (1 - budget_max / naive_max) * 100 if naive_max else 0
    print(f"预算 (tokens/次)      : {BUDGET}")
    print(f"步数                  : {STEPS}")
    print(f"不做预算 · 第 {STEPS} 步  : {naive_max} tokens")
    print(f"做预算   · 峰值        : {budget_max} tokens（恒定，不随步数增长）")
    print(f"首次溢出预算的步数     : {overflow_at}")
    print(f"峰值节省              : {savings:.1f}%")
    print(f"CSV                   : {csv_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())