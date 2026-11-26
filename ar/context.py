"""上下文工程：分层上下文 + token 预算 + 三级压缩 + 相关性召回。

要解决的问题：一个跑 50+ 步的任务，如果把每一步的原始 observation 全部塞进 prompt，
上下文会线性膨胀直到爆掉。做法是给上下文分区、分预算，并按“信息密度”逐级压缩。

五个区（比例可配，默认值见 Budget）：

    system   10%   角色、约束、输出格式
    plan     10%   当前计划（可能已重写）
    working  50%   最近 K 步的原文（保指代、保细节）
    recall   20%   从**更早**的步骤里按相关性召回（避免压缩丢线索）
    reserve  10%   留给模型输出

三级压缩（对超出 working 预算的历史）：
    L1 原文          最近 recent_raw 步，完整保留 tool/args/result
    L2 摘要          再往前，压成 “tool(args) → 结果前 N 字”
    L3 结构化一行    最老，只留 “#3 calc ok”
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Iterable

_CJK = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")

EV_CONTEXT = "context"


def count_tokens(text: str) -> int:
    """保守的 token 估算：CJK 每字 1 token，其余每 4 字符 1 token。

    刻意不用 tiktoken：本项目要零依赖、且跨模型可比。
    误差方向是**高估**（宁可少放内容，也不要真的溢出）。
    """
    if not text:
        return 0
    cjk = len(_CJK.findall(text))
    other = len(text) - cjk
    return cjk + math.ceil(other / 4)


@dataclass
class Budget:
    total: int = 3000
    system: float = 0.10
    plan: float = 0.10
    working: float = 0.50
    recall: float = 0.20
    reserve: float = 0.10

    def share(self, ratio: float) -> int:
        return max(1, int(self.total * ratio))

    def check(self) -> None:
        s = self.system + self.plan + self.working + self.recall + self.reserve
        if abs(s - 1.0) > 1e-6:
            raise ValueError(f"预算比例之和必须为 1.0，当前 {s}")


@dataclass
class Section:
    name: str
    text: str
    tokens: int
    truncated: bool = False


@dataclass
class ContextBundle:
    sections: list[Section]
    budget: Budget
    stats: dict = field(default_factory=dict)

    @property
    def tokens_used(self) -> int:
        return sum(s.tokens for s in self.sections)

    def render(self) -> str:
        return "\n\n".join(f"[{s.name}]\n{s.text}" for s in self.sections if s.text)

    def to_payload(self) -> dict:
        return {"tokens": self.tokens_used,
                "sections": {s.name: s.tokens for s in self.sections},
                "stats": self.stats}


def _clip(text: str, max_tokens: int) -> tuple[str, bool]:
    """按 token 预算裁切文本（从尾部截断，保留开头）。"""
    if max_tokens <= 0:
        return "", bool(text)
    if count_tokens(text) <= max_tokens:
        return text, False
    # 二分找最大可容纳的前缀
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if count_tokens(text[:mid]) <= max_tokens:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + " …(截断)", True


def _l2(step: dict, limit: int = 80) -> str:
    """L2 摘要：tool(args) → 结果前 limit 字。"""
    args = step.get("args") or {}
    arg_s = ",".join(f"{k}={v}" for k, v in list(args.items())[:2])
    res = step.get("result")
    res_s = str(res)
    if len(res_s) > limit:
        res_s = res_s[:limit] + "…"
    ok = "ok" if step.get("ok", True) else "FAIL"
    return f"#{step.get('index')} {step.get('tool')}({arg_s}) [{ok}] → {res_s}"


def _l3(step: dict) -> str:
    """L3 结构化一行：只留编号 + 工具 + 成败。"""
    ok = "ok" if step.get("ok", True) else "FAIL"
    return f"#{step.get('index')} {step.get('tool')} {ok}"


def _l1(step: dict) -> str:
    """L1 原文：保留 args 与完整 result。"""
    args = step.get("args") or {}
    ok = "ok" if step.get("ok", True) else "FAIL"
    return (f"#{step.get('index')} {step.get('tool')} args={args} "
            f"[{ok}] result={step.get('result')}")


def _relevance(step: dict, query_terms: set[str]) -> int:
    """极简相关性：命中 query 词或工具名计数。真实项目可换向量检索。"""
    if not query_terms:
        return 0
    text = f"{step.get('tool')} {step.get('args')} {step.get('result')}".lower()
    return sum(1 for t in query_terms if t and t in text)


class ContextBuilder:
    def __init__(self, budget: Budget | None = None, *, recent_raw: int = 5,
                 recall_top: int = 3):
        self.budget = budget or Budget()
        self.budget.check()
        self.recent_raw = recent_raw
        self.recall_top = recall_top

    # ---------------------------------------------------------------- 内部
    def _system_section(self, goal: str) -> Section:
        text = (
            "你是长任务执行器。规则：\n"
            "1) 只依据 [plan] 与 [working]/[recall] 里出现的事实行动，不要臆造工具结果；\n"
            "2) 工具失败时报告失败原因，不要假装成功；\n"
            f"3) 目标：{goal}"
        )
        body, cut = _clip(text, self.budget.share(self.budget.system))
        return Section("system", body, count_tokens(body), cut)

    def _plan_section(self, plan: list[dict], cursor: int) -> Section:
        lines = [f"{i}. {s.get('tool')}({s.get('args')})"
                 for i, s in enumerate(plan) if i >= cursor]
        if not lines:
            lines = ["（计划已执行完）"]
        text = "剩余步骤：\n" + "\n".join(lines)
        body, cut = _clip(text, self.budget.share(self.budget.plan))
        return Section("plan", body, count_tokens(body), cut)

    def _working_section(self, steps: list[dict]) -> tuple[Section, dict]:
        cap = self.budget.share(self.budget.working)
        raw = steps[-self.recent_raw:] if self.recent_raw > 0 else []
        older = steps[: len(steps) - len(raw)]

        # 先分配：最近 K 步用 L1，剩余预算给 L2，再不够的降 L3
        chunks: list[str] = []
        used = 0
        compressed = 0

        for s in reversed(raw):                      # 从最近往前放，保证最新一定在里面
            line = _l1(s)
            t = count_tokens(line)
            if used + t <= cap:
                chunks.append(line)
                used += t
            else:
                line2 = _l2(s)
                t2 = count_tokens(line2)
                if used + t2 <= cap:
                    chunks.append(line2)
                    used += t2
                    compressed += 1
                else:
                    line3 = _l3(s)
                    chunks.append(line3)
                    used += count_tokens(line3)
                    compressed += 1

        # 更早的步骤：先 L2，预算不够再 L3
        for s in reversed(older):
            line = _l2(s)
            t = count_tokens(line)
            if used + t <= cap:
                chunks.append(line)
                used += t
                compressed += 1
            else:
                line3 = _l3(s)
                t3 = count_tokens(line3)
                if used + t3 > cap:
                    continue
                chunks.append(line3)
                used += t3
                compressed += 1

        chunks.reverse()
        text = "\n".join(chunks)
        return (Section("working", text, used, compressed > 0),
                {"compressed_steps": compressed, "raw_steps": len(raw)})

    def _recall_section(self, steps: list[dict], query: str) -> tuple[Section, dict]:
        cap = self.budget.share(self.budget.recall)
        terms = {t for t in re.split(r"[\s,，。;；:：]+", query.lower()) if len(t) > 1}
        older = steps[: max(0, len(steps) - self.recent_raw)]
        scored = sorted(
            ((_relevance(s, terms), s) for s in older), key=lambda x: -x[0])
        picked = [s for score, s in scored if score > 0][: self.recall_top]

        lines, used, hits = [], 0, 0
        for s in picked:
            line = _l2(s, limit=120)
            t = count_tokens(line)
            if used + t > cap:
                break
            lines.append(line)
            used += t
            hits += 1
        text = "\n".join(lines) if lines else "（无相关历史片段）"
        return (Section("recall", text, count_tokens(text), False),
                {"recall_hits": hits, "recall_candidates": len(picked)})

    # ---------------------------------------------------------------- 对外
    def build(self, goal: str, plan: list[dict], cursor: int,
              steps: list[dict], query: str | None = None) -> ContextBundle:
        system = self._system_section(goal)
        plan_s = self._plan_section(plan, cursor)
        working, w_stats = self._working_section(steps)
        recall, r_stats = self._recall_section(steps, query or goal)
        reserve = Section("reserve", "", self.budget.share(self.budget.reserve), False)

        sections = [system, plan_s, working, recall, reserve]
        stats = {
            "steps_total": len(steps),
            "raw_steps": w_stats["raw_steps"],
            "compressed_steps": w_stats["compressed_steps"],
            "recall_hits": r_stats["recall_hits"],
            "overflow": self.tokens_used_of(sections) > self.budget.total,
        }
        return ContextBundle(sections=sections, budget=self.budget, stats=stats)

    @staticmethod
    def tokens_used_of(sections: Iterable[Section]) -> int:
        return sum(s.tokens for s in sections)


def naive_tokens(goal: str, plan: list[dict], steps: list[dict]) -> int:
    """对照组：不做任何预算，把所有步骤原文拼起来。用于 bench 对比。"""
    text = goal + "\n" + "\n".join(_l1(s) for s in steps)
    return count_tokens(text)